"""AWS service emulator fixtures (MiniStack by default, LocalStack opt-in) and in-container CLI helpers."""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from pytest_databases.helpers import (
    env_port,
    env_positive_int,
    env_str,
    exec_output_to_bytes,
    get_xdist_worker_num,
    http_get_ok,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence

    from docker.models.containers import Container

    from pytest_databases._service import ContainerService

__all__ = (
    "DEFAULT_LOCALSTACK_STARTUP_TIMEOUT",
    "LocalStackService",
    "localstack_access_key",
    "localstack_auth_token",
    "localstack_env",
    "localstack_image",
    "localstack_mem_limit",
    "localstack_platform",
    "localstack_port",
    "localstack_region",
    "localstack_resource_prefix",
    "localstack_secret_key",
    "localstack_service",
    "localstack_services",
    "localstack_startup_timeout",
    "localstack_tmpfs",
    "provide_localstack_service",
    "xdist_localstack_isolation_level",
)

DEFAULT_LOCALSTACK_STARTUP_TIMEOUT = 60
_LOCALSTACK_GATEWAY_PORT = 4566
_DEFAULT_EMULATOR_IMAGE = "ministackorg/ministack:latest"

_LOCALSTACK_CLI = """\
if command -v awslocal >/dev/null 2>&1; then
    exec awslocal --region "$AWS_DEFAULT_REGION" "$@"
fi
if command -v aws >/dev/null 2>&1; then
    exec aws --endpoint-url=http://localhost:4566 --region "$AWS_DEFAULT_REGION" "$@"
fi
exit 127
"""
_HEALTH_PATHS: tuple[str, ...] = ("/_ministack/health", "/_localstack/health", "/health")


@dataclass
class LocalStackService(ServiceContainer):
    """Metadata and CLI helper for a running AWS emulator container (MiniStack or LocalStack)."""

    endpoint_url: str
    region: str
    access_key: str
    secret_key: str
    services: tuple[str, ...] | None
    resource_prefix: str

    def exec_aws_cli(self, *arguments: str) -> str:
        """Run an AWS command inside the emulator container without a host-side AWS client.

        Returns:
            Decoded stdout/stderr from the AWS CLI command.

        Raises:
            RuntimeError: If the AWS CLI command exits with a non-zero status.
        """
        exit_code, output = _exec_aws_cli(self.container, arguments)
        if exit_code != 0:
            command = " ".join(arguments)
            msg = f"LocalStack AWS CLI command failed ({command}): {output.strip()}"
            raise RuntimeError(msg)
        return output


@contextlib.contextmanager
def provide_localstack_service(
    container_service: ContainerService,
    localstack_image: str,
    localstack_region: str,
    localstack_access_key: str,
    localstack_secret_key: str,
    localstack_auth_token: str | None,
    localstack_services: tuple[str, ...] | None,
    localstack_resource_prefix: str,
    xdist_localstack_isolation_level: XdistIsolationLevel,
    *,
    host_port: int | None = None,
    timeout: int = DEFAULT_LOCALSTACK_STARTUP_TIMEOUT,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[LocalStackService, None, None]:
    """Start and yield a ready MiniStack or LocalStack service container.

    Args:
        container_service: Container lifecycle manager.
        localstack_image: Container image tag.
        localstack_region: Default AWS region.
        localstack_access_key: AWS access key ID.
        localstack_secret_key: AWS secret access key.
        localstack_auth_token: Optional LocalStack auth token.
        localstack_services: Optional allowlist of AWS service names.
        localstack_resource_prefix: Worker-scoped resource prefix.
        xdist_localstack_isolation_level: ``pytest-xdist`` isolation level.
        host_port: Optional pinned host TCP port for gateway port 4566.
        timeout: Maximum seconds to wait for container readiness.
        tmpfs: Optional container tmpfs mount mapping.
        mem_limit: Optional container memory limit string.
        env: Optional extra environment variables merged over AWS credentials, ``SERVICES``, and auth token.
        platform: Optional container platform override.

    Yields:
        A configured LocalStackService instance.

    Raises:
        ValueError: If ``timeout`` is not a positive integer.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    worker_num = get_xdist_worker_num()
    name = "localstack"
    transient = False
    if worker_num is not None and xdist_localstack_isolation_level == "server":
        name = f"{name}_{worker_num}"
        transient = True

    environment: dict[str, str] = {
        "AWS_ACCESS_KEY_ID": localstack_access_key,
        "AWS_DEFAULT_REGION": localstack_region,
        "AWS_SECRET_ACCESS_KEY": localstack_secret_key,
    }
    if localstack_services is not None:
        environment["SERVICES"] = ",".join(localstack_services)
    if localstack_auth_token is not None:
        environment["LOCALSTACK_AUTH_TOKEN"] = localstack_auth_token
    if env:
        environment.update(env)

    def check(service: ServiceContainer) -> bool:
        if not _health_is_ready(service.host, service.port):
            return False
        if localstack_services is not None and "sqs" not in localstack_services:
            return True
        exit_code, _ = _exec_aws_cli(service.container, ("sqs", "list-queues", "--output", "json"))
        return exit_code == 0

    with container_service.run(
        image=localstack_image,
        name=name,
        container_port=_LOCALSTACK_GATEWAY_PORT,
        env=environment,
        check=check,
        timeout=timeout,
        pause=0.5,
        transient=transient,
        host_port=host_port,
        tmpfs=tmpfs,
        mem_limit=mem_limit,
        platform=platform,
    ) as service:
        yield LocalStackService(
            host=service.host,
            port=service.port,
            container=service.container,
            endpoint_url=f"http://{service.host}:{service.port}",
            region=localstack_region,
            access_key=localstack_access_key,
            secret_key=localstack_secret_key,
            services=localstack_services,
            resource_prefix=localstack_resource_prefix,
        )


@pytest.fixture(scope="session")
def localstack_image() -> str:
    """Provide the MiniStack or LocalStack container image."""
    return os.getenv("LOCALSTACK_IMAGE", _DEFAULT_EMULATOR_IMAGE)


@pytest.fixture(scope="session")
def localstack_auth_token() -> str | None:
    """Provide an optional auth token for commercial LocalStack image opt-in."""
    return os.getenv("LOCALSTACK_AUTH_TOKEN")


@pytest.fixture(scope="session")
def localstack_region() -> str:
    """Provide the default AWS region for the emulator."""
    return os.getenv("LOCALSTACK_REGION", "us-east-1")


@pytest.fixture(scope="session")
def localstack_access_key() -> str:
    """Provide the test AWS access key ID for the emulator."""
    return os.getenv("LOCALSTACK_ACCESS_KEY", "test")


@pytest.fixture(scope="session")
def localstack_secret_key() -> str:
    """Provide the test AWS secret access key for the emulator."""
    return os.getenv("LOCALSTACK_SECRET_KEY", "test")


@pytest.fixture(scope="session")
def localstack_services() -> tuple[str, ...] | None:
    """Provide an optional allowlist of AWS service names to enable."""
    value = os.getenv("LOCALSTACK_SERVICES")
    if value is None:
        return None
    services = tuple(service.strip() for service in value.split(",") if service.strip())
    return services or None


@pytest.fixture(scope="session")
def xdist_localstack_isolation_level() -> XdistIsolationLevel:
    """Provide the pytest-xdist isolation level for MiniStack and LocalStack."""
    return "database"


@pytest.fixture(scope="session")
def localstack_resource_prefix() -> str:
    """Provide a worker-scoped resource name prefix for emulator tests."""
    if value := os.getenv("LOCALSTACK_RESOURCE_PREFIX"):
        return value
    worker_num = get_xdist_worker_num()
    if worker_num is None:
        return "pytest-databases-"
    return f"pytest-databases-{worker_num}-"


@pytest.fixture(scope="session")
def localstack_port() -> int | None:
    """Return an optional pinned host TCP port for LocalStack (``LOCALSTACK_PORT``)."""
    return env_port("LOCALSTACK_PORT")


@pytest.fixture(scope="session")
def localstack_startup_timeout() -> int:
    """Return the LocalStack emulator startup timeout in seconds (``LOCALSTACK_STARTUP_TIMEOUT``)."""
    return env_positive_int("LOCALSTACK_STARTUP_TIMEOUT", DEFAULT_LOCALSTACK_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def localstack_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for LocalStack containers."""
    return None


@pytest.fixture(scope="session")
def localstack_mem_limit() -> str | None:
    """Return an optional memory limit override for LocalStack containers (``LOCALSTACK_MEM_LIMIT``)."""
    return env_str("LOCALSTACK_MEM_LIMIT")


@pytest.fixture(scope="session")
def localstack_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables merged into LocalStack containers."""
    return None


@pytest.fixture(scope="session")
def localstack_platform() -> str | None:
    """Return an optional container platform override for LocalStack (``LOCALSTACK_PLATFORM``)."""
    return env_str("LOCALSTACK_PLATFORM")


@pytest.fixture(scope="session")
def localstack_service(
    container_service: ContainerService,
    localstack_image: str,
    localstack_region: str,
    localstack_access_key: str,
    localstack_secret_key: str,
    localstack_auth_token: str | None,
    localstack_services: tuple[str, ...] | None,
    localstack_resource_prefix: str,
    xdist_localstack_isolation_level: XdistIsolationLevel,
    localstack_port: int | None,
    localstack_startup_timeout: int,
    localstack_tmpfs: dict[str, str] | None,
    localstack_mem_limit: str | None,
    localstack_env: Mapping[str, str] | None,
    localstack_platform: str | None,
) -> Generator[LocalStackService, None, None]:
    """Start and yield a ready LocalStack service container.

    Yields:
        A configured LocalStackService instance.
    """
    with provide_localstack_service(
        container_service=container_service,
        localstack_image=localstack_image,
        localstack_region=localstack_region,
        localstack_access_key=localstack_access_key,
        localstack_secret_key=localstack_secret_key,
        localstack_auth_token=localstack_auth_token,
        localstack_services=localstack_services,
        localstack_resource_prefix=localstack_resource_prefix,
        xdist_localstack_isolation_level=xdist_localstack_isolation_level,
        host_port=localstack_port,
        timeout=localstack_startup_timeout,
        tmpfs=localstack_tmpfs,
        mem_limit=localstack_mem_limit,
        env=localstack_env,
        platform=localstack_platform,
    ) as service:
        yield service


def _exec_aws_cli(container: Container, arguments: Sequence[str]) -> tuple[int, str]:
    """Execute an AWS CLI command inside the emulator container.

    Args:
        container: Running emulator container instance.
        arguments: AWS CLI subcommand and arguments.

    Returns:
        Tuple of ``(exit_code, decoded_output)``.

    Raises:
        RuntimeError: If no exit code is returned or the CLI binary is missing.
    """
    result = container.exec_run(["sh", "-c", _LOCALSTACK_CLI, "pytest-databases", *arguments])
    output = exec_output_to_bytes(result.output).decode("utf-8", errors="replace")
    exit_code = result.exit_code
    if exit_code is None:
        msg = "LocalStack AWS CLI command did not return an exit code"
        raise RuntimeError(msg)
    if exit_code == 127:
        msg = "LocalStack or MiniStack image must provide the awslocal or aws CLI"
        raise RuntimeError(msg)
    return exit_code, output


def _health_is_ready(host: str, port: int, *, timeout: float = 2.0) -> bool:
    """Verify the emulator HTTP gateway health endpoint responds.

    Returns:
        True when any gateway health endpoint responds with HTTP 200.
    """
    return any(http_get_ok(f"http://{host}:{port}{path}", timeout=timeout) for path in _HEALTH_PATHS)
