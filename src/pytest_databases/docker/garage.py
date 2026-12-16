"""Garage S3-compatible distributed object storage service fixtures."""

from __future__ import annotations

import contextlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import filelock
import pytest

from pytest_databases.helpers import (
    S3ServiceSupport,
    create_s3_bucket,
    env_port,
    env_positive_int,
    env_str,
    get_xdist_worker_num,
    http_get_ok,
    tcp_port_open,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from pytest_databases._service import DockerService

__all__ = (
    "DEFAULT_GARAGE_ACCESS_KEY",
    "DEFAULT_GARAGE_ADMIN_TOKEN",
    "DEFAULT_GARAGE_IMAGE",
    "DEFAULT_GARAGE_REGION",
    "DEFAULT_GARAGE_RPC_SECRET",
    "DEFAULT_GARAGE_SECRET_KEY",
    "DEFAULT_GARAGE_STARTUP_TIMEOUT",
    "GarageService",
    "garage_access_key",
    "garage_admin_port",
    "garage_admin_token",
    "garage_default_bucket_name",
    "garage_env",
    "garage_image",
    "garage_mem_limit",
    "garage_platform",
    "garage_port",
    "garage_region",
    "garage_secret_key",
    "garage_service",
    "garage_startup_timeout",
    "garage_tmpfs",
    "provide_garage_service",
    "xdist_garage_isolation_level",
)

DEFAULT_GARAGE_STARTUP_TIMEOUT = 60
DEFAULT_GARAGE_IMAGE = "dxflrs/garage:v2.6.0"
DEFAULT_GARAGE_REGION = "us-east-1"
DEFAULT_GARAGE_ACCESS_KEY = "GK0123456789abcdef01234567"
DEFAULT_GARAGE_SECRET_KEY = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
DEFAULT_GARAGE_RPC_SECRET = "4425f5c26c5e11581d3223904324dcb5b5d5dfb14e5e7f35e38c595424f5f1e6"
DEFAULT_GARAGE_ADMIN_TOKEN = "pytest-databases-garage-admin-token"


@dataclass
class GarageService(ServiceContainer, S3ServiceSupport):
    """Service container for Garage object storage."""

    endpoint: str
    admin_endpoint: str
    access_key: str
    secret_key: str
    admin_token: str
    region: str
    secure: bool

    def ensure_bucket(self, bucket_name: str) -> None:
        """Create ``bucket_name`` using the configured Garage region unless it already exists."""
        create_s3_bucket(
            self.endpoint_url,
            bucket_name,
            access_key=self.access_key,
            secret_key=self.secret_key,
            region=self.region,
        )


def _write_garage_config(config_dir: Path, *, name: str, region: str) -> Path:
    """Write a locked, container-readable ``garage.toml`` configuration file for single-node runs."""
    if not region or any(char in region for char in ('"', "\n", "\r", "\\")):
        msg = f"Invalid Garage region: {region!r}"
        raise ValueError(msg)
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / f"{name}_garage.toml"
    content = (
        'metadata_dir = "/tmp/garage-meta"\n'
        'data_dir = "/tmp/garage-data"\n'
        'db_engine = "sqlite"\n'
        "replication_factor = 1\n\n"
        'rpc_bind_addr = "127.0.0.1:3901"\n'
        'rpc_public_addr = "127.0.0.1:3901"\n\n'
        "[s3_api]\n"
        f's3_region = "{region}"\n'
        'api_bind_addr = "0.0.0.0:3900"\n\n'
        "[admin]\n"
        'api_bind_addr = "0.0.0.0:3903"\n'
    )
    with filelock.FileLock(config_dir / f"{name}_garage.toml.lock"):
        if not config_path.exists() or config_path.read_text(encoding="utf-8") != content:
            config_path.write_text(content, encoding="utf-8")
            config_path.chmod(0o644)
    return config_path


@contextlib.contextmanager
def provide_garage_service(
    docker_service: DockerService,
    *,
    access_key: str = DEFAULT_GARAGE_ACCESS_KEY,
    secret_key: str = DEFAULT_GARAGE_SECRET_KEY,
    admin_token: str = DEFAULT_GARAGE_ADMIN_TOKEN,
    region: str = DEFAULT_GARAGE_REGION,
    default_bucket_name: str = "pytest-databases",
    isolation_level: XdistIsolationLevel = "database",
    image: str = DEFAULT_GARAGE_IMAGE,
    host_port: int | None = None,
    admin_host_port: int | None = None,
    timeout: int = DEFAULT_GARAGE_STARTUP_TIMEOUT,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[GarageService, None, None]:
    """Start a single-node Garage container and provision the default S3 bucket.

    Args:
        docker_service: Container lifecycle manager.
        access_key: S3 access key ID (``GK`` followed by 24 hex characters).
        secret_key: 64-character hex S3 secret access key.
        admin_token: Bearer token for Garage's Admin HTTP API on port ``3903``.
        region: S3 region configured on ``[s3_api]``.
        default_bucket_name: Default S3 bucket created on startup.
        isolation_level: ``pytest-xdist`` isolation level.
        image: Container image tag.
        host_port: Optional pinned host TCP port for Garage S3 port ``3900``.
        admin_host_port: Optional pinned host TCP port for Garage Admin API port ``3903``.
        timeout: Maximum seconds to wait for container readiness.
        tmpfs: Optional container tmpfs mount mapping.
        mem_limit: Optional container memory limit string.
        env: Optional extra environment variables merged into the container environment.
        platform: Optional container platform override.

    Yields:
        GarageService: Started Garage container service metadata.

    Raises:
        ValueError: If ``timeout`` is not a positive integer or ``region`` is invalid.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    worker_num = get_xdist_worker_num()
    name = "garage"
    transient = False
    if worker_num is not None and isolation_level == "server":
        name = f"{name}_{worker_num}"
        transient = True

    container_env: dict[str, str] = {
        "GARAGE_RPC_SECRET": DEFAULT_GARAGE_RPC_SECRET,
        "GARAGE_ADMIN_TOKEN": admin_token,
        "GARAGE_DEFAULT_ACCESS_KEY": access_key,
        "GARAGE_DEFAULT_SECRET_KEY": secret_key,
        "GARAGE_DEFAULT_BUCKET": default_bucket_name,
    }
    if env:
        container_env.update(env)

    raw_temp_dir = getattr(docker_service, "temp_dir", None)
    temp_ctx: contextlib.AbstractContextManager[str] | None = None
    if isinstance(raw_temp_dir, (str, Path)):
        config_dir = Path(raw_temp_dir)
    else:
        tmp_dir_obj = tempfile.TemporaryDirectory(prefix="pytest-databases-garage-")
        temp_ctx = tmp_dir_obj
        config_dir = Path(tmp_dir_obj.name)

    def check(_service: ServiceContainer) -> bool:
        if not tcp_port_open(_service.host, _service.port):
            return False
        try:
            resolved_admin = docker_service.resolve_port(_service.container, 3903)
        except RuntimeError:
            return False
        if not isinstance(resolved_admin, int):
            return http_get_ok(f"http://{_service.host}:{_service.port}/health", timeout=2.0)
        return http_get_ok(f"http://{_service.host}:{resolved_admin}/health", timeout=2.0)

    try:
        config_path = _write_garage_config(config_dir, name=name, region=region)
        with docker_service.run(
            image=image,
            name=name,
            command=["/garage", "server", "--single-node", "--default-bucket"],
            container_port=3900,
            extra_ports={3903: admin_host_port},
            volumes={str(config_path): {"bind": "/etc/garage.toml", "mode": "ro"}},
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
            resolved_admin = docker_service.resolve_port(service.container, 3903)
            admin_port = resolved_admin if isinstance(resolved_admin, int) else service.port
            garage_handle = GarageService(
                host=service.host,
                port=service.port,
                container=service.container,
                endpoint=f"{service.host}:{service.port}",
                admin_endpoint=f"http://{service.host}:{admin_port}",
                access_key=access_key,
                secret_key=secret_key,
                admin_token=admin_token,
                region=region,
                secure=False,
            )
            garage_handle.ensure_bucket(default_bucket_name)
            yield garage_handle
    finally:
        if temp_ctx is not None:
            temp_ctx.__exit__(None, None, None)


@pytest.fixture(scope="session")
def garage_image() -> str:
    """Default Garage container image."""
    return env_str("GARAGE_IMAGE") or DEFAULT_GARAGE_IMAGE


@pytest.fixture(scope="session")
def garage_access_key() -> str:
    """Default Garage S3 access key ID (``GARAGE_ACCESS_KEY``)."""
    return os.getenv("GARAGE_ACCESS_KEY", DEFAULT_GARAGE_ACCESS_KEY)


@pytest.fixture(scope="session")
def garage_secret_key() -> str:
    """Default Garage S3 secret access key (``GARAGE_SECRET_KEY``)."""
    return os.getenv("GARAGE_SECRET_KEY", DEFAULT_GARAGE_SECRET_KEY)


@pytest.fixture(scope="session")
def garage_region() -> str:
    """Default Garage S3 signing region (``GARAGE_REGION``)."""
    return env_str("GARAGE_REGION") or DEFAULT_GARAGE_REGION


@pytest.fixture(scope="session")
def garage_admin_token() -> str:
    """Default Garage Admin API bearer token (``GARAGE_ADMIN_TOKEN``)."""
    return os.getenv("GARAGE_ADMIN_TOKEN", DEFAULT_GARAGE_ADMIN_TOKEN)


@pytest.fixture(scope="session")
def xdist_garage_isolation_level() -> XdistIsolationLevel:
    """Default ``pytest-xdist`` isolation level for Garage."""
    return "database"


@pytest.fixture(scope="session")
def garage_default_bucket_name(xdist_garage_isolation_level: XdistIsolationLevel) -> str:
    """Default bucket name provisioned on startup, isolated per ``pytest-xdist`` worker."""
    env_bucket = os.getenv("GARAGE_DEFAULT_BUCKET_NAME")
    base_bucket = env_bucket or "pytest-databases"
    worker_num = get_xdist_worker_num()
    if worker_num is not None and (
        xdist_garage_isolation_level == "database" or (xdist_garage_isolation_level == "server" and not env_bucket)
    ):
        return f"{base_bucket}-{worker_num}"
    return base_bucket


@pytest.fixture(scope="session")
def garage_port() -> int | None:
    """Return an optional pinned host TCP port for Garage S3 port ``3900`` (``GARAGE_PORT``)."""
    return env_port("GARAGE_PORT")


@pytest.fixture(scope="session")
def garage_admin_port() -> int | None:
    """Return an optional pinned host TCP port for Garage Admin API port ``3903`` (``GARAGE_ADMIN_PORT``)."""
    return env_port("GARAGE_ADMIN_PORT")


@pytest.fixture(scope="session")
def garage_startup_timeout() -> int:
    """Return the Garage container startup timeout in seconds (``GARAGE_STARTUP_TIMEOUT``)."""
    return env_positive_int("GARAGE_STARTUP_TIMEOUT", DEFAULT_GARAGE_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def garage_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for Garage containers."""
    return None


@pytest.fixture(scope="session")
def garage_mem_limit() -> str | None:
    """Return an optional memory limit override for Garage containers (``GARAGE_MEM_LIMIT``)."""
    return env_str("GARAGE_MEM_LIMIT")


@pytest.fixture(scope="session")
def garage_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables merged into Garage containers."""
    return None


@pytest.fixture(scope="session")
def garage_platform() -> str | None:
    """Return an optional container platform override for Garage (``GARAGE_PLATFORM``)."""
    return env_str("GARAGE_PLATFORM")


@pytest.fixture(scope="session")
def garage_service(
    docker_service: DockerService,
    garage_access_key: str,
    garage_secret_key: str,
    garage_admin_token: str,
    garage_region: str,
    garage_default_bucket_name: str,
    xdist_garage_isolation_level: XdistIsolationLevel,
    garage_image: str,
    garage_port: int | None,
    garage_admin_port: int | None,
    garage_startup_timeout: int,
    garage_tmpfs: dict[str, str] | None,
    garage_mem_limit: str | None,
    garage_env: Mapping[str, str] | None,
    garage_platform: str | None,
) -> Generator[GarageService, None, None]:
    """Start a single-node Garage service container and provision the default bucket.

    Yields:
        GarageService: Started Garage container service metadata.
    """
    with provide_garage_service(
        docker_service,
        access_key=garage_access_key,
        secret_key=garage_secret_key,
        admin_token=garage_admin_token,
        region=garage_region,
        default_bucket_name=garage_default_bucket_name,
        isolation_level=xdist_garage_isolation_level,
        image=garage_image,
        host_port=garage_port,
        admin_host_port=garage_admin_port,
        timeout=garage_startup_timeout,
        tmpfs=garage_tmpfs,
        mem_limit=garage_mem_limit,
        env=garage_env,
        platform=garage_platform,
    ) as service:
        yield service
