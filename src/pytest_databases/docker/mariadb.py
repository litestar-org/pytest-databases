"""MariaDB container service fixtures."""

from __future__ import annotations

import contextlib
import os
import shlex
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pytest
from docker.errors import APIError

from pytest_databases.helpers import (
    build_service_url,
    container_file_lock,
    env_command,
    env_port,
    env_positive_int,
    env_str,
    exec_output_to_bytes,
    get_xdist_worker_num,
    normalize_command,
    run_container_init_scripts,
    tcp_port_open,
)
from pytest_databases.types import ServiceContainer

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence
    from pathlib import Path

    from docker.models.containers import Container

    from pytest_databases._service import DockerService
    from pytest_databases.types import XdistIsolationLevel

DEFAULT_MARIADB_STARTUP_TIMEOUT = 120
_DB_INIT_LOCK_TIMEOUT: float = 180.0

__all__ = (
    "DEFAULT_MARIADB_STARTUP_TIMEOUT",
    "MariaDBService",
    "exec_mariadb",
    "mariadb_113_service",
    "mariadb_114_service",
    "mariadb_118_service",
    "mariadb_122_service",
    "mariadb_123_service",
    "mariadb_130_service",
    "mariadb_131_service",
    "mariadb_command",
    "mariadb_database",
    "mariadb_env",
    "mariadb_image",
    "mariadb_init_sql",
    "mariadb_mem_limit",
    "mariadb_password",
    "mariadb_platform",
    "mariadb_port",
    "mariadb_root_password",
    "mariadb_service",
    "mariadb_shm_size",
    "mariadb_startup_timeout",
    "mariadb_tmpfs",
    "mariadb_user",
    "provide_mariadb_service",
    "xdist_mariadb_isolation_level",
)


@dataclass
class MariaDBService(ServiceContainer):
    """Service handle for a running MariaDB container."""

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
        """Format a MariaDB connection URL with a customizable driver scheme and optional query parameters.

        Args:
            scheme: URL scheme (for example ``"mysql"``, ``"mariadb+mariadbconnector"``, or ``"mysql+pymysql"``).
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
        """Execute ``sql`` via the in-container ``mariadb`` client over TCP loopback.

        Returns:
            Tuple of ``(exit_code, output_bytes)``.
        """
        return exec_mariadb(
            self.container,
            sql,
            user=self.user if user is None else user,
            password=self.password if password is None else password,
            database=self.db if database is None else database,
            batch=batch,
        )


def exec_mariadb(
    container: Container,
    sql: str,
    *,
    user: str = "root",
    password: str = "",
    database: str | None = None,
    batch: bool = True,
) -> tuple[int, bytes]:
    """Execute ``sql`` inside a MariaDB container using ``MYSQL_PWD`` authentication.

    Args:
        container: Running MariaDB container handle.
        sql: SQL statement(s) passed to ``mariadb -e``.
        user: MariaDB user name.
        password: Password passed via ``MYSQL_PWD`` environment variable.
        database: Optional target database name.
        batch: When ``True``, adds ``--batch --skip-column-names`` for clean scalar/tabular parsing.

    Returns:
        Tuple of ``(exit_code, output_bytes)``.
    """
    cmd = ["mariadb", "--protocol=tcp", "-h", "127.0.0.1", f"--user={user}"]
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
def provide_mariadb_service(
    docker_service: DockerService,
    image: str,
    name: str,
    isolation_level: XdistIsolationLevel,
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
    platform: str | None = None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
    timeout: int = DEFAULT_MARIADB_STARTUP_TIMEOUT,
    pause: float = 1.0,
) -> Generator[MariaDBService, None, None]:
    """Start and manage a MariaDB container service with ``performance_schema`` enabled by default.

    Effective root and application credentials are derived from the merged container environment when
    ``env`` overrides ``MARIADB_ROOT_PASSWORD``, ``MARIADB_USER``, or ``MARIADB_PASSWORD``. When the
    effective user is ``"root"``, the root password is used for both login verification and the yielded service.

    Yields:
        Active :class:`MariaDBService` instance bound to ``database`` (or ``<database>_<worker>`` under xdist).

    Raises:
        ValueError: If ``database``, ``user``, or ``timeout`` is invalid.
        RuntimeError: If database provisioning, user grants, or ``init_sql`` fails.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)
    base_db = _validate_mariadb_identifier(database)
    if not user:
        msg = "MariaDB user must be non-empty."
        raise ValueError(msg)
    resolved_name, db_name = _resolve_mariadb_targets(name, base_db, isolation_level)
    container_env = _build_mariadb_env(
        user=user,
        password=password,
        root_password=root_password,
        database=base_db,
        extra_env=env,
    )
    effective_root_password = container_env.get("MARIADB_ROOT_PASSWORD", root_password)
    effective_user = container_env.get("MARIADB_USER", user)
    if not effective_user:
        msg = "MariaDB user must be non-empty."
        raise ValueError(msg)
    effective_password = (
        effective_root_password if effective_user == "root" else container_env.get("MARIADB_PASSWORD", password)
    )

    def check(_service: ServiceContainer) -> bool:
        if not tcp_port_open(_service.host, _service.port):
            return False
        code, _ = exec_mariadb(_service.container, "SELECT 1", user="root", password=effective_root_password)
        return code == 0

    with docker_service.run(
        image=image,
        check=check,
        container_port=3306,
        name=resolved_name,
        command=_build_mariadb_command(command),
        env=container_env,
        timeout=timeout,
        pause=pause,
        transient=isolation_level == "server",
        shm_size=shm_size,
        mem_limit=mem_limit,
        platform=platform,
        host_port=host_port,
        tmpfs=tmpfs,
    ) as service:
        _provision_mariadb_database(
            service.container,
            fixture_name=resolved_name,
            db_name=db_name,
            user=effective_user,
            password=effective_password,
            root_password=effective_root_password,
            lock_dir=docker_service.temp_dir,
        )
        _apply_mariadb_init_sql(
            service.container,
            db_name=db_name,
            root_password=effective_root_password,
            init_sql=init_sql,
            lock_dir=docker_service.temp_dir,
        )
        yield MariaDBService(
            host=service.host,
            port=service.port,
            container=service.container,
            db=db_name,
            user=effective_user,
            password=effective_password,
        )


@pytest.fixture(scope="session")
def xdist_mariadb_isolation_level() -> XdistIsolationLevel:
    """Return the pytest-xdist isolation level for MariaDB."""
    return "database"


@pytest.fixture(scope="session")
def mariadb_user() -> str:
    """Return the MariaDB application user."""
    return os.getenv("MARIADB_USER", "app")


@pytest.fixture(scope="session")
def mariadb_password() -> str:
    """Return the MariaDB application password."""
    return os.getenv("MARIADB_PASSWORD", "super-secret")


@pytest.fixture(scope="session")
def mariadb_root_password() -> str:
    """Return the MariaDB root password."""
    return os.getenv("MARIADB_ROOT_PASSWORD", "super-secret")


@pytest.fixture(scope="session")
def mariadb_database() -> str:
    """Return the MariaDB database name."""
    return os.getenv("MARIADB_DATABASE", "db")


@pytest.fixture(scope="session")
def mariadb_image() -> str:
    """Return the default MariaDB container image from ``MARIADB_IMAGE`` or ``MARIADB_VERSION``."""
    explicit = os.getenv("MARIADB_IMAGE", "").strip()
    if explicit:
        return explicit
    version = os.getenv("MARIADB_VERSION", "").strip()
    if version:
        return f"mariadb:{version}"
    return "mariadb:11.4"


@pytest.fixture(scope="session")
def mariadb_port() -> int | None:
    """Return an optional pinned host port for MariaDB containers from ``MARIADB_PORT``."""
    return env_port("MARIADB_PORT")


@pytest.fixture(scope="session")
def mariadb_startup_timeout() -> int:
    """Return the startup readiness timeout in seconds for MariaDB containers."""
    return env_positive_int("MARIADB_STARTUP_TIMEOUT", DEFAULT_MARIADB_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def mariadb_shm_size() -> int | str | None:
    """Return an optional shared-memory size override for MariaDB containers."""
    return env_str("MARIADB_SHM_SIZE")


@pytest.fixture(scope="session")
def mariadb_mem_limit() -> str | None:
    """Return an optional memory limit override for MariaDB containers."""
    return env_str("MARIADB_MEM_LIMIT")


@pytest.fixture(scope="session")
def mariadb_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for MariaDB containers."""
    return None


@pytest.fixture(scope="session")
def mariadb_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables for MariaDB containers."""
    return None


@pytest.fixture(scope="session")
def mariadb_command() -> str | Sequence[str] | None:
    """Return an optional ``mariadbd`` command override for MariaDB containers."""
    return env_command("MARIADB_COMMAND")


@pytest.fixture(scope="session")
def mariadb_platform() -> str | None:
    """Return an optional container platform override for MariaDB containers."""
    return env_str("MARIADB_PLATFORM")


@pytest.fixture(scope="session")
def mariadb_init_sql() -> str | Path | Sequence[str | Path] | None:
    """Return optional initialization SQL statements or file paths for MariaDB databases."""
    return None


@pytest.fixture(autouse=False, scope="session")
def mariadb_service(
    docker_service: DockerService,
    xdist_mariadb_isolation_level: XdistIsolationLevel,
    mariadb_image: str,
    mariadb_user: str,
    mariadb_password: str,
    mariadb_root_password: str,
    mariadb_database: str,
    mariadb_port: int | None,
    mariadb_startup_timeout: int,
    mariadb_shm_size: int | str | None,
    mariadb_mem_limit: str | None,
    mariadb_tmpfs: dict[str, str] | None,
    mariadb_env: Mapping[str, str] | None,
    mariadb_command: str | Sequence[str] | None,
    mariadb_platform: str | None,
    mariadb_init_sql: str | Path | Sequence[str | Path] | None,
) -> Generator[MariaDBService, None, None]:
    """Provide the default MariaDB container service.

    Yields:
        Active :class:`MariaDBService` instance.
    """
    with provide_mariadb_service(
        docker_service=docker_service,
        image=mariadb_image,
        name="mariadb",
        isolation_level=xdist_mariadb_isolation_level,
        user=mariadb_user,
        password=mariadb_password,
        root_password=mariadb_root_password,
        database=mariadb_database,
        host_port=mariadb_port,
        command=mariadb_command,
        env=mariadb_env,
        shm_size=mariadb_shm_size,
        mem_limit=mariadb_mem_limit,
        tmpfs=mariadb_tmpfs,
        platform=mariadb_platform,
        init_sql=mariadb_init_sql,
        timeout=mariadb_startup_timeout,
    ) as service:
        yield service


def _make_mariadb_service_fixture(fixture_name: str, image: str, name: str, doc: str) -> Any:
    """Create a session-scoped MariaDB service fixture for a specific version tag."""

    def _fixture(
        docker_service: DockerService,
        xdist_mariadb_isolation_level: XdistIsolationLevel,
        mariadb_user: str,
        mariadb_password: str,
        mariadb_root_password: str,
        mariadb_database: str,
        mariadb_port: int | None,
        mariadb_startup_timeout: int,
        mariadb_shm_size: int | str | None,
        mariadb_mem_limit: str | None,
        mariadb_tmpfs: dict[str, str] | None,
        mariadb_env: Mapping[str, str] | None,
        mariadb_command: str | Sequence[str] | None,
        mariadb_platform: str | None,
        mariadb_init_sql: str | Path | Sequence[str | Path] | None,
    ) -> Generator[MariaDBService, None, None]:
        with provide_mariadb_service(
            docker_service=docker_service,
            image=image,
            name=name,
            isolation_level=xdist_mariadb_isolation_level,
            user=mariadb_user,
            password=mariadb_password,
            root_password=mariadb_root_password,
            database=mariadb_database,
            host_port=mariadb_port,
            command=mariadb_command,
            env=mariadb_env,
            shm_size=mariadb_shm_size,
            mem_limit=mariadb_mem_limit,
            tmpfs=mariadb_tmpfs,
            platform=mariadb_platform,
            init_sql=mariadb_init_sql,
            timeout=mariadb_startup_timeout,
        ) as service:
            yield service

    _fixture.__name__ = fixture_name
    _fixture.__qualname__ = fixture_name
    _fixture.__doc__ = doc
    _fixture.__module__ = __name__
    return pytest.fixture(autouse=False, scope="session")(_fixture)


mariadb_113_service = _make_mariadb_service_fixture(
    "mariadb_113_service",
    "mariadb:11.3",
    "mariadb-11.3",
    "Provide a running MariaDB 11.3 container service.",
)
mariadb_114_service = _make_mariadb_service_fixture(
    "mariadb_114_service",
    "mariadb:11.4",
    "mariadb-11.4",
    "Provide a running MariaDB 11.4 container service.",
)
mariadb_118_service = _make_mariadb_service_fixture(
    "mariadb_118_service",
    "mariadb:11.8",
    "mariadb-11.8",
    "Provide a running MariaDB 11.8 LTS container service.",
)
mariadb_122_service = _make_mariadb_service_fixture(
    "mariadb_122_service",
    "mariadb:12.2",
    "mariadb-12.2",
    "Provide a running MariaDB 12.2 container service.",
)
mariadb_123_service = _make_mariadb_service_fixture(
    "mariadb_123_service",
    "mariadb:12.3",
    "mariadb-12.3",
    "Provide a running MariaDB 12.3 container service.",
)
mariadb_130_service = _make_mariadb_service_fixture(
    "mariadb_130_service",
    "mariadb:13.0",
    "mariadb-13.0",
    "Provide a running MariaDB 13.0 container service.",
)
mariadb_131_service = _make_mariadb_service_fixture(
    "mariadb_131_service",
    image="mariadb:13.1",
    name="mariadb-13.1",
    doc="Session-scoped MariaDB 13.1 Rolling service fixture.",
)


def _validate_mariadb_identifier(name: str) -> str:
    """Validate that ``name`` fits MariaDB's 64-character identifier rules without NUL or control bytes."""
    if not name or len(name) > 64 or any(ord(ch) < 32 for ch in name):
        msg = f"Invalid MariaDB database identifier: {name!r}"
        raise ValueError(msg)
    return name


def _quote_mariadb_identifier(name: str) -> str:
    """Quote a MariaDB schema identifier with backticks."""
    return f"`{name.replace('`', '``')}`"


def _quote_mariadb_literal(value: str) -> str:
    """Quote a MariaDB string literal escaping backslashes and single quotes."""
    escaped = value.replace("\\", "\\\\").replace("'", "''")
    return f"'{escaped}'"


def _resolve_mariadb_targets(name: str, base_db: str, isolation_level: XdistIsolationLevel) -> tuple[str, str]:
    """Compute container logical name and database name for the active pytest-xdist worker."""
    worker_num = get_xdist_worker_num()
    if worker_num is None:
        return name, base_db
    suffix = f"_{worker_num}"
    if isolation_level == "server":
        return f"{name}{suffix}", base_db
    return name, _validate_mariadb_identifier(f"{base_db}{suffix}")


def _build_mariadb_command(command: str | Sequence[str] | None) -> str | list[str]:
    """Build ``mariadbd`` command flags keeping ``--performance-schema=ON`` unless explicitly overridden."""
    normalized = normalize_command(command)
    if normalized is None:
        return "--performance-schema=ON"
    args = shlex.split(normalized) if isinstance(normalized, str) else normalized
    has_perf_flag = any(
        arg.startswith(("--performance-schema", "--performance_schema", "--skip-performance-schema")) for arg in args
    )
    return args if has_perf_flag else ["--performance-schema=ON", *args]


def _build_mariadb_env(
    *,
    user: str,
    password: str,
    root_password: str,
    database: str,
    extra_env: Mapping[str, str] | None,
) -> dict[str, str]:
    """Compose container environment variables for MariaDB initialization."""
    container_env: dict[str, str] = {
        "MARIADB_ROOT_PASSWORD": root_password,
        "MARIADB_DATABASE": database,
        "MARIADB_ROOT_HOST": "%",
        "LANG": "C.UTF-8",
    }
    if user != "root":
        container_env["MARIADB_USER"] = user
        container_env["MARIADB_PASSWORD"] = password
    if extra_env is not None:
        container_env.update(dict(extra_env))
    return container_env


def _provision_mariadb_database(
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
    quoted_db = _quote_mariadb_identifier(db_name)
    setup_parts = [f"CREATE DATABASE IF NOT EXISTS {quoted_db}"]
    if user != "root":
        setup_parts.extend((
            f"GRANT ALL PRIVILEGES ON *.* TO {_quote_mariadb_literal(user)}@'%'",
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
            setup_code, setup_out = exec_mariadb(container, setup_sql, user="root", password=root_password, batch=False)
            if setup_code == 0:
                verify_code, verify_out = exec_mariadb(
                    container, "SELECT 1", user=user, password=password, database=db_name
                )
                if verify_code == 0:
                    return
                last_err = verify_out
            else:
                last_err = setup_out
            time.sleep(1 + attempt * 0.5)
    msg = (
        f"MariaDB fixture {fixture_name!r}: user {user!r} could not reach database "
        f"{db_name!r} after 15 attempts. Last output: {last_err!r}"
    )
    raise RuntimeError(msg)


def _apply_mariadb_init_sql(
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
        f"mariadb:{db_name}",
        init_sql,
        lambda statement: exec_mariadb(
            container,
            statement,
            user="root",
            password=root_password,
            database=db_name,
            batch=False,
        ),
        error_prefix=f"MariaDB init_sql failed on database {db_name!r}",
        lock_dir=lock_dir,
    )
