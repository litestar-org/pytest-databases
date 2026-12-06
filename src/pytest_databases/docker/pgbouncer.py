"""Clientless PgBouncer connection pooler container service fixtures."""

from __future__ import annotations

import dataclasses
import os
import socket
import struct
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest

from pytest_databases.helpers import build_service_url, env_port, make_connection_string, tcp_port_open
from pytest_databases.types import ServiceContainer

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from pytest_databases._service import DockerService
    from pytest_databases.docker.postgres import PostgresService

__all__ = (
    "DEFAULT_PGBOUNCER_IMAGE",
    "PgBouncerService",
    "is_pgbouncer_ready",
    "pgbouncer_image",
    "pgbouncer_pool_mode",
    "pgbouncer_port",
    "pgbouncer_service",
    "pgbouncer_statement_service",
    "pgbouncer_transaction_service",
    "provide_pgbouncer_service",
)

DEFAULT_PGBOUNCER_IMAGE = "edoburu/pgbouncer:v1.26.0-p0"
_VALID_POOL_MODES: frozenset[str] = frozenset({"session", "transaction", "statement"})
_PG_SSL_REQUEST = struct.pack("!II", 8, 80877103)
_PGBOUNCER_INTERNAL_PORT = 5432


@dataclasses.dataclass
class PgBouncerService(ServiceContainer):
    """Connection metadata for a PgBouncer container fronting a PostgreSQL service."""

    pool_mode: str
    user: str
    password: str
    database: str
    upstream: PostgresService

    @property
    def dsn(self) -> str:
        """Libpq keyword/value connection string targeting this PgBouncer endpoint.

        Returns:
            Formatted libpq connection string.
        """
        return make_connection_string(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            database=self.database,
        )

    @property
    def connection_config(self) -> dict[str, Any]:
        """Driver keyword arguments (``host``, ``port``, ``user``, ``database``, and optional ``password``).

        Returns:
            Dictionary of connection keyword arguments.
        """
        config: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "database": self.database,
        }
        if self.password:
            config["password"] = self.password
        return config

    @property
    def uri(self) -> str:
        """Standard ``postgresql://`` connection URI targeting this PgBouncer endpoint.

        Returns:
            Formatted PostgreSQL connection URI.
        """
        return self.url()

    def url(self, scheme: str = "postgresql", *, query: Mapping[str, str] | None = None) -> str:
        """Format a connection URL with a customizable driver scheme and optional query parameters.

        Args:
            scheme: URL scheme (for example ``"postgresql"``, ``"postgresql+psycopg"``, or ``"postgresql+asyncpg"``).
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
            path=self.database,
            query=query,
        )


def is_pgbouncer_ready(host: str, port: int, *, timeout: float = 1.0) -> bool:
    """Return whether ``host:port`` accepts TCP connections and answers a PostgreSQL ``SSLRequest`` probe.

    Args:
        host: PgBouncer host address.
        port: Published PgBouncer TCP port.
        timeout: Socket timeout in seconds.

    Returns:
        True when PgBouncer responds with ``b"N"`` or ``b"S"`` to ``SSLRequest``, otherwise False.
    """
    if not tcp_port_open(host, port, timeout=timeout):
        return False
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(_PG_SSL_REQUEST)
            return sock.recv(1) in {b"N", b"S"}
    except OSError:
        return False


@contextmanager
def provide_pgbouncer_service(
    docker_service: DockerService,
    postgres_service: PostgresService,
    *,
    image: str = DEFAULT_PGBOUNCER_IMAGE,
    pool_mode: str = "transaction",
    name: str | None = None,
    host_port: int | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 60,
    pause: float = 0.25,
) -> Generator[PgBouncerService, None, None]:
    """Start and validate a PgBouncer container fronting ``postgres_service``.

    Connects PgBouncer to ``postgres_service`` over the container bridge network via
    :meth:`~pytest_databases.types.ServiceContainer.internal_ip` on internal port ``5432`` and waits
    until PgBouncer answers a clientless PostgreSQL ``SSLRequest`` wire probe.

    Args:
        docker_service: Active container service manager.
        postgres_service: Running upstream PostgreSQL container service.
        image: PgBouncer container image tag.
        pool_mode: PgBouncer pooling mode (``"session"``, ``"transaction"``, or ``"statement"``).
        name: Logical container service name (defaults to ``f"pgbouncer-{pool_mode}"``).
        host_port: Optional pinned host TCP port.
        env: Optional extra environment variables merged into the PgBouncer container environment.
        timeout: Startup readiness timeout in seconds.
        pause: Polling interval in seconds between readiness probes.

    Yields:
        A configured :class:`PgBouncerService` instance.

    Raises:
        ValueError: If ``pool_mode`` is not one of ``"session"``, ``"transaction"``, or ``"statement"``.
    """
    if pool_mode not in _VALID_POOL_MODES:
        msg = f"Invalid PgBouncer pool_mode {pool_mode!r}; expected one of {sorted(_VALID_POOL_MODES)}."
        raise ValueError(msg)

    upstream_ip = postgres_service.internal_ip()
    container_env: dict[str, str] = {
        "DB_HOST": upstream_ip,
        "DB_PORT": str(_PGBOUNCER_INTERNAL_PORT),
        "DB_USER": postgres_service.user,
        "DB_PASSWORD": postgres_service.password,
        "DB_NAME": postgres_service.database,
        "AUTH_TYPE": "plain",
        "POOL_MODE": pool_mode,
        "LISTEN_PORT": str(_PGBOUNCER_INTERNAL_PORT),
        "MAX_CLIENT_CONN": "64",
        "DEFAULT_POOL_SIZE": "16",
    }
    if env:
        container_env.update(env)

    effective_user = container_env.get("DB_USER", postgres_service.user)
    effective_password = container_env.get("DB_PASSWORD", postgres_service.password)
    effective_database = container_env.get("DB_NAME", postgres_service.database)
    effective_pool_mode = container_env.get("POOL_MODE", pool_mode)

    def check(_service: ServiceContainer) -> bool:
        return is_pgbouncer_ready(_service.host, _service.port)

    with docker_service.run(
        image=image,
        check=check,
        container_port=_PGBOUNCER_INTERNAL_PORT,
        name=name or f"pgbouncer-{pool_mode}",
        env=container_env,
        timeout=timeout,
        pause=pause,
        host_port=host_port,
    ) as service:
        yield PgBouncerService(
            container=service.container,
            host=service.host,
            port=service.port,
            pool_mode=effective_pool_mode,
            user=effective_user,
            password=effective_password,
            database=effective_database,
            upstream=postgres_service,
        )


@pytest.fixture(autouse=False, scope="session")
def pgbouncer_image() -> str:
    """Return the PgBouncer container image tag from ``PGBOUNCER_IMAGE`` or the default tag."""
    return os.environ.get("PGBOUNCER_IMAGE", DEFAULT_PGBOUNCER_IMAGE)


@pytest.fixture(autouse=False, scope="session")
def pgbouncer_pool_mode() -> str:
    """Return the default PgBouncer pool mode from ``PGBOUNCER_POOL_MODE`` (default ``"transaction"``)."""
    return os.environ.get("PGBOUNCER_POOL_MODE", "transaction")


@pytest.fixture(autouse=False, scope="session")
def pgbouncer_port() -> int | None:
    """Return an optional pinned host port for the default PgBouncer container."""
    return env_port("PGBOUNCER_PORT")


@pytest.fixture(autouse=False, scope="session")
def pgbouncer_service(
    docker_service: DockerService,
    postgres_service: PostgresService,
    pgbouncer_image: str,
    pgbouncer_pool_mode: str,
    pgbouncer_port: int | None,
) -> Generator[PgBouncerService, None, None]:
    """Provide a session-scoped PgBouncer service fronting ``postgres_service``.

    Yields:
        Active :class:`PgBouncerService` instance.
    """
    with provide_pgbouncer_service(
        docker_service,
        postgres_service,
        image=pgbouncer_image,
        pool_mode=pgbouncer_pool_mode,
        host_port=pgbouncer_port,
    ) as service:
        yield service


@pytest.fixture(autouse=False, scope="session")
def pgbouncer_transaction_service(
    docker_service: DockerService,
    postgres_service: PostgresService,
    pgbouncer_image: str,
) -> Generator[PgBouncerService, None, None]:
    """Provide a session-scoped PgBouncer service configured in ``transaction`` pooling mode.

    Yields:
        Active :class:`PgBouncerService` instance.
    """
    with provide_pgbouncer_service(
        docker_service,
        postgres_service,
        image=pgbouncer_image,
        pool_mode="transaction",
    ) as service:
        yield service


@pytest.fixture(autouse=False, scope="session")
def pgbouncer_statement_service(
    docker_service: DockerService,
    postgres_service: PostgresService,
    pgbouncer_image: str,
) -> Generator[PgBouncerService, None, None]:
    """Provide a session-scoped PgBouncer service configured in ``statement`` pooling mode.

    Yields:
        Active :class:`PgBouncerService` instance.
    """
    with provide_pgbouncer_service(
        docker_service,
        postgres_service,
        image=pgbouncer_image,
        pool_mode="statement",
    ) as service:
        yield service
