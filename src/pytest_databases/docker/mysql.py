"""MySQL container service fixtures."""

from __future__ import annotations

import contextlib
import math
import os
import re
import shlex
import time
import warnings
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest
from docker.errors import APIError

from pytest_databases.helpers import (
    build_service_url,
    compute_fingerprint,
    container_file_lock,
    env_command,
    env_port,
    env_positive_int,
    env_str,
    exec_output_to_bytes,
    get_xdist_worker_num,
    normalize_command,
    resolve_legacy_platform,
    run_container_init_once,
    run_container_init_scripts,
    tcp_port_open,
)
from pytest_databases.types import ServiceContainer

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence
    from pathlib import Path

    from docker.models.containers import Container

    from pytest_databases._service import DockerService
    from pytest_databases.types import XdistIsolationLevel

DEFAULT_MYSQL_STARTUP_TIMEOUT = 120
_DB_INIT_LOCK_TIMEOUT: float = 180.0
_NETWORK_ALIAS_UNSAFE = re.compile(r"[^a-z0-9-]+")

__all__ = (
    "DEFAULT_MYSQL_STARTUP_TIMEOUT",
    "MySQLReplicationService",
    "MySQLService",
    "exec_mysql",
    "mysql_8_service",
    "mysql_56_service",
    "mysql_57_service",
    "mysql_84_service",
    "mysql_96_service",
    "mysql_97_service",
    "mysql_2610_service",
    "mysql_command",
    "mysql_database",
    "mysql_env",
    "mysql_image",
    "mysql_init_sql",
    "mysql_mem_limit",
    "mysql_password",
    "mysql_platform",
    "mysql_port",
    "mysql_replication_primary_port",
    "mysql_replication_replica_port",
    "mysql_replication_service",
    "mysql_root_password",
    "mysql_service",
    "mysql_shm_size",
    "mysql_startup_timeout",
    "mysql_tmpfs",
    "mysql_user",
    "platform",
    "provide_mysql_replication_service",
    "provide_mysql_service",
    "xdist_mysql_isolation_level",
)


@dataclass
class MySQLService(ServiceContainer):
    """Service handle for a running MySQL container."""

    db: str
    user: str
    password: str

    @property
    def database(self) -> str:
        """Target database name (alias for ``db``)."""
        return self.db

    @property
    def connection_config(self) -> dict[str, Any]:
        """Driver keyword arguments (``host``, ``port``, ``user``, ``password``, ``database``)."""
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": self.password,
            "database": self.db,
        }

    @property
    def uri(self) -> str:
        """Standard ``mysql://`` connection URI for this service."""
        return self.url()

    def url(self, scheme: str = "mysql", *, query: Mapping[str, str] | None = None) -> str:
        """Format a MySQL connection URL with a customizable driver scheme and optional query parameters.

        Args:
            scheme: URL scheme (for example ``"mysql"``, ``"mysql+pymysql"``, or ``"mysql+asyncmy"``).
            query: Optional query string parameters appended to the URL.

        Returns:
            Formatted connection URL.
        """
        return build_service_url(
            scheme,
            self.host,
            self.port,
            user=self.user,
            password=self.password or None,
            path=self.db,
            query=query,
        )

    def exec_sql(
        self,
        sql: str,
        *,
        database: str | None = None,
        user: str | None = None,
        password: str | None = None,
        batch: bool = True,
    ) -> tuple[int, bytes]:
        """Execute ``sql`` via the in-container ``mysql`` client over TCP loopback.

        Returns:
            Tuple of ``(exit_code, output_bytes)``.
        """
        return exec_mysql(
            self.container,
            sql,
            user=self.user if user is None else user,
            password=self.password if password is None else password,
            database=self.db if database is None else database,
            batch=batch,
        )


@dataclass
class MySQLReplicationService:
    """Primary and streaming-replica MySQL container pair sharing an isolated network."""

    primary: MySQLService
    replica: MySQLService
    network: str
    replication_user: str
    replication_password: str
    root_password: str | None = None

    def wait_for_sync(
        self,
        *,
        timeout: float = 15.0,
        user: str | None = None,
        password: str | None = None,
    ) -> None:
        """Block until ``replica`` applies all GTIDs committed on ``primary`` up to call time.

        Args:
            timeout: Maximum seconds to wait for replica GTID execution catch-up.
            user: Optional MySQL user override used on both primary and replica.
            password: Optional password paired with ``user`` (defaults to ``""`` when ``user`` is provided).

        Raises:
            ValueError: If ``timeout`` is not a positive finite non-bool number.
            RuntimeError: If reading GTID state or waiting for GTID execution fails.
            TimeoutError: If ``replica`` does not apply the GTID set within ``timeout`` seconds.
        """
        timeout_val = _validate_positive_finite(timeout, "timeout")
        if user is not None:
            resolved_password = "" if password is None else password
            primary_user, primary_password = user, resolved_password
            replica_user, replica_password = user, resolved_password
        elif self.root_password is not None:
            primary_user, primary_password = "root", self.root_password
            replica_user, replica_password = "root", self.root_password
        else:
            primary_user, primary_password = self.primary.user, self.primary.password
            replica_user, replica_password = self.replica.user, self.replica.password

        primary_code, primary_out = exec_mysql(
            self.primary.container,
            "SELECT REPLACE(@@GLOBAL.gtid_executed, '\\n', '')",
            user=primary_user,
            password=primary_password,
            database=None,
        )
        if primary_code != 0:
            detail = primary_out.decode(errors="replace").strip()
            msg = f"Failed to read primary GTID executed set (exit {primary_code}): {detail}"
            raise RuntimeError(msg)
        gtid_set = primary_out.decode(errors="replace").strip()
        if not gtid_set:
            return

        wait_code, wait_out = exec_mysql(
            self.replica.container,
            f"SELECT WAIT_FOR_EXECUTED_GTID_SET({_quote_mysql_literal(gtid_set)}, {timeout_val})",
            user=replica_user,
            password=replica_password,
            database=None,
        )
        if wait_code != 0:
            detail = wait_out.decode(errors="replace").strip()
            msg = f"Failed to wait for replica GTID set (exit {wait_code}): {detail}"
            raise RuntimeError(msg)
        result = wait_out.strip()
        if result == b"0":
            return
        if result == b"1":
            msg = f"MySQL replica did not apply GTID set {gtid_set} within {timeout_val}s."
            raise TimeoutError(msg)
        detail = wait_out.decode(errors="replace").strip()
        msg = f"Unexpected WAIT_FOR_EXECUTED_GTID_SET output: {detail}"
        raise RuntimeError(msg)


def exec_mysql(
    container: Container,
    sql: str,
    *,
    user: str = "root",
    password: str = "",
    database: str | None = None,
    batch: bool = True,
) -> tuple[int, bytes]:
    """Execute ``sql`` inside a MySQL container using ``MYSQL_PWD`` authentication.

    Args:
        container: Running MySQL container handle.
        sql: SQL statement(s) passed to ``mysql -e``.
        user: MySQL user name.
        password: Password passed via ``MYSQL_PWD`` environment variable.
        database: Optional target database name.
        batch: When ``True``, adds ``--batch --skip-column-names`` for clean scalar/tabular parsing.

    Returns:
        Tuple of ``(exit_code, output_bytes)``.
    """
    cmd = ["mysql", "--protocol=tcp", "-h", "127.0.0.1", f"--user={user}"]
    if batch:
        cmd.extend(["--batch", "--skip-column-names"])
    if database:
        cmd.extend(["-D", database])
    cmd.extend(["-e", sql])
    env = {"MYSQL_PWD": password} if password else None
    try:
        result = container.exec_run(cmd, environment=env)
    except APIError as exc:
        return -1, str(exc).encode()
    code = result.exit_code if result.exit_code is not None else -1
    return code, exec_output_to_bytes(result.output)


@contextlib.contextmanager
def provide_mysql_service(
    docker_service: DockerService,
    image: str,
    name: str,
    isolation_level: XdistIsolationLevel,
    platform: str | None,
    user: str,
    password: str,
    root_password: str,
    database: str,
    *,
    host_port: int | None = None,
    command: str | Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    shm_size: int | str | None = None,
    mem_limit: str | None = None,
    tmpfs: dict[str, str] | None = None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
    timeout: int = DEFAULT_MYSQL_STARTUP_TIMEOUT,
    pause: float = 1.0,
    network: str | None = None,
    network_aliases: Sequence[str] | None = None,
) -> Generator[MySQLService, None, None]:
    """Start and manage a MySQL container service with ``performance_schema`` enabled by default.

    Effective root and application credentials are derived from the merged container environment when
    ``env`` overrides ``MYSQL_ROOT_PASSWORD``, ``MYSQL_USER``, or ``MYSQL_PASSWORD``. When the effective
    user is ``"root"``, the root password is used for both login verification and the yielded service.

    Yields:
        Active :class:`MySQLService` instance bound to ``database`` (or ``<database>_<worker>`` under xdist).

    Raises:
        ValueError: If ``database``, ``user``, or ``timeout`` is invalid.
        RuntimeError: If database provisioning, user grants, or ``init_sql`` fails.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)
    base_db = _validate_mysql_identifier(database)
    if not user:
        msg = "MySQL user must be non-empty."
        raise ValueError(msg)
    resolved_name, db_name = _resolve_mysql_targets(name, base_db, isolation_level)
    container_env = _build_mysql_env(
        user=user,
        password=password,
        root_password=root_password,
        database=base_db,
        extra_env=env,
    )
    effective_root_password = container_env.get("MYSQL_ROOT_PASSWORD", root_password)
    effective_user = container_env.get("MYSQL_USER", user)
    if not effective_user:
        msg = "MySQL user must be non-empty."
        raise ValueError(msg)
    effective_password = (
        effective_root_password if effective_user == "root" else container_env.get("MYSQL_PASSWORD", password)
    )

    def check(_service: ServiceContainer) -> bool:
        if not tcp_port_open(_service.host, _service.port):
            return False
        code, _ = exec_mysql(_service.container, "SELECT 1", user="root", password=effective_root_password)
        return code == 0

    with docker_service.run(
        image=image,
        check=check,
        container_port=3306,
        name=resolved_name,
        command=_build_mysql_command(command),
        env=container_env,
        timeout=timeout,
        pause=pause,
        transient=isolation_level == "server",
        shm_size=shm_size,
        mem_limit=mem_limit,
        platform=platform,
        host_port=host_port,
        tmpfs=tmpfs,
        network=network,
        network_aliases=network_aliases,
    ) as service:
        _provision_mysql_database(
            service.container,
            fixture_name=resolved_name,
            db_name=db_name,
            user=effective_user,
            password=effective_password,
            root_password=effective_root_password,
            lock_dir=docker_service.temp_dir,
        )
        _apply_mysql_init_sql(
            service.container,
            db_name=db_name,
            root_password=effective_root_password,
            init_sql=init_sql,
            lock_dir=docker_service.temp_dir,
        )
        yield MySQLService(
            host=service.host,
            port=service.port,
            container=service.container,
            container_port=service.container_port,
            db=db_name,
            user=effective_user,
            password=effective_password,
        )


@dataclass(frozen=True)
class _MySQLReplicationTargets:
    """Resolved network, container names, DNS aliases, database name, and ports for streaming replication."""

    network: str
    primary_name: str
    replica_name: str
    primary_alias: str
    replica_alias: str
    db_name: str
    transient: bool
    primary_host_port: int | None
    replica_host_port: int | None


@contextlib.contextmanager
def provide_mysql_replication_service(
    docker_service: DockerService,
    image: str = "mysql:8.4",
    name: str = "mysql-replication",
    isolation_level: XdistIsolationLevel = "database",
    platform: str | None = None,
    user: str = "app",
    password: str = "super-secret",
    root_password: str = "super-secret",
    database: str = "db",
    *,
    primary_host_port: int | None = None,
    replica_host_port: int | None = None,
    replication_user: str = "replicator",
    replication_password: str = "replicator-secret",
    env: Mapping[str, str] | None = None,
    shm_size: int | str | None = None,
    mem_limit: str | None = None,
    tmpfs: dict[str, str] | None = None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
    timeout: int = DEFAULT_MYSQL_STARTUP_TIMEOUT,
    pause: float = 1.0,
) -> Generator[MySQLReplicationService, None, None]:
    """Start a MySQL primary and GTID streaming read-replica container pair on an isolated network.

    Launches a primary container with GTID binlogging enabled, bootstraps the replication and application
    users once under a file lock, boots a ``super_read_only`` replica linked via ``CHANGE REPLICATION SOURCE TO``,
    provisions ``database`` (and optional ``init_sql``) on the primary, waits for initial GTID sync, and
    verifies application user connectivity on the replica before yielding.

    Yields:
        Active :class:`MySQLReplicationService` instance.

    Raises:
        ValueError: If identifiers, credentials, timing arguments, or network aliases are invalid.
        RuntimeError: If primary/replica bootstrap, replica thread startup, or verification fails.
    """
    base_db = _validate_mysql_identifier(database)
    if not user:
        msg = "MySQL user must be non-empty."
        raise ValueError(msg)
    safe_repl_user = _validate_mysql_replication_user(replication_user)
    if not replication_password:
        msg = "MySQL replication_password must be non-empty."
        raise ValueError(msg)
    timeout_val = _validate_positive_finite(timeout, "timeout")
    pause_val = _validate_positive_finite(pause, "pause")
    if not name or not name.strip():
        msg = "MySQL service name must be non-empty."
        raise ValueError(msg)

    targets = _resolve_mysql_replication_targets(
        name=name,
        base_db=base_db,
        isolation_level=isolation_level,
        primary_host_port=primary_host_port,
        replica_host_port=replica_host_port,
    )
    primary_env = _build_mysql_env(
        user=user,
        password=password,
        root_password=root_password,
        database=base_db,
        extra_env=env,
    )
    effective_root_password, effective_user, effective_password = _resolve_mysql_effective_credentials(
        primary_env,
        user=user,
        password=password,
        root_password=root_password,
    )
    network_name = docker_service.ensure_network(targets.network)
    check = _build_mysql_replication_check(effective_root_password)

    with docker_service.run(
        image=image,
        check=check,
        container_port=3306,
        name=targets.primary_name,
        command=_build_mysql_command([
            "--server-id=1",
            "--gtid-mode=ON",
            "--enforce-gtid-consistency=ON",
            "--log-bin=mysql-bin",
        ]),
        env=primary_env,
        timeout=timeout,
        pause=pause,
        transient=targets.transient,
        shm_size=shm_size,
        mem_limit=mem_limit,
        platform=platform,
        host_port=targets.primary_host_port,
        tmpfs=tmpfs,
        network=network_name,
        network_aliases=[targets.primary_alias],
    ) as primary_service:
        _bootstrap_mysql_replication_primary(
            primary_service.container,
            root_password=effective_root_password,
            replication_user=safe_repl_user,
            replication_password=replication_password,
            effective_user=effective_user,
            effective_password=effective_password,
            lock_dir=docker_service.temp_dir,
        )
        with docker_service.run(
            image=image,
            check=check,
            container_port=3306,
            name=targets.replica_name,
            command=_build_mysql_command([
                "--server-id=2",
                "--gtid-mode=ON",
                "--enforce-gtid-consistency=ON",
                "--read-only=ON",
            ]),
            env=_build_mysql_replica_env(root_password=effective_root_password, extra_env=env),
            timeout=timeout,
            pause=pause,
            transient=targets.transient,
            shm_size=shm_size,
            mem_limit=mem_limit,
            platform=platform,
            host_port=targets.replica_host_port,
            tmpfs=tmpfs,
            network=network_name,
            network_aliases=[targets.replica_alias],
        ) as replica_service:
            _bootstrap_mysql_replication_replica(
                replica_service.container,
                primary_alias=targets.primary_alias,
                root_password=effective_root_password,
                replication_user=safe_repl_user,
                replication_password=replication_password,
                timeout=timeout_val,
                pause=pause_val,
                lock_dir=docker_service.temp_dir,
            )
            _provision_mysql_database(
                primary_service.container,
                fixture_name=targets.primary_name,
                db_name=targets.db_name,
                user=effective_user,
                password=effective_password,
                root_password=effective_root_password,
                lock_dir=docker_service.temp_dir,
            )
            _apply_mysql_init_sql(
                primary_service.container,
                db_name=targets.db_name,
                root_password=effective_root_password,
                init_sql=init_sql,
                lock_dir=docker_service.temp_dir,
            )
            replication_service = MySQLReplicationService(
                primary=MySQLService(
                    host=primary_service.host,
                    port=primary_service.port,
                    container=primary_service.container,
                    container_port=primary_service.container_port,
                    db=targets.db_name,
                    user=effective_user,
                    password=effective_password,
                ),
                replica=MySQLService(
                    host=replica_service.host,
                    port=replica_service.port,
                    container=replica_service.container,
                    container_port=replica_service.container_port,
                    db=targets.db_name,
                    user=effective_user,
                    password=effective_password,
                ),
                network=network_name,
                replication_user=safe_repl_user,
                replication_password=replication_password,
                root_password=effective_root_password,
            )
            replication_service.wait_for_sync(timeout=timeout_val)
            _verify_mysql_replica_connectivity(
                replica_service.container,
                replica_name=targets.replica_name,
                user=effective_user,
                password=effective_password,
                db_name=targets.db_name,
            )
            yield replication_service


@pytest.fixture(scope="session")
def xdist_mysql_isolation_level() -> XdistIsolationLevel:
    """Return the pytest-xdist isolation level for MySQL."""
    return "database"


@pytest.fixture(scope="session")
def mysql_platform(request: pytest.FixtureRequest) -> str | None:
    """Return the container platform used by MySQL 5.6 and 5.7, which publish x86_64 images only."""
    return resolve_legacy_platform(request, "mysql_platform", "linux/x86_64")


@pytest.fixture(scope="session")
def platform() -> str:
    """Return the legacy ``linux/x86_64`` platform string.

    .. deprecated:: 0.20.0
        Use ``mysql_platform`` instead. ``platform`` will be removed in v1.0.0.
    """
    warnings.warn(
        "The 'platform' fixture is deprecated in v0.20.0 and will be removed in v1.0.0. "
        "Use 'mysql_platform', 'dolt_platform', or 'bigquery_platform' instead.",
        DeprecationWarning,
        stacklevel=2,
    )
    return "linux/x86_64"


@pytest.fixture(scope="session")
def mysql_user() -> str:
    """Return the MySQL application user."""
    return os.getenv("MYSQL_USER", "app")


@pytest.fixture(scope="session")
def mysql_password() -> str:
    """Return the MySQL application password."""
    return os.getenv("MYSQL_PASSWORD", "super-secret")


@pytest.fixture(scope="session")
def mysql_root_password() -> str:
    """Return the MySQL root password."""
    return os.getenv("MYSQL_ROOT_PASSWORD", "super-secret")


@pytest.fixture(scope="session")
def mysql_database() -> str:
    """Return the MySQL database name."""
    return os.getenv("MYSQL_DATABASE", "db")


@pytest.fixture(scope="session")
def mysql_image() -> str:
    """Return the default MySQL container image from ``MYSQL_IMAGE`` or ``MYSQL_VERSION``."""
    explicit = os.getenv("MYSQL_IMAGE", "").strip()
    if explicit:
        return explicit
    version = os.getenv("MYSQL_VERSION", "").strip()
    if version:
        return f"mysql:{version}"
    return "mysql:8.4"


@pytest.fixture(scope="session")
def mysql_port() -> int | None:
    """Return an optional pinned host port for MySQL containers from ``MYSQL_PORT``."""
    return env_port("MYSQL_PORT")


@pytest.fixture(scope="session")
def mysql_replication_primary_port() -> int | None:
    """Return an optional pinned host port for the primary container of ``mysql_replication_service``."""
    return env_port("MYSQL_REPLICATION_PRIMARY_PORT")


@pytest.fixture(scope="session")
def mysql_replication_replica_port() -> int | None:
    """Return an optional pinned host port for the replica container of ``mysql_replication_service``."""
    return env_port("MYSQL_REPLICATION_REPLICA_PORT")


@pytest.fixture(scope="session")
def mysql_startup_timeout() -> int:
    """Return the startup readiness timeout in seconds for MySQL containers."""
    return env_positive_int("MYSQL_STARTUP_TIMEOUT", DEFAULT_MYSQL_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def mysql_shm_size() -> int | str | None:
    """Return an optional shared-memory size override for MySQL containers."""
    return env_str("MYSQL_SHM_SIZE")


@pytest.fixture(scope="session")
def mysql_mem_limit() -> str | None:
    """Return an optional memory limit override for MySQL containers."""
    return env_str("MYSQL_MEM_LIMIT")


@pytest.fixture(scope="session")
def mysql_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for MySQL containers."""
    return None


@pytest.fixture(scope="session")
def mysql_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables for MySQL containers."""
    return None


@pytest.fixture(scope="session")
def mysql_command() -> str | Sequence[str] | None:
    """Return an optional ``mysqld`` command override for MySQL containers."""
    return env_command("MYSQL_COMMAND")


@pytest.fixture(scope="session")
def mysql_init_sql() -> str | Path | Sequence[str | Path] | None:
    """Return optional initialization SQL statements or file paths for MySQL databases."""
    return None


@pytest.fixture(scope="session")
def mysql_replication_service(
    request: pytest.FixtureRequest,
    docker_service: DockerService,
    xdist_mysql_isolation_level: XdistIsolationLevel,
    mysql_image: str,
    mysql_user: str,
    mysql_password: str,
    mysql_root_password: str,
    mysql_database: str,
    mysql_replication_primary_port: int | None,
    mysql_replication_replica_port: int | None,
    mysql_startup_timeout: int,
    mysql_shm_size: int | str | None,
    mysql_mem_limit: str | None,
    mysql_tmpfs: dict[str, str] | None,
    mysql_env: Mapping[str, str] | None,
    mysql_init_sql: str | Path | Sequence[str | Path] | None,
) -> Generator[MySQLReplicationService, None, None]:
    """Provide a primary and streaming-replica MySQL service pair sharing an isolated network.

    Yields:
        Active :class:`MySQLReplicationService` instance.
    """
    with provide_mysql_replication_service(
        docker_service=docker_service,
        image=mysql_image,
        name="mysql-replication",
        isolation_level=xdist_mysql_isolation_level,
        platform=resolve_legacy_platform(request, None, None),
        user=mysql_user,
        password=mysql_password,
        root_password=mysql_root_password,
        database=mysql_database,
        primary_host_port=mysql_replication_primary_port,
        replica_host_port=mysql_replication_replica_port,
        env=mysql_env,
        shm_size=mysql_shm_size,
        mem_limit=mysql_mem_limit,
        tmpfs=mysql_tmpfs,
        init_sql=mysql_init_sql,
        timeout=mysql_startup_timeout,
    ) as service:
        yield service


@pytest.fixture(scope="session")
def mysql_service(
    request: pytest.FixtureRequest,
    docker_service: DockerService,
    xdist_mysql_isolation_level: XdistIsolationLevel,
    mysql_image: str,
    mysql_user: str,
    mysql_password: str,
    mysql_root_password: str,
    mysql_database: str,
    mysql_port: int | None,
    mysql_startup_timeout: int,
    mysql_shm_size: int | str | None,
    mysql_mem_limit: str | None,
    mysql_tmpfs: dict[str, str] | None,
    mysql_env: Mapping[str, str] | None,
    mysql_command: str | Sequence[str] | None,
    mysql_init_sql: str | Path | Sequence[str | Path] | None,
) -> Generator[MySQLService, None, None]:
    """Provide the default MySQL container service.

    Yields:
        Active :class:`MySQLService` instance.
    """
    with provide_mysql_service(
        image=mysql_image,
        name="mysql",
        docker_service=docker_service,
        isolation_level=xdist_mysql_isolation_level,
        platform=resolve_legacy_platform(request, None, None),
        user=mysql_user,
        password=mysql_password,
        root_password=mysql_root_password,
        database=mysql_database,
        host_port=mysql_port,
        command=mysql_command,
        env=mysql_env,
        shm_size=mysql_shm_size,
        mem_limit=mysql_mem_limit,
        tmpfs=mysql_tmpfs,
        init_sql=mysql_init_sql,
        timeout=mysql_startup_timeout,
    ) as service:
        yield service


def _make_mysql_legacy_service_fixture(fixture_name: str, image: str, name: str, doc: str) -> Any:
    """Create a session-scoped MySQL 5.x service fixture honoring ``mysql_platform``."""

    def _fixture(
        docker_service: DockerService,
        xdist_mysql_isolation_level: XdistIsolationLevel,
        mysql_platform: str | None,
        mysql_user: str,
        mysql_password: str,
        mysql_root_password: str,
        mysql_database: str,
        mysql_port: int | None,
        mysql_startup_timeout: int,
        mysql_shm_size: int | str | None,
        mysql_mem_limit: str | None,
        mysql_tmpfs: dict[str, str] | None,
        mysql_env: Mapping[str, str] | None,
        mysql_command: str | Sequence[str] | None,
        mysql_init_sql: str | Path | Sequence[str | Path] | None,
    ) -> Generator[MySQLService, None, None]:
        with provide_mysql_service(
            image=image,
            name=name,
            docker_service=docker_service,
            isolation_level=xdist_mysql_isolation_level,
            platform=mysql_platform,
            user=mysql_user,
            password=mysql_password,
            root_password=mysql_root_password,
            database=mysql_database,
            host_port=mysql_port,
            command=mysql_command,
            env=mysql_env,
            shm_size=mysql_shm_size,
            mem_limit=mysql_mem_limit,
            tmpfs=mysql_tmpfs,
            init_sql=mysql_init_sql,
            timeout=mysql_startup_timeout,
        ) as service:
            yield service

    _fixture.__name__ = fixture_name
    _fixture.__qualname__ = fixture_name
    _fixture.__doc__ = doc
    _fixture.__module__ = __name__
    return pytest.fixture(scope="session")(_fixture)


def _make_mysql_modern_service_fixture(fixture_name: str, image: str, name: str, doc: str) -> Any:
    """Create a session-scoped MySQL 8+/9+ service fixture with legacy ``platform`` fallback."""

    def _fixture(
        request: pytest.FixtureRequest,
        docker_service: DockerService,
        xdist_mysql_isolation_level: XdistIsolationLevel,
        mysql_user: str,
        mysql_password: str,
        mysql_root_password: str,
        mysql_database: str,
        mysql_port: int | None,
        mysql_startup_timeout: int,
        mysql_shm_size: int | str | None,
        mysql_mem_limit: str | None,
        mysql_tmpfs: dict[str, str] | None,
        mysql_env: Mapping[str, str] | None,
        mysql_command: str | Sequence[str] | None,
        mysql_init_sql: str | Path | Sequence[str | Path] | None,
    ) -> Generator[MySQLService, None, None]:
        with provide_mysql_service(
            image=image,
            name=name,
            docker_service=docker_service,
            isolation_level=xdist_mysql_isolation_level,
            platform=resolve_legacy_platform(request, None, None),
            user=mysql_user,
            password=mysql_password,
            root_password=mysql_root_password,
            database=mysql_database,
            host_port=mysql_port,
            command=mysql_command,
            env=mysql_env,
            shm_size=mysql_shm_size,
            mem_limit=mysql_mem_limit,
            tmpfs=mysql_tmpfs,
            init_sql=mysql_init_sql,
            timeout=mysql_startup_timeout,
        ) as service:
            yield service

    _fixture.__name__ = fixture_name
    _fixture.__qualname__ = fixture_name
    _fixture.__doc__ = doc
    _fixture.__module__ = __name__
    return pytest.fixture(scope="session")(_fixture)


mysql_56_service = _make_mysql_legacy_service_fixture(
    "mysql_56_service",
    "mysql:5.6",
    "mysql-56",
    "Provide a running MySQL 5.6 container service.",
)
mysql_57_service = _make_mysql_legacy_service_fixture(
    "mysql_57_service",
    "mysql:5.7",
    "mysql-57",
    "Provide a running MySQL 5.7 container service.",
)
mysql_8_service = _make_mysql_modern_service_fixture(
    "mysql_8_service",
    "mysql:8",
    "mysql-8",
    "Provide a running MySQL 8 container service.",
)
mysql_84_service = _make_mysql_modern_service_fixture(
    "mysql_84_service",
    "mysql:8.4",
    "mysql-8.4",
    "Provide a running MySQL 8.4 LTS container service.",
)
mysql_96_service = _make_mysql_modern_service_fixture(
    "mysql_96_service",
    "mysql:9.6",
    "mysql-9.6",
    "Provide a running MySQL 9.6 container service.",
)
mysql_97_service = _make_mysql_modern_service_fixture(
    "mysql_97_service",
    "mysql:9.7",
    "mysql-9.7",
    "Provide a running MySQL 9.7 container service.",
)
mysql_2610_service = _make_mysql_modern_service_fixture(
    "mysql_2610_service",
    image="mysql:26.10",
    name="mysql-26.10",
    doc="Session-scoped MySQL 26.10 Innovation service fixture.",
)


def _validate_mysql_identifier(name: str) -> str:
    """Validate that ``name`` fits MySQL's 64-character identifier rules without NUL or control bytes."""
    if not name or len(name) > 64 or any(ord(ch) < 32 for ch in name):
        msg = f"Invalid MySQL database identifier: {name!r}"
        raise ValueError(msg)
    return name


def _validate_mysql_replication_user(name: str) -> str:
    """Validate that ``name`` is a non-empty MySQL replication user name within 32 chars without control bytes."""
    if not name or len(name) > 32 or any(ord(ch) < 32 for ch in name):
        msg = f"Invalid MySQL replication user: {name!r}"
        raise ValueError(msg)
    return name


def _validate_positive_finite(value: object, name: str) -> float:
    """Validate that ``value`` is a positive finite non-bool number and return it as ``float``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        msg = f"{name} must be a positive finite number."
        raise ValueError(msg)
    return float(value)


def _sanitize_network_alias(name: str) -> str:
    """Normalize ``name`` into an RFC-1123 container network DNS alias."""
    normalized = _NETWORK_ALIAS_UNSAFE.sub("-", name.strip().lower()).strip("-")
    normalized = normalized[:63].rstrip("-")
    if not normalized:
        msg = f"Invalid network alias derived from {name!r}"
        raise ValueError(msg)
    return normalized


def _quote_mysql_identifier(name: str) -> str:
    """Quote a MySQL schema identifier with backticks."""
    return f"`{name.replace('`', '``')}`"


def _quote_mysql_literal(value: str) -> str:
    """Quote a MySQL string literal escaping backslashes and single quotes."""
    escaped = value.replace("\\", "\\\\").replace("'", "''")
    return f"'{escaped}'"


def _resolve_mysql_targets(name: str, base_db: str, isolation_level: XdistIsolationLevel) -> tuple[str, str]:
    """Compute container logical name and database name for the active pytest-xdist worker."""
    worker_num = get_xdist_worker_num()
    if worker_num is None:
        return name, base_db
    suffix = f"_{worker_num}"
    if isolation_level == "server":
        return f"{name}{suffix}", base_db
    return name, _validate_mysql_identifier(f"{base_db}{suffix}")


def _build_mysql_command(command: str | Sequence[str] | None) -> str | list[str]:
    """Build ``mysqld`` command flags keeping ``--performance-schema=ON`` unless explicitly overridden."""
    normalized = normalize_command(command)
    if normalized is None:
        return "--performance-schema=ON"
    args = shlex.split(normalized) if isinstance(normalized, str) else normalized
    has_perf_flag = any(
        arg.startswith(("--performance-schema", "--performance_schema", "--skip-performance-schema")) for arg in args
    )
    return args if has_perf_flag else ["--performance-schema=ON", *args]


def _build_mysql_env(
    *,
    user: str,
    password: str,
    root_password: str,
    database: str,
    extra_env: Mapping[str, str] | None,
) -> dict[str, str]:
    """Compose container environment variables for MySQL initialization."""
    container_env: dict[str, str] = {
        "MYSQL_ROOT_PASSWORD": root_password,
        "MYSQL_DATABASE": database,
        "MYSQL_ROOT_HOST": "%",
        "LANG": "C.UTF-8",
    }
    if user != "root":
        container_env["MYSQL_USER"] = user
        container_env["MYSQL_PASSWORD"] = password
    if extra_env is not None:
        container_env.update(dict(extra_env))
    return container_env


def _build_mysql_replica_env(
    *,
    root_password: str,
    extra_env: Mapping[str, str] | None,
) -> dict[str, str]:
    """Build minimal replica container environment excluding database and application user variables."""
    replica_env: dict[str, str] = (
        {
            key: value
            for key, value in extra_env.items()
            if key not in {"MYSQL_DATABASE", "MYSQL_USER", "MYSQL_PASSWORD"}
        }
        if extra_env
        else {}
    )
    replica_env.update({
        "MYSQL_ROOT_PASSWORD": root_password,
        "MYSQL_ROOT_HOST": "%",
        "LANG": "C.UTF-8",
    })
    return replica_env


def _bootstrap_mysql_replication_primary(
    container: Container,
    *,
    root_password: str,
    replication_user: str,
    replication_password: str,
    effective_user: str,
    effective_password: str,
    lock_dir: Path | str | None,
) -> None:
    """Create the replication user and application user once per primary container under binlog."""
    fingerprint = compute_fingerprint(
        replication_user.encode("utf-8"),
        replication_password.encode("utf-8"),
        effective_user.encode("utf-8"),
        effective_password.encode("utf-8"),
    )
    quoted_repl_user = _quote_mysql_literal(replication_user)
    quoted_repl_pw = _quote_mysql_literal(replication_password)
    statements = [
        f"CREATE USER IF NOT EXISTS {quoted_repl_user}@'%' IDENTIFIED BY {quoted_repl_pw}",
        f"GRANT REPLICATION SLAVE ON *.* TO {quoted_repl_user}@'%'",
    ]
    if effective_user != "root":
        quoted_app_user = _quote_mysql_literal(effective_user)
        quoted_app_pw = _quote_mysql_literal(effective_password)
        statements.append(f"CREATE USER IF NOT EXISTS {quoted_app_user}@'%' IDENTIFIED BY {quoted_app_pw}")
    statements.append("FLUSH PRIVILEGES")
    sql = "; ".join(statements) + ";"

    def _configure() -> None:
        code, out = exec_mysql(container, sql, user="root", password=root_password, database=None, batch=False)
        if code != 0:
            detail = out.decode(errors="replace").strip()
            msg = f"Failed to bootstrap MySQL replication primary (exit {code}): {detail}"
            raise RuntimeError(msg)

    run_container_init_once(
        container,
        "mysql:replication_primary",
        fingerprint,
        _configure,
        lock_dir=lock_dir,
    )


def _bootstrap_mysql_replication_replica(
    container: Container,
    *,
    primary_alias: str,
    root_password: str,
    replication_user: str,
    replication_password: str,
    timeout: float,
    pause: float,
    lock_dir: Path | str | None,
) -> None:
    """Link the replica container to ``primary_alias``, enforce ``super_read_only``, and wait for replica threads."""
    fingerprint = compute_fingerprint(
        primary_alias.encode("utf-8"),
        replication_user.encode("utf-8"),
        replication_password.encode("utf-8"),
    )
    setup_sql = (
        "STOP REPLICA; "
        "RESET REPLICA ALL; "
        "CHANGE REPLICATION SOURCE TO "
        f"SOURCE_HOST={_quote_mysql_literal(primary_alias)}, "
        "SOURCE_PORT=3306, "
        f"SOURCE_USER={_quote_mysql_literal(replication_user)}, "
        f"SOURCE_PASSWORD={_quote_mysql_literal(replication_password)}, "
        "SOURCE_AUTO_POSITION=1, "
        "GET_SOURCE_PUBLIC_KEY=1; "
        "START REPLICA; "
        "SET GLOBAL read_only = ON; "
        "SET GLOBAL super_read_only = ON;"
    )
    status_sql = (
        "SELECT "
        "(SELECT SERVICE_STATE FROM performance_schema.replication_connection_status LIMIT 1), "
        "(SELECT SERVICE_STATE FROM performance_schema.replication_applier_status LIMIT 1);"
    )
    diag_sql = (
        "SELECT 'connection', SERVICE_STATE, LAST_ERROR_MESSAGE "
        "FROM performance_schema.replication_connection_status "
        "UNION ALL "
        "SELECT 'coordinator', SERVICE_STATE, LAST_ERROR_MESSAGE "
        "FROM performance_schema.replication_applier_status_by_coordinator "
        "UNION ALL "
        "SELECT 'worker', SERVICE_STATE, LAST_ERROR_MESSAGE "
        "FROM performance_schema.replication_applier_status_by_worker;"
    )

    def _configure() -> None:
        setup_code, setup_out = exec_mysql(
            container,
            setup_sql,
            user="root",
            password=root_password,
            database=None,
            batch=False,
        )
        if setup_code != 0:
            detail = setup_out.decode(errors="replace").strip()
            msg = f"Failed to configure MySQL replication replica (exit {setup_code}): {detail}"
            raise RuntimeError(msg)

        deadline = time.monotonic() + timeout
        last_status = ""
        while True:
            status_code, status_out = exec_mysql(
                container,
                status_sql,
                user="root",
                password=root_password,
                database=None,
            )
            decoded = status_out.decode(errors="replace").strip()
            if status_code == 0 and decoded.split("\t") == ["ON", "ON"]:
                return
            last_status = decoded or f"exit={status_code}"
            now = time.monotonic()
            if now >= deadline:
                _diag_code, diag_out = exec_mysql(
                    container,
                    diag_sql,
                    user="root",
                    password=root_password,
                    database=None,
                )
                diag_detail = diag_out.decode(errors="replace").strip()
                msg = (
                    f"MySQL replica threads did not reach ON within {timeout}s "
                    f"(status={last_status!r}, LAST_ERROR_MESSAGE diagnostics={diag_detail!r})."
                )
                raise RuntimeError(msg)
            time.sleep(min(pause, deadline - now))

    run_container_init_once(
        container,
        "mysql:replication_replica",
        fingerprint,
        _configure,
        lock_dir=lock_dir,
    )


def _resolve_mysql_replication_targets(
    *,
    name: str,
    base_db: str,
    isolation_level: XdistIsolationLevel,
    primary_host_port: int | None,
    replica_host_port: int | None,
) -> _MySQLReplicationTargets:
    """Resolve network, container names, DNS aliases, database name, and host ports for xdist isolation."""
    resolved_network, db_name = _resolve_mysql_targets(name, base_db, isolation_level)
    resolved_primary_name, _ = _resolve_mysql_targets(f"{name}-primary", base_db, isolation_level)
    resolved_replica_name, _ = _resolve_mysql_targets(f"{name}-replica", base_db, isolation_level)
    _sanitize_network_alias(resolved_network)
    worker_num = get_xdist_worker_num()
    transient = isolation_level == "server"
    unpin_ports = worker_num is not None and transient
    return _MySQLReplicationTargets(
        network=resolved_network,
        primary_name=resolved_primary_name,
        replica_name=resolved_replica_name,
        primary_alias=_sanitize_network_alias(resolved_primary_name),
        replica_alias=_sanitize_network_alias(resolved_replica_name),
        db_name=db_name,
        transient=transient,
        primary_host_port=None if unpin_ports else primary_host_port,
        replica_host_port=None if unpin_ports else replica_host_port,
    )


def _resolve_mysql_effective_credentials(
    container_env: Mapping[str, str],
    *,
    user: str,
    password: str,
    root_password: str,
) -> tuple[str, str, str]:
    """Derive effective root password, application user, and application password from container env."""
    effective_root_password = container_env.get("MYSQL_ROOT_PASSWORD", root_password)
    effective_user = container_env.get("MYSQL_USER", user)
    if not effective_user:
        msg = "MySQL user must be non-empty."
        raise ValueError(msg)
    effective_password = (
        effective_root_password if effective_user == "root" else container_env.get("MYSQL_PASSWORD", password)
    )
    return effective_root_password, effective_user, effective_password


def _build_mysql_replication_check(root_password: str) -> Callable[[ServiceContainer], bool]:
    """Build readiness probe verifying host TCP reachability before root ``SELECT 1``."""

    def check(_service: ServiceContainer) -> bool:
        if not tcp_port_open(_service.host, _service.port):
            return False
        code, _ = exec_mysql(
            _service.container,
            "SELECT 1",
            user="root",
            password=root_password,
            database=None,
        )
        return code == 0

    return check


def _verify_mysql_replica_connectivity(
    container: Container,
    *,
    replica_name: str,
    user: str,
    password: str,
    db_name: str,
) -> None:
    """Verify ``user`` can connect to ``db_name`` on the replica after initial GTID catch-up."""
    verify_code, verify_out = exec_mysql(
        container,
        "SELECT 1",
        user=user,
        password=password,
        database=db_name,
    )
    if verify_code != 0:
        detail = verify_out.decode(errors="replace").strip()
        msg = (
            f"MySQL replication fixture {replica_name!r}: user {user!r} "
            f"could not reach database {db_name!r} on replica (exit {verify_code}): {detail}"
        )
        raise RuntimeError(msg)


def _provision_mysql_database(
    container: Container,
    *,
    fixture_name: str,
    db_name: str,
    user: str,
    password: str,
    root_password: str,
    lock_dir: Path | str | None = None,
) -> None:
    """Ensure ``db_name`` exists and ``user`` has global privileges and verified login access."""
    quoted_db = _quote_mysql_identifier(db_name)
    setup_parts = [f"CREATE DATABASE IF NOT EXISTS {quoted_db}"]
    if user != "root":
        setup_parts.extend((
            f"GRANT ALL PRIVILEGES ON *.* TO {_quote_mysql_literal(user)}@'%'",
            "FLUSH PRIVILEGES",
        ))
    setup_sql = "; ".join(setup_parts) + ";"
    last_err = b""
    with container_file_lock(
        container,
        "{container_id}_db_init.lock",
        lock_dir=lock_dir,
        timeout=_DB_INIT_LOCK_TIMEOUT,
    ):
        for attempt in range(15):
            setup_code, setup_out = exec_mysql(container, setup_sql, user="root", password=root_password, batch=False)
            if setup_code == 0:
                verify_code, verify_out = exec_mysql(
                    container, "SELECT 1", user=user, password=password, database=db_name
                )
                if verify_code == 0:
                    return
                last_err = verify_out
            else:
                last_err = setup_out
            time.sleep(1 + attempt * 0.5)
    msg = (
        f"MySQL fixture {fixture_name!r}: user {user!r} could not reach database "
        f"{db_name!r} after 15 attempts. Last output: {last_err!r}"
    )
    raise RuntimeError(msg)


def _apply_mysql_init_sql(
    container: Container,
    *,
    db_name: str,
    root_password: str,
    init_sql: str | Path | Sequence[str | Path] | None,
    lock_dir: Path | str | None = None,
) -> None:
    """Execute ``init_sql`` statements once per ``(container, db_name)`` as ``root``."""
    run_container_init_scripts(
        container,
        f"mysql:{db_name}",
        init_sql,
        lambda statement: exec_mysql(
            container,
            statement,
            user="root",
            password=root_password,
            database=db_name,
            batch=False,
        ),
        error_prefix=f"MySQL init_sql failed on database {db_name!r}",
        lock_dir=lock_dir,
    )
