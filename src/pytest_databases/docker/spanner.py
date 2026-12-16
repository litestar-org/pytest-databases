"""Google Cloud Spanner emulator container fixtures and HTTP REST provisioning."""

from __future__ import annotations

import contextlib
import datetime as dt
import http.client
import importlib
import json
import logging
import os
import threading
import time
import urllib.request
import warnings
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Any

import pytest

from pytest_databases.helpers import (
    env_port,
    env_positive_int,
    env_str,
    get_xdist_worker_num,
    raise_for_http_status,
    send_http_request,
    tcp_port_open,
)
from pytest_databases.types import ServiceContainer

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from docker.models.containers import Container

    from pytest_databases._service import DockerService
    from pytest_databases.types import XdistIsolationLevel

__all__ = (
    "DEFAULT_SPANNER_STARTUP_TIMEOUT",
    "SpannerService",
    "bootstrap_spanner_emulator",
    "configure_spanner_emulator_client_guards",
    "provide_spanner_service",
    "pytest_configure",
    "pytest_unconfigure",
    "restore_spanner_closed_stream_guards",
    "spanner_connection",
    "spanner_database_name",
    "spanner_env",
    "spanner_image",
    "spanner_instance_name",
    "spanner_mem_limit",
    "spanner_platform",
    "spanner_port",
    "spanner_project",
    "spanner_service",
    "spanner_startup_timeout",
    "spanner_tmpfs",
    "xdist_spanner_isolation_level",
)

DEFAULT_SPANNER_STARTUP_TIMEOUT = 60

_SPANNER_SESSION_MODULES = (
    "google.cloud.spanner_v1.database_sessions_manager",
    "google.cloud.spanner_v1._async.database_sessions_manager",
)
_SPANNER_LOGGER_NAMES = (
    "google.cloud.spanner_v1.database_sessions_manager",
    "database_sessions_manager",
    "google.cloud.spanner",
    "google.cloud.spanner_v1",
    "google.cloud.spanner_v1.session",
    "google.cloud.spanner_dbapi",
)
_POLLING_ATTR = "_MAINTENANCE_THREAD_POLLING_INTERVAL"
_FAST_POLLING_INTERVAL = dt.timedelta(milliseconds=100)
_STREAM_GUARD_MARKER = "_pytest_databases_stream_guard"
_MULTIPLEXED_SESSION_LOG_SUBSTRING = "Created multiplexed session."
_GUARD_LOCK = threading.RLock()


@dataclass
class _SpannerGuardState:
    had_metrics_env: bool
    saved_polling: list[tuple[Any, Any]]
    saved_levels: list[tuple[logging.Logger, int]]


@dataclass
class _SpannerGuardRuntime:
    guard_refcount: int = 0
    filter_refcount: int = 0
    saved_state: _SpannerGuardState | None = None
    installed_mux_filters: list[tuple[logging.Logger, _MultiplexedSessionLogFilter]] = field(default_factory=list)
    closed_stream_originals: dict[str, Any] = field(default_factory=dict)


_GUARD_RUNTIME = _SpannerGuardRuntime()


class _MultiplexedSessionLogFilter(logging.Filter):
    """Drop noisy Spanner emulator ``Created multiplexed session.`` log records."""

    def __init__(self, substring: str = _MULTIPLEXED_SESSION_LOG_SUBSTRING) -> None:
        super().__init__()
        self._substring = substring

    def filter(self, record: logging.LogRecord) -> bool:
        return self._substring not in record.getMessage()


@dataclass(init=False)
class SpannerService(ServiceContainer):
    """Container handle with gRPC and REST endpoints for Cloud Spanner emulator."""

    project: str
    database_name: str
    instance_name: str
    rest_port: int = 0

    def __init__(
        self,
        container: Container,
        host: str,
        port: int,
        project: str,
        database_name: str,
        instance_name: str,
        rest_port: int = 0,
        credentials: Any = None,
    ) -> None:
        """Initialize the service metadata.

        Args:
            container: Running emulator container.
            host: Host name the emulator is reachable on.
            port: Published emulator gRPC port.
            project: Emulator project ID.
            database_name: Database reserved for the current test process.
            instance_name: Emulator instance ID.
            rest_port: Published emulator REST port.
            credentials: Deprecated and ignored; credentials are built on access by :attr:`credentials`.
        """
        super().__init__(container=container, host=host, port=port)
        self.project = project
        self.database_name = database_name
        self.instance_name = instance_name
        self.rest_port = rest_port
        if credentials is not None:
            warnings.warn(
                "Passing 'credentials' to SpannerService is deprecated in v0.20.0 and will be removed in v1.0.0. "
                "The argument is ignored.",
                DeprecationWarning,
                stacklevel=2,
            )

    @property
    def endpoint(self) -> str:
        """GRPC endpoint for Cloud Spanner client connections."""
        return f"{self.host}:{self.port}"

    @property
    def emulator_host(self) -> str:
        """Host:port endpoint value formatted for ``SPANNER_EMULATOR_HOST``."""
        return f"{self.host}:{self.port}"

    @property
    def rest_endpoint(self) -> str:
        """HTTP REST endpoint for Cloud Spanner administration."""
        return f"{self.host}:{self.rest_port}"

    @property
    def database_path(self) -> str:
        """Full Cloud Spanner database resource path."""
        return f"projects/{self.project}/instances/{self.instance_name}/databases/{self.database_name}"

    @property
    def credentials(self) -> Any:
        """Deprecated AnonymousCredentials for Cloud Spanner emulator."""
        warnings.warn(
            "SpannerService.credentials is deprecated in v0.20.0 and will be removed in v1.0.0. "
            "Instantiate 'google.auth.credentials.AnonymousCredentials()' directly.",
            DeprecationWarning,
            stacklevel=2,
        )
        credentials_mod = importlib.import_module("google.auth.credentials")
        return credentials_mod.AnonymousCredentials()

    @property
    def client_options(self) -> Any:
        """Deprecated ClientOptions for Cloud Spanner emulator."""
        warnings.warn(
            "SpannerService.client_options is deprecated in v0.20.0 and will be removed in v1.0.0. "
            "Instantiate 'google.api_core.client_options.ClientOptions(api_endpoint=service.endpoint)' directly.",
            DeprecationWarning,
            stacklevel=2,
        )
        options_mod = importlib.import_module("google.api_core.client_options")
        return options_mod.ClientOptions(api_endpoint=self.endpoint)

    def url(self, scheme: str = "spanner+spanner") -> str:
        """Format a SQLAlchemy / DBAPI connection URL for this Spanner database.

        Args:
            scheme: URL scheme prefix (defaults to ``"spanner+spanner"``).

        Returns:
            Formatted Spanner database URL string.
        """
        return f"{scheme}:///{self.database_path}"


def bootstrap_spanner_emulator(
    host: str,
    rest_port: int,
    *,
    project: str,
    instance_name: str,
    database_name: str,
) -> None:
    """Create the Spanner emulator instance and database through the REST API.

    Args:
        host: Host where the emulator REST port is published.
        rest_port: Published host port of the emulator REST API (container port 9020).
        project: Google Cloud project identifier.
        instance_name: Spanner instance identifier.
        database_name: Spanner database identifier.
    """
    instance_url = f"http://{host}:{rest_port}/v1/projects/{project}/instances"
    instance_payload = {
        "instanceId": instance_name,
        "instance": {
            "config": f"projects/{project}/instanceConfigs/emulator-config",
            "displayName": "pytest-databases",
            "nodeCount": 1,
        },
    }
    database_url = f"http://{host}:{rest_port}/v1/projects/{project}/instances/{instance_name}/databases"
    database_payload = {
        "createStatement": f"CREATE DATABASE `{database_name}`",
    }
    _send_spanner_request_with_retry(instance_url, instance_payload)
    _send_spanner_request_with_retry(database_url, database_payload)


def restore_spanner_closed_stream_guards() -> None:
    """Restore original logger ``callHandlers`` methods once no guard contexts remain active."""
    with _GUARD_LOCK:
        if _GUARD_RUNTIME.guard_refcount > 0:
            return
        for logger_name, orig_call_handlers in list(_GUARD_RUNTIME.closed_stream_originals.items()):
            logger = logging.getLogger(logger_name)
            setattr(logger, "callHandlers", orig_call_handlers)
        _GUARD_RUNTIME.closed_stream_originals.clear()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Default ``SPANNER_DISABLE_BUILTIN_METRICS`` before the Spanner SDK is imported."""
    os.environ.setdefault("SPANNER_DISABLE_BUILTIN_METRICS", "true")


@pytest.hookimpl(trylast=True)
def pytest_unconfigure(config: pytest.Config) -> None:
    """Unwrap Spanner closed-stream logging guards when pytest exits."""
    restore_spanner_closed_stream_guards()


@contextlib.contextmanager
def configure_spanner_emulator_client_guards(
    *,
    suppress_multiplexed_session_logs: bool = True,
) -> Generator[None, None, None]:
    """Configure optional Google Cloud Spanner Python SDK defaults for local emulator sessions.

    Re-entrant across nested and interleaved callers using reference counting. Defaults
    ``SPANNER_DISABLE_BUILTIN_METRICS="true"`` while active when unset, lowers installed sync and async
    ``DatabaseSessionsManager._MAINTENANCE_THREAD_POLLING_INTERVAL`` to 100ms with restoration on final exit,
    clamps session-manager loggers to at least ``logging.WARNING``, optionally drops noisy
    ``Created multiplexed session.`` records via a deduplicated filter, and keeps closed pytest capture stream
    ``callHandlers`` guards installed until :func:`pytest_unconfigure`.
    """
    with _GUARD_LOCK:
        if _GUARD_RUNTIME.guard_refcount == 0:
            had_metrics_env = "SPANNER_DISABLE_BUILTIN_METRICS" in os.environ
            if not had_metrics_env:
                os.environ["SPANNER_DISABLE_BUILTIN_METRICS"] = "true"
            saved_polling: list[tuple[Any, Any]] = []
            for mod_name in _SPANNER_SESSION_MODULES:
                with contextlib.suppress(ImportError):
                    mod = importlib.import_module(mod_name)
                    manager_cls = getattr(mod, "DatabaseSessionsManager", None)
                    if manager_cls is not None and hasattr(manager_cls, _POLLING_ATTR):
                        saved_polling.append((manager_cls, getattr(manager_cls, _POLLING_ATTR)))
                        setattr(manager_cls, _POLLING_ATTR, _FAST_POLLING_INTERVAL)
            saved_levels: list[tuple[logging.Logger, int]] = []
            for logger_name in _SPANNER_LOGGER_NAMES:
                logger = logging.getLogger(logger_name)
                if logger_name not in _GUARD_RUNTIME.closed_stream_originals:
                    orig_call_handlers = _install_closed_stream_guard(logger)
                    if orig_call_handlers is not None:
                        _GUARD_RUNTIME.closed_stream_originals[logger_name] = orig_call_handlers
                saved_levels.append((logger, logger.level))
                if logger.getEffectiveLevel() < logging.WARNING:
                    logger.setLevel(logging.WARNING)
            _GUARD_RUNTIME.saved_state = _SpannerGuardState(
                had_metrics_env=had_metrics_env,
                saved_polling=saved_polling,
                saved_levels=saved_levels,
            )
        if suppress_multiplexed_session_logs:
            if _GUARD_RUNTIME.filter_refcount == 0:
                for logger_name in _SPANNER_LOGGER_NAMES:
                    logger = logging.getLogger(logger_name)
                    if not any(isinstance(existing, _MultiplexedSessionLogFilter) for existing in logger.filters):
                        log_filter = _MultiplexedSessionLogFilter()
                        logger.addFilter(log_filter)
                        _GUARD_RUNTIME.installed_mux_filters.append((logger, log_filter))
            _GUARD_RUNTIME.filter_refcount += 1
        _GUARD_RUNTIME.guard_refcount += 1
    try:
        yield
    finally:
        with _GUARD_LOCK:
            if suppress_multiplexed_session_logs:
                _GUARD_RUNTIME.filter_refcount = max(0, _GUARD_RUNTIME.filter_refcount - 1)
                if _GUARD_RUNTIME.filter_refcount == 0:
                    for logger, log_filter in reversed(_GUARD_RUNTIME.installed_mux_filters):
                        logger.removeFilter(log_filter)
                    _GUARD_RUNTIME.installed_mux_filters.clear()
            _GUARD_RUNTIME.guard_refcount = max(0, _GUARD_RUNTIME.guard_refcount - 1)
            if _GUARD_RUNTIME.guard_refcount == 0 and _GUARD_RUNTIME.saved_state is not None:
                saved_state = _GUARD_RUNTIME.saved_state
                _GUARD_RUNTIME.saved_state = None
                for logger, prev_level in reversed(saved_state.saved_levels):
                    logger.setLevel(prev_level)
                for manager_cls, prev_interval in reversed(saved_state.saved_polling):
                    setattr(manager_cls, _POLLING_ATTR, prev_interval)
                if not saved_state.had_metrics_env:
                    os.environ.pop("SPANNER_DISABLE_BUILTIN_METRICS", None)


@contextlib.contextmanager
def provide_spanner_service(
    docker_service: DockerService,
    spanner_image: str,
    spanner_project: str,
    spanner_instance_name: str,
    spanner_database_name: str,
    isolation_level: XdistIsolationLevel = "database",
    *,
    timeout: int = DEFAULT_SPANNER_STARTUP_TIMEOUT,
    host_port: int | None = None,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[SpannerService, None, None]:
    """Start and manage a Google Cloud Spanner emulator container.

    Args:
        docker_service: The container service manager.
        spanner_image: Container image for the emulator.
        spanner_project: Project identifier.
        spanner_instance_name: Instance identifier.
        spanner_database_name: Database identifier.
        isolation_level: Isolation level for xdist workers (database or server).
        timeout: Maximum seconds to wait for emulator readiness.
        host_port: Optional pinned host TCP port for Spanner gRPC port 9010.
        tmpfs: Optional container tmpfs mount mapping.
        mem_limit: Optional container memory limit string.
        env: Optional extra environment variables passed to the container.
        platform: Optional container platform override.

    Yields:
        A SpannerService handle with host and port bindings.
    """
    worker_num = get_xdist_worker_num()
    name = "spanner"
    effective_db = spanner_database_name
    if worker_num is not None:
        if isolation_level == "server":
            name = f"{name}_{worker_num}"
        else:
            effective_db = f"{spanner_database_name}_{worker_num}"

    container_env: dict[str, str] | None = dict(env) if env is not None else None

    with (
        configure_spanner_emulator_client_guards(),
        docker_service.run(
            image=spanner_image,
            name=name,
            container_port=9010,
            extra_ports={9020: None},
            wait_for_log="gRPC server listening at",
            check=_is_spanner_ready,
            timeout=timeout,
            pause=0.5,
            host_port=host_port,
            tmpfs=tmpfs,
            mem_limit=mem_limit,
            env=container_env,
            platform=platform,
            transient=worker_num is not None and isolation_level == "server",
        ) as service,
    ):
        rest_port = docker_service.resolve_port(service.container, 9020)
        bootstrap_spanner_emulator(
            service.host,
            rest_port,
            project=spanner_project,
            instance_name=spanner_instance_name,
            database_name=effective_db,
        )
        yield SpannerService(
            host=service.host,
            port=service.port,
            container=service.container,
            project=spanner_project,
            instance_name=spanner_instance_name,
            database_name=effective_db,
            rest_port=rest_port,
        )


@pytest.fixture(scope="session")
def xdist_spanner_isolation_level() -> XdistIsolationLevel:
    """Determine Spanner xdist isolation mode (database or server)."""
    return "database"


@pytest.fixture(scope="session")
def spanner_project() -> str:
    """Project identifier for Cloud Spanner emulator."""
    return "emulator-test-project"


@pytest.fixture(scope="session")
def spanner_instance_name() -> str:
    """Instance identifier for Cloud Spanner emulator."""
    return "emulator-test-instance"


@pytest.fixture(scope="session")
def spanner_database_name() -> str:
    """Database identifier for Cloud Spanner emulator."""
    return "emulator-test-database"


@pytest.fixture(scope="session")
def spanner_image() -> str:
    """Container image for Cloud Spanner emulator."""
    return "gcr.io/cloud-spanner-emulator/emulator:latest"


@pytest.fixture(scope="session")
def spanner_startup_timeout() -> int:
    """Maximum seconds to wait for Spanner emulator readiness, honoring ``SPANNER_STARTUP_TIMEOUT``."""
    return env_positive_int("SPANNER_STARTUP_TIMEOUT", DEFAULT_SPANNER_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def spanner_port() -> int | None:
    """Return an optional pinned host TCP port for Spanner gRPC (``SPANNER_PORT``)."""
    return env_port("SPANNER_PORT")


@pytest.fixture(scope="session")
def spanner_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for Spanner emulator containers."""
    return None


@pytest.fixture(scope="session")
def spanner_mem_limit() -> str | None:
    """Return an optional memory limit override for Spanner emulator containers (``SPANNER_MEM_LIMIT``)."""
    return env_str("SPANNER_MEM_LIMIT")


@pytest.fixture(scope="session")
def spanner_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables for Spanner emulator containers."""
    return None


@pytest.fixture(scope="session")
def spanner_platform() -> str | None:
    """Return an optional container platform override for Spanner emulator (``SPANNER_PLATFORM``)."""
    return env_str("SPANNER_PLATFORM")


@pytest.fixture(autouse=False, scope="session")
def spanner_service(
    docker_service: DockerService,
    xdist_spanner_isolation_level: XdistIsolationLevel,
    spanner_image: str,
    spanner_project: str,
    spanner_instance_name: str,
    spanner_database_name: str,
    spanner_startup_timeout: int,
    spanner_port: int | None,
    spanner_tmpfs: dict[str, str] | None,
    spanner_mem_limit: str | None,
    spanner_env: Mapping[str, str] | None,
    spanner_platform: str | None,
) -> Generator[SpannerService, None, None]:
    """Start and manage a Google Cloud Spanner emulator container.

    Yields:
        A SpannerService handle with host and port bindings.
    """
    with provide_spanner_service(
        docker_service=docker_service,
        spanner_image=spanner_image,
        spanner_project=spanner_project,
        spanner_instance_name=spanner_instance_name,
        spanner_database_name=spanner_database_name,
        isolation_level=xdist_spanner_isolation_level,
        timeout=spanner_startup_timeout,
        host_port=spanner_port,
        tmpfs=spanner_tmpfs,
        mem_limit=spanner_mem_limit,
        env=spanner_env,
        platform=spanner_platform,
    ) as service:
        yield service


@pytest.fixture(autouse=False, scope="session")
def spanner_connection(
    spanner_service: SpannerService,
) -> Generator[Any, None, None]:
    """Provide a deprecated Cloud Spanner client connected to the emulator.

    Yields:
        Active google.cloud.spanner.Client instance.
    """
    warnings.warn(
        "The 'spanner_connection' fixture is deprecated in v0.20.0 and will be removed in v1.0.0. "
        "Use 'spanner_service' and instantiate your google.cloud.spanner.Client directly.",
        DeprecationWarning,
        stacklevel=2,
    )
    spanner = importlib.import_module("google.cloud.spanner")
    credentials_mod = importlib.import_module("google.auth.credentials")
    options_mod = importlib.import_module("google.api_core.client_options")
    client = spanner.Client(
        project=spanner_service.project,
        credentials=credentials_mod.AnonymousCredentials(),
        client_options=options_mod.ClientOptions(api_endpoint=spanner_service.endpoint),
    )
    try:
        yield client
    finally:
        client.close()


def _is_spanner_ready(service: ServiceContainer) -> bool:
    """Return whether the published Spanner emulator gRPC port is reachable on the host."""
    return tcp_port_open(service.host, service.port)


def _send_spanner_request_with_retry(
    url: str,
    payload: dict[str, Any],
    max_attempts: int = 10,
) -> None:
    """Send a JSON POST request to the Spanner REST API with retries for container readiness.

    Args:
        url: Target REST URL.
        payload: Request payload dictionary.
        max_attempts: Maximum retry attempts before raising.

    Raises:
        HTTPError: If the server returns an unexpected HTTP error code other than 409.
        URLError: If the connection fails after max attempts.
    """
    data = json.dumps(payload).encode("utf-8")
    for attempt in range(max_attempts):
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            status, resp_headers, body = send_http_request(req, timeout=5.0)
        except (OSError, http.client.HTTPException):
            if attempt == max_attempts - 1:
                raise
            time.sleep(0.5)
            continue
        if status >= 500 and attempt < max_attempts - 1:
            time.sleep(0.5)
            continue
        raise_for_http_status(url, status, body, headers=resp_headers, ok_statuses=(409,), require_2xx=True)
        return


def _is_handler_stream_closed(handler: logging.Handler) -> bool:
    stream = getattr(handler, "stream", None)
    return bool(stream is not None and getattr(stream, "closed", False))


def _dispatch_skipping_closed_streams(logger: logging.Logger, record: logging.LogRecord) -> None:
    current: logging.Logger | None = logger
    found = 0
    while current is not None:
        for handler in current.handlers:
            found += 1
            if record.levelno < handler.level or _is_handler_stream_closed(handler):
                continue
            try:
                handler.handle(record)
            except ValueError as exc:
                if "closed file" in str(exc).lower() or _is_handler_stream_closed(handler):
                    continue
                raise
        current = None if not current.propagate else current.parent
    if (
        found == 0
        and logging.lastResort
        and record.levelno >= logging.lastResort.level
        and not _is_handler_stream_closed(logging.lastResort)
    ):
        with contextlib.suppress(ValueError):
            logging.lastResort.handle(record)


def _install_closed_stream_guard(logger: logging.Logger) -> Any:
    orig_call_handlers: Any = logger.callHandlers
    if getattr(orig_call_handlers, _STREAM_GUARD_MARKER, False):
        return None

    @wraps(orig_call_handlers)
    def guarded_call_handlers(record: logging.LogRecord) -> None:
        _dispatch_skipping_closed_streams(logger, record)

    setattr(guarded_call_handlers, _STREAM_GUARD_MARKER, True)
    setattr(logger, "callHandlers", guarded_call_handlers)
    return orig_call_handlers
