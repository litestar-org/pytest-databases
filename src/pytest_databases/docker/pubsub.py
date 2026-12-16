"""Google Cloud Pub/Sub emulator fixtures and clientless readiness probes."""

from __future__ import annotations

import contextlib
import os
import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from pytest_databases.helpers import env_port, env_positive_int, env_str, get_xdist_worker_num, http_get_ok
from pytest_databases.types import ServiceContainer, XdistIsolationLevel

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from pytest_databases._service import ContainerService

__all__ = (
    "DEFAULT_PUBSUB_STARTUP_TIMEOUT",
    "PUBSUB_EMULATOR_IMAGE",
    "PUBSUB_EMULATOR_PORT",
    "PubSubService",
    "provide_pubsub_service",
    "pubsub_env",
    "pubsub_image",
    "pubsub_mem_limit",
    "pubsub_platform",
    "pubsub_port",
    "pubsub_project",
    "pubsub_service",
    "pubsub_startup_timeout",
    "pubsub_tmpfs",
    "xdist_pubsub_isolation_level",
)

DEFAULT_PUBSUB_STARTUP_TIMEOUT = 60
PUBSUB_EMULATOR_IMAGE = "gcr.io/google.com/cloudsdktool/google-cloud-cli:596.0.0-emulators"
PUBSUB_EMULATOR_PORT = 8085


@dataclass
class PubSubService(ServiceContainer):
    """Metadata for a running Google Cloud Pub/Sub emulator container."""

    project: str
    emulator_host: str

    @property
    def endpoint(self) -> str:
        """The HTTP base endpoint URL for the Pub/Sub emulator."""
        return f"http://{self.host}:{self.port}"


@contextlib.contextmanager
def provide_pubsub_service(
    container_service: ContainerService,
    pubsub_image: str,
    pubsub_project: str,
    xdist_pubsub_isolation_level: XdistIsolationLevel,
    *,
    host_port: int | None = None,
    timeout: int = DEFAULT_PUBSUB_STARTUP_TIMEOUT,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[PubSubService, None, None]:
    """Start and validate a Google Cloud Pub/Sub emulator service container.

    Yields:
        A configured PubSubService instance.

    Raises:
        ValueError: If ``timeout`` is not a positive integer.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    worker_num = get_xdist_worker_num()
    container_name = "pubsub"
    transient = False
    if worker_num is not None and xdist_pubsub_isolation_level == "server":
        container_name = f"{container_name}_{worker_num}"
        transient = True

    container_env: dict[str, str] | None = dict(env) if env is not None else None

    with container_service.run(
        image=pubsub_image,
        command=shlex.join(_pubsub_start_command(pubsub_project)),
        name=container_name,
        container_port=PUBSUB_EMULATOR_PORT,
        wait_for_log="Server started",
        check=lambda s: _is_pubsub_responsive(s, project=pubsub_project),
        timeout=timeout,
        host_port=host_port,
        tmpfs=tmpfs,
        mem_limit=mem_limit,
        env=container_env,
        platform=platform,
        transient=transient,
    ) as service:
        yield PubSubService(
            container=service.container,
            host=service.host,
            port=service.port,
            project=pubsub_project,
            emulator_host=f"{service.host}:{service.port}",
        )


@pytest.fixture(scope="session")
def pubsub_image() -> str:
    """Provide the Google Cloud CLI emulators container image, optionally overridden by ``PUBSUB_IMAGE``."""
    return os.environ.get("PUBSUB_IMAGE", PUBSUB_EMULATOR_IMAGE)


@pytest.fixture(scope="session")
def pubsub_project() -> str:
    """Provide a worker-scoped Google Cloud project ID for Pub/Sub tests."""
    worker_num = get_xdist_worker_num()
    if worker_num is None:
        return "pytest-databases"
    return f"pytest-databases-{worker_num}"


@pytest.fixture(scope="session")
def xdist_pubsub_isolation_level() -> XdistIsolationLevel:
    """Provide the pytest-xdist isolation level for the Pub/Sub emulator."""
    return "database"


@pytest.fixture(scope="session")
def pubsub_port() -> int | None:
    """Return an optional pinned host TCP port for Pub/Sub (``PUBSUB_PORT``)."""
    return env_port("PUBSUB_PORT")


@pytest.fixture(scope="session")
def pubsub_startup_timeout() -> int:
    """Return the Pub/Sub emulator startup timeout in seconds (``PUBSUB_STARTUP_TIMEOUT``)."""
    return env_positive_int("PUBSUB_STARTUP_TIMEOUT", DEFAULT_PUBSUB_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def pubsub_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for Pub/Sub emulator containers."""
    return None


@pytest.fixture(scope="session")
def pubsub_mem_limit() -> str | None:
    """Return an optional memory limit override for Pub/Sub emulator containers (``PUBSUB_MEM_LIMIT``)."""
    return env_str("PUBSUB_MEM_LIMIT")


@pytest.fixture(scope="session")
def pubsub_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables for Pub/Sub emulator containers."""
    return None


@pytest.fixture(scope="session")
def pubsub_platform() -> str | None:
    """Return an optional container platform override for Pub/Sub emulator (``PUBSUB_PLATFORM``)."""
    return env_str("PUBSUB_PLATFORM")


@pytest.fixture(scope="session")
def pubsub_service(
    container_service: ContainerService,
    pubsub_image: str,
    pubsub_project: str,
    xdist_pubsub_isolation_level: XdistIsolationLevel,
    pubsub_port: int | None,
    pubsub_startup_timeout: int,
    pubsub_tmpfs: dict[str, str] | None,
    pubsub_mem_limit: str | None,
    pubsub_env: Mapping[str, str] | None,
    pubsub_platform: str | None,
) -> Generator[PubSubService, None, None]:
    """Start and validate a Google Cloud Pub/Sub emulator service container.

    Yields:
        A configured PubSubService instance.
    """
    with provide_pubsub_service(
        container_service=container_service,
        pubsub_image=pubsub_image,
        pubsub_project=pubsub_project,
        xdist_pubsub_isolation_level=xdist_pubsub_isolation_level,
        host_port=pubsub_port,
        timeout=pubsub_startup_timeout,
        tmpfs=pubsub_tmpfs,
        mem_limit=pubsub_mem_limit,
        env=pubsub_env,
        platform=pubsub_platform,
    ) as service:
        yield service


def _pubsub_start_command(project: str) -> list[str]:
    """Build the command-line argv to launch the Pub/Sub emulator.

    Returns:
        Command argument list.
    """
    return [
        "gcloud",
        "beta",
        "emulators",
        "pubsub",
        "start",
        f"--host-port=0.0.0.0:{PUBSUB_EMULATOR_PORT}",
        f"--project={project}",
    ]


def _is_pubsub_responsive(
    service: ServiceContainer,
    *,
    project: str = "pytest-databases",
    timeout: float = 2.0,
) -> bool:
    """Check whether the Pub/Sub emulator REST API is responding on ``/v1/projects/{project}/topics``.

    Returns:
        True when the REST endpoint responds with HTTP 200.
    """
    return http_get_ok(f"http://{service.host}:{service.port}/v1/projects/{project}/topics", timeout=timeout)
