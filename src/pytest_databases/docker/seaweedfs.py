"""SeaweedFS S3-compatible object storage service fixtures."""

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
    tcp_port_open,
    unverified_ssl_context,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from pytest_databases._service import DockerService

__all__ = (
    "DEFAULT_SEAWEEDFS_STARTUP_TIMEOUT",
    "SEAWEEDFS_IMAGE",
    "SeaweedFSService",
    "provide_seaweedfs_service",
    "seaweedfs_access_key",
    "seaweedfs_default_bucket_name",
    "seaweedfs_env",
    "seaweedfs_image",
    "seaweedfs_mem_limit",
    "seaweedfs_platform",
    "seaweedfs_port",
    "seaweedfs_secret_key",
    "seaweedfs_secure",
    "seaweedfs_service",
    "seaweedfs_startup_timeout",
    "seaweedfs_tmpfs",
    "xdist_seaweedfs_isolation_level",
)

DEFAULT_SEAWEEDFS_STARTUP_TIMEOUT = 60
SEAWEEDFS_IMAGE = "chrislusf/seaweedfs:latest"


@dataclass
class SeaweedFSService(ServiceContainer, S3ServiceSupport):
    """Service container for SeaweedFS object storage."""

    endpoint: str
    access_key: str
    secret_key: str
    secure: bool


@contextlib.contextmanager
def provide_seaweedfs_service(
    docker_service: DockerService,
    *,
    access_key: str,
    secret_key: str,
    secure: bool,
    default_bucket_name: str,
    isolation_level: XdistIsolationLevel,
    image: str = SEAWEEDFS_IMAGE,
    host_port: int | None = None,
    timeout: int = DEFAULT_SEAWEEDFS_STARTUP_TIMEOUT,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[SeaweedFSService, None, None]:
    """Start a SeaweedFS ``weed mini`` container and create the default S3 bucket.

    Args:
        docker_service: Container lifecycle manager.
        access_key: S3 root access key ID.
        secret_key: S3 root secret access key.
        secure: Whether SeaweedFS S3 connections use TLS.
        default_bucket_name: Default S3 bucket created on startup.
        isolation_level: ``pytest-xdist`` isolation level.
        image: Container image tag.
        host_port: Optional pinned host TCP port for SeaweedFS S3 port ``8333``.
        timeout: Maximum seconds to wait for container readiness.
        tmpfs: Optional container tmpfs mount mapping.
        mem_limit: Optional container memory limit string.
        env: Optional extra environment variables merged over S3 credentials.
        platform: Optional container platform override.

    Yields:
        SeaweedFSService: Started SeaweedFS container service metadata.

    Raises:
        ValueError: If ``timeout`` is not a positive integer.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    ssl_ctx = unverified_ssl_context() if secure else None

    def check(_service: ServiceContainer) -> bool:
        if not tcp_port_open(_service.host, _service.port):
            return False
        scheme = "https" if secure else "http"
        url = f"{scheme}://{_service.host}:{_service.port}/readyz"
        return http_get_ok(url, timeout=2.0, ssl_context=ssl_ctx)

    worker_num = get_xdist_worker_num()
    name = "seaweedfs"
    transient = False

    if worker_num is not None and isolation_level == "server":
        name = f"{name}_{worker_num}"
        transient = True

    container_env: dict[str, str] = {
        "AWS_ACCESS_KEY_ID": access_key,
        "AWS_SECRET_ACCESS_KEY": secret_key,
    }
    if env:
        container_env.update(env)

    with docker_service.run(
        image=image,
        name=name,
        command=["mini", "-dir=/data", "-ip.bind=0.0.0.0"],
        container_port=8333,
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
        seaweedfs_handle = SeaweedFSService(
            host=service.host,
            port=service.port,
            container=service.container,
            endpoint=f"{service.host}:{service.port}",
            access_key=access_key,
            secret_key=secret_key,
            secure=secure,
        )
        seaweedfs_handle.ensure_bucket(default_bucket_name)
        yield seaweedfs_handle


@pytest.fixture(scope="session")
def seaweedfs_image() -> str:
    """Default SeaweedFS container image."""
    return env_str("SEAWEEDFS_IMAGE") or SEAWEEDFS_IMAGE


@pytest.fixture(scope="session")
def seaweedfs_access_key() -> str:
    """Default SeaweedFS S3 access key ID."""
    return os.getenv("SEAWEEDFS_ACCESS_KEY", "pytest-databases-seaweedfs")


@pytest.fixture(scope="session")
def seaweedfs_secret_key() -> str:
    """Default SeaweedFS S3 secret access key."""
    return os.getenv("SEAWEEDFS_SECRET_KEY", "pytest-databases-seaweedfs-secret")


@pytest.fixture(scope="session")
def seaweedfs_secure() -> bool:
    """Whether SeaweedFS S3 connections use HTTPS."""
    return os.getenv("SEAWEEDFS_SECURE", "false").lower() in TRUE_VALUES


@pytest.fixture(scope="session")
def xdist_seaweedfs_isolation_level() -> XdistIsolationLevel:
    """Default ``pytest-xdist`` isolation level for SeaweedFS."""
    return "database"


@pytest.fixture(scope="session")
def seaweedfs_default_bucket_name(xdist_seaweedfs_isolation_level: XdistIsolationLevel) -> str:
    """Default bucket name provisioned on startup, isolated per ``pytest-xdist`` worker."""
    env_bucket = os.getenv("SEAWEEDFS_DEFAULT_BUCKET_NAME")
    base_bucket = env_bucket or "pytest-databases"
    worker_num = get_xdist_worker_num()
    if worker_num is not None and (
        xdist_seaweedfs_isolation_level == "database"
        or (xdist_seaweedfs_isolation_level == "server" and not env_bucket)
    ):
        return f"{base_bucket}-{worker_num}"
    return base_bucket


@pytest.fixture(scope="session")
def seaweedfs_port() -> int | None:
    """Return an optional pinned host TCP port for SeaweedFS (``SEAWEEDFS_PORT``)."""
    return env_port("SEAWEEDFS_PORT")


@pytest.fixture(scope="session")
def seaweedfs_startup_timeout() -> int:
    """Return the SeaweedFS container startup timeout in seconds (``SEAWEEDFS_STARTUP_TIMEOUT``)."""
    return env_positive_int("SEAWEEDFS_STARTUP_TIMEOUT", DEFAULT_SEAWEEDFS_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def seaweedfs_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for SeaweedFS containers."""
    return None


@pytest.fixture(scope="session")
def seaweedfs_mem_limit() -> str | None:
    """Return an optional memory limit override for SeaweedFS containers (``SEAWEEDFS_MEM_LIMIT``)."""
    return env_str("SEAWEEDFS_MEM_LIMIT")


@pytest.fixture(scope="session")
def seaweedfs_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables merged into SeaweedFS containers."""
    return None


@pytest.fixture(scope="session")
def seaweedfs_platform() -> str | None:
    """Return an optional container platform override for SeaweedFS (``SEAWEEDFS_PLATFORM``)."""
    return env_str("SEAWEEDFS_PLATFORM")


@pytest.fixture(scope="session")
def seaweedfs_service(
    docker_service: DockerService,
    seaweedfs_access_key: str,
    seaweedfs_secret_key: str,
    seaweedfs_secure: bool,
    seaweedfs_default_bucket_name: str,
    xdist_seaweedfs_isolation_level: XdistIsolationLevel,
    seaweedfs_image: str,
    seaweedfs_port: int | None,
    seaweedfs_startup_timeout: int,
    seaweedfs_tmpfs: dict[str, str] | None,
    seaweedfs_mem_limit: str | None,
    seaweedfs_env: Mapping[str, str] | None,
    seaweedfs_platform: str | None,
) -> Generator[SeaweedFSService, None, None]:
    """Start a SeaweedFS service container and provision the default bucket.

    Yields:
        SeaweedFSService: Started SeaweedFS container service metadata.
    """
    with provide_seaweedfs_service(
        docker_service,
        access_key=seaweedfs_access_key,
        secret_key=seaweedfs_secret_key,
        secure=seaweedfs_secure,
        default_bucket_name=seaweedfs_default_bucket_name,
        isolation_level=xdist_seaweedfs_isolation_level,
        image=seaweedfs_image,
        host_port=seaweedfs_port,
        timeout=seaweedfs_startup_timeout,
        tmpfs=seaweedfs_tmpfs,
        mem_limit=seaweedfs_mem_limit,
        env=seaweedfs_env,
        platform=seaweedfs_platform,
    ) as service:
        yield service
