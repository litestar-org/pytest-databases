"""RustFS S3-compatible object storage service fixtures."""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from pytest_databases.helpers import (
    TRUE_VALUES,
    S3ServiceSupport,
    env_port,
    env_positive_int,
    env_str,
    get_xdist_worker_num,
    http_get_ok,
    unverified_ssl_context,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from pytest_databases._service import DockerService

__all__ = (
    "DEFAULT_RUSTFS_STARTUP_TIMEOUT",
    "RUSTFS_IMAGE",
    "RustfsService",
    "provide_rustfs_service",
    "rustfs_access_key",
    "rustfs_default_bucket_name",
    "rustfs_env",
    "rustfs_image",
    "rustfs_mem_limit",
    "rustfs_platform",
    "rustfs_port",
    "rustfs_secret_key",
    "rustfs_secure",
    "rustfs_service",
    "rustfs_startup_timeout",
    "rustfs_tmpfs",
    "xdist_rustfs_isolation_level",
)

DEFAULT_RUSTFS_STARTUP_TIMEOUT = 30
RUSTFS_IMAGE = "rustfs/rustfs:latest"


@dataclass
class RustfsService(ServiceContainer, S3ServiceSupport):
    """Service container for RustFS object storage."""

    endpoint: str
    access_key: str
    secret_key: str
    secure: bool


@contextlib.contextmanager
def provide_rustfs_service(
    docker_service: DockerService,
    *,
    access_key: str,
    secret_key: str,
    secure: bool,
    default_bucket_name: str,
    isolation_level: XdistIsolationLevel,
    image: str = RUSTFS_IMAGE,
    host_port: int | None = None,
    timeout: int = DEFAULT_RUSTFS_STARTUP_TIMEOUT,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[RustfsService, None, None]:
    """Start a RustFS service container and create the default bucket with a SigV4-signed request.

    Args:
        docker_service: Container lifecycle manager.
        access_key: RustFS root access key.
        secret_key: RustFS root secret key.
        secure: Whether RustFS serves over TLS.
        default_bucket_name: Default S3 bucket created on startup.
        isolation_level: ``pytest-xdist`` isolation level.
        image: Container image tag.
        host_port: Optional pinned host TCP port for RustFS port 9000.
        timeout: Maximum seconds to wait for container readiness.
        tmpfs: Optional container tmpfs mount mapping.
        mem_limit: Optional container memory limit string.
        env: Optional extra environment variables merged over ``RUSTFS_ROOT_USER`` and ``RUSTFS_ROOT_PASSWORD``.
        platform: Optional container platform override.

    Yields:
        RustfsService: Started RustFS container service metadata.

    Raises:
        ValueError: If ``timeout`` is not a positive integer.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    ssl_ctx = unverified_ssl_context() if secure else None

    def check(_service: ServiceContainer) -> bool:
        scheme = "https" if secure else "http"
        url = f"{scheme}://{_service.host}:{_service.port}/health"
        return http_get_ok(url, timeout=2.0, ssl_context=ssl_ctx)

    worker_num = get_xdist_worker_num()
    name = "rustfs"
    transient = False

    if worker_num is not None and isolation_level == "server":
        name = f"{name}_{worker_num}"
        transient = True

    container_env: dict[str, str] = {
        "RUSTFS_ROOT_USER": access_key,
        "RUSTFS_ROOT_PASSWORD": secret_key,
    }
    if env:
        container_env.update(env)

    with docker_service.run(
        image=image,
        name=name,
        container_port=9000,
        timeout=timeout,
        pause=0.5,
        env=container_env,
        check=check,
        transient=transient,
        host_port=host_port,
        tmpfs=tmpfs,
        mem_limit=mem_limit,
        platform=platform,
    ) as service:
        rustfs_service = RustfsService(
            host=service.host,
            port=service.port,
            container=service.container,
            endpoint=f"{service.host}:{service.port}",
            access_key=access_key,
            secret_key=secret_key,
            secure=secure,
        )
        rustfs_service.ensure_bucket(default_bucket_name)
        yield rustfs_service


@pytest.fixture(scope="session")
def rustfs_image() -> str:
    """Default RustFS container image."""
    return RUSTFS_IMAGE


@pytest.fixture(scope="session")
def rustfs_access_key() -> str:
    """Default RustFS root access key."""
    return os.getenv("RUSTFS_ACCESS_KEY", "pytest-databases-rustfs")


@pytest.fixture(scope="session")
def rustfs_secret_key() -> str:
    """Default RustFS root secret key."""
    return os.getenv("RUSTFS_SECRET_KEY", "pytest-databases-rustfs-secret")


@pytest.fixture(scope="session")
def rustfs_secure() -> bool:
    """Whether RustFS connections use HTTPS."""
    return os.getenv("RUSTFS_SECURE", "false").lower() in TRUE_VALUES


@pytest.fixture(scope="session")
def xdist_rustfs_isolation_level() -> XdistIsolationLevel:
    """Default ``pytest-xdist`` isolation level for RustFS."""
    return "database"


@pytest.fixture(scope="session")
def rustfs_default_bucket_name(xdist_rustfs_isolation_level: XdistIsolationLevel) -> str:
    """Default bucket name provisioned on startup, isolated per ``pytest-xdist`` worker."""
    env_bucket = os.getenv("RUSTFS_DEFAULT_BUCKET_NAME")
    base_bucket = env_bucket or "pytest-databases"
    worker_num = get_xdist_worker_num()
    if worker_num is not None and (
        xdist_rustfs_isolation_level == "database" or (xdist_rustfs_isolation_level == "server" and not env_bucket)
    ):
        return f"{base_bucket}-{worker_num}"
    return base_bucket


@pytest.fixture(scope="session")
def rustfs_port() -> int | None:
    """Return an optional pinned host TCP port for RustFS (``RUSTFS_PORT``)."""
    return env_port("RUSTFS_PORT")


@pytest.fixture(scope="session")
def rustfs_startup_timeout() -> int:
    """Return the RustFS container startup timeout in seconds (``RUSTFS_STARTUP_TIMEOUT``)."""
    return env_positive_int("RUSTFS_STARTUP_TIMEOUT", DEFAULT_RUSTFS_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def rustfs_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for RustFS containers."""
    return None


@pytest.fixture(scope="session")
def rustfs_mem_limit() -> str | None:
    """Return an optional memory limit override for RustFS containers (``RUSTFS_MEM_LIMIT``)."""
    return env_str("RUSTFS_MEM_LIMIT")


@pytest.fixture(scope="session")
def rustfs_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables merged into RustFS containers."""
    return None


@pytest.fixture(scope="session")
def rustfs_platform() -> str | None:
    """Return an optional container platform override for RustFS (``RUSTFS_PLATFORM``)."""
    return env_str("RUSTFS_PLATFORM")


@pytest.fixture(scope="session")
def rustfs_service(
    docker_service: DockerService,
    rustfs_access_key: str,
    rustfs_secret_key: str,
    rustfs_secure: bool,
    rustfs_default_bucket_name: str,
    xdist_rustfs_isolation_level: XdistIsolationLevel,
    rustfs_image: str,
    rustfs_port: int | None,
    rustfs_startup_timeout: int,
    rustfs_tmpfs: dict[str, str] | None,
    rustfs_mem_limit: str | None,
    rustfs_env: Mapping[str, str] | None,
    rustfs_platform: str | None,
) -> Generator[RustfsService, None, None]:
    """Start a RustFS service container and provision the default bucket.

    Yields:
        RustfsService: Started RustFS container service metadata.
    """
    with provide_rustfs_service(
        docker_service,
        access_key=rustfs_access_key,
        secret_key=rustfs_secret_key,
        secure=rustfs_secure,
        default_bucket_name=rustfs_default_bucket_name,
        isolation_level=xdist_rustfs_isolation_level,
        image=rustfs_image,
        host_port=rustfs_port,
        timeout=rustfs_startup_timeout,
        tmpfs=rustfs_tmpfs,
        mem_limit=rustfs_mem_limit,
        env=rustfs_env,
        platform=rustfs_platform,
    ) as service:
        yield service
