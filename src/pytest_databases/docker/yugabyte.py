"""YugabyteDB distributed SQL service fixtures."""

from __future__ import annotations

import contextlib
import shlex
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest
from docker.errors import APIError

from pytest_databases.helpers import (
    container_file_lock,
    env_command,
    env_port,
    env_positive_int,
    env_str,
    exec_output_to_bytes,
    get_xdist_worker_num,
    normalize_command,
    tcp_port_open,
)
from pytest_databases.types import ServiceContainer

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence

    from docker.models.containers import Container

    from pytest_databases._service import DockerService
    from pytest_databases.types import XdistIsolationLevel

__all__ = (
    "DEFAULT_YUGABYTE_STARTUP_TIMEOUT",
    "YUGABYTE_DATABASE",
    "YUGABYTE_DB",
    "YUGABYTE_PASSWORD",
    "YUGABYTE_TSERVER_FLAGS",
    "YUGABYTE_USER",
    "YugabyteService",
    "is_transient_yugabyte_error",
    "provide_yugabyte_service",
    "xdist_yugabyte_isolation_level",
    "yugabyte_command",
    "yugabyte_database",
    "yugabyte_env",
    "yugabyte_image",
    "yugabyte_mem_limit",
    "yugabyte_password",
    "yugabyte_platform",
    "yugabyte_port",
    "yugabyte_service",
    "yugabyte_shm_size",
    "yugabyte_startup_timeout",
    "yugabyte_tmpfs",
    "yugabyte_user",
)

DEFAULT_YUGABYTE_STARTUP_TIMEOUT = 120
YUGABYTE_USER = "yugabyte"
YUGABYTE_PASSWORD = "yugabyte"
YUGABYTE_DB = "yugabyte"
YUGABYTE_DATABASE = "pytest_databases"
YUGABYTE_TSERVER_FLAGS = "reject_writes_min_disk_space_mb=128"
_TRANSIENT_YUGABYTE_ERROR_MARKERS: tuple[str, ...] = (
    "could not serialize access",
    "restart read required",
    "catalog version mismatch",
    "catalog snapshot used for this transaction has been invalidated",
    "mismatched_schema",
    "schema version mismatch",
    "conflict with higher priority transaction",
)


@dataclass
class YugabyteService(ServiceContainer):
    """Service container metadata for YugabyteDB."""

    database: str
    user: str
    password: str


def is_transient_yugabyte_error(output: str | bytes) -> bool:
    """Return whether ``output`` contains a transient YugabyteDB catalog or transaction conflict."""
    text = output.decode(errors="replace").lower() if isinstance(output, bytes) else output.lower()
    return any(marker in text for marker in _TRANSIENT_YUGABYTE_ERROR_MARKERS)


@contextlib.contextmanager
def provide_yugabyte_service(
    docker_service: DockerService,
    *,
    isolation_level: XdistIsolationLevel,
    image: str,
    user: str,
    password: str,
    database: str,
    host_port: int | None = None,
    timeout: int = DEFAULT_YUGABYTE_STARTUP_TIMEOUT,
    shm_size: int | str | None = None,
    mem_limit: str | None = None,
    tmpfs: dict[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    command: str | Sequence[str] | None = None,
    platform: str | None = None,
) -> Generator[YugabyteService, None, None]:
    """Start a YugabyteDB container, provision the test role and database, and verify readiness.

    Yields:
        YugabyteService: Started YugabyteDB container service metadata.

    Raises:
        ValueError: If ``timeout`` is not a positive integer.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    def yugabyte_responsive(_service: ServiceContainer) -> bool:
        exit_code, output = _exec_ysqlsh(_service.container, "SELECT 1")
        return exit_code == 0 and output.strip() == b"1"

    container_name = "yugabyte"
    db_name = database
    worker_num = get_xdist_worker_num()
    if worker_num is not None:
        suffix = f"_{worker_num}"
        if isolation_level == "server":
            container_name += suffix
        else:
            db_name += suffix

    effective_command = (
        normalize_command(command) or f"bin/yugabyted start --background=false --tserver_flags={YUGABYTE_TSERVER_FLAGS}"
    )

    with docker_service.run(
        image=image,
        container_port=5433,
        check=yugabyte_responsive,
        name=container_name,
        command=effective_command,
        env=dict(env) if env is not None else None,
        host_port=host_port,
        shm_size=shm_size,
        mem_limit=mem_limit,
        tmpfs=tmpfs,
        platform=platform,
        transient=isolation_level == "server",
        timeout=timeout,
        pause=1.0,
    ) as service:
        with container_file_lock(
            service.container,
            "{container_id}_db_init.lock",
            lock_dir=docker_service.temp_dir,
        ):
            _prepare_yugabyte_database(
                service.container,
                container_name,
                db_name,
                user,
                password,
            )

        last_output = b""
        for attempt in range(5):
            endpoint_code, endpoint_output = _validate_mapped_endpoint(
                service,
                db_name,
                user,
                password,
            )
            if endpoint_code == 0 and endpoint_output.strip() == b"1":
                break
            last_output = endpoint_output
            time.sleep(1 + attempt * 0.5)
        else:
            msg = (
                f"Yugabyte fixture {container_name!r}: mapped endpoint {service.host}:{service.port} "
                f"was not ready after 5 attempts. Last output: {last_output!r}"
            )
            raise RuntimeError(msg)

        yield YugabyteService(
            host=service.host,
            port=service.port,
            container=service.container,
            database=db_name,
            user=user,
            password=password,
        )


@pytest.fixture(scope="session")
def xdist_yugabyte_isolation_level() -> XdistIsolationLevel:
    """Default ``pytest-xdist`` isolation level for YugabyteDB."""
    return "database"


@pytest.fixture(scope="session")
def yugabyte_image() -> str:
    """Default YugabyteDB container image."""
    return "software.yugabyte.com/yugabytedb/yugabyte:latest"


@pytest.fixture(scope="session")
def yugabyte_user() -> str:
    """Default YugabyteDB user."""
    return YUGABYTE_USER


@pytest.fixture(scope="session")
def yugabyte_password() -> str:
    """Default YugabyteDB password."""
    return YUGABYTE_PASSWORD


@pytest.fixture(scope="session")
def yugabyte_database() -> str:
    """Default YugabyteDB database name."""
    return YUGABYTE_DATABASE


@pytest.fixture(scope="session")
def yugabyte_port() -> int | None:
    """Optional pinned host TCP port for YugabyteDB (``YUGABYTE_PORT``)."""
    return env_port("YUGABYTE_PORT")


@pytest.fixture(scope="session")
def yugabyte_startup_timeout() -> int:
    """Maximum seconds to wait for YugabyteDB container startup (``YUGABYTE_STARTUP_TIMEOUT``)."""
    return env_positive_int("YUGABYTE_STARTUP_TIMEOUT", DEFAULT_YUGABYTE_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def yugabyte_shm_size() -> int | str | None:
    """Optional shared-memory size override for the YugabyteDB container (``YUGABYTE_SHM_SIZE``)."""
    return env_str("YUGABYTE_SHM_SIZE")


@pytest.fixture(scope="session")
def yugabyte_mem_limit() -> str | None:
    """Optional memory limit override for the YugabyteDB container (``YUGABYTE_MEM_LIMIT``)."""
    return env_str("YUGABYTE_MEM_LIMIT")


@pytest.fixture(scope="session")
def yugabyte_tmpfs() -> dict[str, str] | None:
    """Optional tmpfs mount mapping for the YugabyteDB container."""
    return None


@pytest.fixture(scope="session")
def yugabyte_env() -> Mapping[str, str] | None:
    """Optional extra environment variables for the YugabyteDB container."""
    return None


@pytest.fixture(scope="session")
def yugabyte_command() -> str | Sequence[str] | None:
    """Optional container command override for YugabyteDB (``YUGABYTE_COMMAND``)."""
    return env_command("YUGABYTE_COMMAND")


@pytest.fixture(scope="session")
def yugabyte_platform() -> str | None:
    """Optional container platform override for YugabyteDB (``YUGABYTE_PLATFORM``)."""
    return env_str("YUGABYTE_PLATFORM")


@pytest.fixture(scope="session")
def yugabyte_service(
    docker_service: DockerService,
    xdist_yugabyte_isolation_level: XdistIsolationLevel,
    yugabyte_image: str,
    yugabyte_user: str,
    yugabyte_password: str,
    yugabyte_database: str,
    yugabyte_port: int | None,
    yugabyte_startup_timeout: int,
    yugabyte_shm_size: int | str | None,
    yugabyte_mem_limit: str | None,
    yugabyte_tmpfs: dict[str, str] | None,
    yugabyte_env: Mapping[str, str] | None,
    yugabyte_command: str | Sequence[str] | None,
    yugabyte_platform: str | None,
) -> Generator[YugabyteService, None, None]:
    """Provide a session-scoped YugabyteDB service container.

    Yields:
        YugabyteService: Started YugabyteDB container service metadata.
    """
    with provide_yugabyte_service(
        docker_service,
        isolation_level=xdist_yugabyte_isolation_level,
        image=yugabyte_image,
        user=yugabyte_user,
        password=yugabyte_password,
        database=yugabyte_database,
        host_port=yugabyte_port,
        timeout=yugabyte_startup_timeout,
        shm_size=yugabyte_shm_size,
        mem_limit=yugabyte_mem_limit,
        tmpfs=yugabyte_tmpfs,
        env=yugabyte_env,
        command=yugabyte_command,
        platform=yugabyte_platform,
    ) as service:
        yield service


def _quote_identifier(value: str) -> str:
    return f'"{value.replace(chr(34), chr(34) * 2)}"'


def _quote_literal(value: str) -> str:
    return f"'{value.replace(chr(39), chr(39) * 2)}'"


def _make_ysqlsh_command(
    sql: str,
    *,
    database: str = YUGABYTE_DB,
    user: str = YUGABYTE_USER,
    host: str = "$(hostname)",
    port: int | None = None,
) -> str:
    command_parts = [
        "bin/ysqlsh",
        f"-h {host}",
    ]
    if port is not None:
        command_parts.append(f"-p {port}")
    command_parts.extend([
        f"-U {shlex.quote(user)}",
        f"-d {shlex.quote(database)}",
        "-tAc",
        shlex.quote(sql),
    ])
    return " ".join(command_parts)


def _exec_ysqlsh(
    container: Container,
    sql: str,
    *,
    database: str = YUGABYTE_DB,
    user: str = YUGABYTE_USER,
    password: str | None = None,
) -> tuple[int, bytes]:
    environment = {"PGPASSWORD": password} if password is not None else None
    try:
        result = container.exec_run(
            [
                "sh",
                "-c",
                _make_ysqlsh_command(sql, database=database, user=user),
            ],
            environment=environment,
        )
    except APIError as exc:
        return -1, str(exc).encode()
    return result.exit_code if result.exit_code is not None else -1, exec_output_to_bytes(result.output)


def _make_role_sql(user: str, password: str) -> str:
    quoted_user = _quote_identifier(user)
    quoted_password = _quote_literal(password)
    quoted_user_literal = _quote_literal(user)
    return (
        "DO $$ BEGIN "
        f"IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = {quoted_user_literal}) THEN "
        f"CREATE ROLE {quoted_user} LOGIN PASSWORD {quoted_password}; "
        "ELSE "
        f"ALTER ROLE {quoted_user} WITH LOGIN PASSWORD {quoted_password}; "
        "END IF; "
        "END $$;"
    )


def _ensure_yugabyte_role(container: Container, user: str, password: str) -> tuple[bool, bytes]:
    exit_code, output = _exec_ysqlsh(container, _make_role_sql(user, password))
    return exit_code == 0, output


def _ensure_yugabyte_database(container: Container, database: str, user: str) -> tuple[bool, bytes]:
    quoted_database = _quote_identifier(database)
    quoted_database_literal = _quote_literal(database)
    quoted_user = _quote_identifier(user)
    exists_code, exists_output = _exec_ysqlsh(
        container,
        f"SELECT 1 FROM pg_database WHERE datname = {quoted_database_literal}",
    )
    if exists_code != 0:
        return False, exists_output

    if exists_output.strip() != b"1":
        create_code, create_output = _exec_ysqlsh(container, f"CREATE DATABASE {quoted_database} OWNER {quoted_user}")
        if create_code != 0:
            return False, create_output

    grant_code, grant_output = _exec_ysqlsh(
        container,
        f"GRANT ALL PRIVILEGES ON DATABASE {quoted_database} TO {quoted_user}",
    )
    if grant_code != 0:
        return False, grant_output

    schema_code, schema_output = _exec_ysqlsh(
        container,
        f"GRANT ALL PRIVILEGES ON SCHEMA public TO {quoted_user}",
        database=database,
    )
    return schema_code == 0, schema_output


def _verify_yugabyte_database_access(
    container: Container,
    database: str,
    user: str,
    password: str,
) -> tuple[bool, bytes]:
    exit_code, output = _exec_ysqlsh(
        container,
        "SELECT 1",
        database=database,
        user=user,
        password=password,
    )
    return exit_code == 0 and output.strip() == b"1", output


def _prepare_yugabyte_database(
    container: Container,
    container_name: str,
    database: str,
    user: str,
    password: str,
) -> None:
    last_output = b""
    for attempt in range(15):
        role_ready, role_output = _ensure_yugabyte_role(container, user, password)
        database_ready, database_output = (
            _ensure_yugabyte_database(container, database, user) if role_ready else (False, role_output)
        )
        access_ready, access_output = (
            _verify_yugabyte_database_access(container, database, user, password)
            if database_ready
            else (False, database_output)
        )
        if access_ready:
            return

        last_output = access_output
        time.sleep(1 + attempt * 0.5)

    msg = (
        f"Yugabyte fixture {container_name!r}: user {user!r} could not reach database "
        f"{database!r} after 15 attempts. Last output: {last_output!r}"
    )
    raise RuntimeError(msg)


def _validate_mapped_endpoint(
    service: ServiceContainer,
    database: str,
    user: str,
    password: str,
) -> tuple[int, bytes]:
    if not tcp_port_open(service.host, service.port, timeout=2.0):
        return 1, f"TCP port {service.host}:{service.port} is not open".encode()
    ready, output = _verify_yugabyte_database_access(service.container, database, user, password)
    return (0 if ready else 1), output
