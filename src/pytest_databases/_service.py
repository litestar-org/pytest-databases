"""Container lifecycle and service orchestration for test databases."""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import importlib
import os
import re
import tempfile
import time
import uuid
import warnings
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, cast

import filelock
import pytest
from docker.errors import APIError, DockerException, ImageNotFound, NotFound
from docker.types import EndpointConfig

from pytest_databases.helpers import TRUE_VALUES, exec_output_to_bytes, get_xdist_worker_id
from pytest_databases.runtime import (
    ContainerRuntimeConfig,
    RuntimeResolutionError,
    default_host_from_base_url,
    resolve_container_runtime,
)
from pytest_databases.types import PostgresBackend, PostgresServiceProtocol, ServiceContainer, get_container_internal_ip

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence
    from types import TracebackType

    from docker import DockerClient
    from docker.models.containers import Container
    from docker.types import Ulimit

__all__ = (
    "CONTAINER_HOST_OVERRIDE_ENV",
    "MANAGED_LABEL",
    "NETWORK_LABEL",
    "OWNER_LABEL",
    "POSTGRES_BACKEND_ENV",
    "SERVICE_LABEL",
    "SESSION_LOCK_DIR_ENV",
    "SKIP_UNAVAILABLE_RUNTIME_ENV",
    "ContainerService",
    "DockerService",
    "ServiceReadinessTimeoutError",
    "container_client",
    "container_runtime",
    "container_service",
    "derive_session_owner_id",
    "docker_client",
    "docker_service",
    "get_docker_client",
    "get_docker_host",
    "has_active_owner_sessions",
    "postgres_any_service",
    "pytest_addoption",
    "pytest_sessionfinish",
    "register_plugins",
    "remove_owned_networks",
    "resolve_postgres_backend",
    "should_keep_containers",
    "should_skip_unavailable_runtime",
    "stop_all_containers",
    "stop_owned_containers",
    "wait_for_container_health",
)

CONTAINER_HOST_OVERRIDE_ENV: str = "PYTEST_DATABASES_HOST"
OWNER_LABEL = "pytest_databases.owner"
SERVICE_LABEL = "pytest_databases.service"
MANAGED_LABEL = "pytest_databases"
NETWORK_LABEL = "pytest_databases.network"
POSTGRES_BACKEND_ENV: str = "PYTEST_DATABASES_POSTGRES_BACKEND"
SESSION_LOCK_DIR_ENV = "PYTEST_DATABASES_SESSION_LOCK_DIR"
SKIP_UNAVAILABLE_RUNTIME_ENV: str = "PYTEST_DATABASES_SKIP_UNAVAILABLE"
_VALID_POSTGRES_BACKENDS: frozenset[str] = frozenset({"docker", "embedded"})
_NON_RUNNING_ORPHAN_STATUSES: frozenset[str] = frozenset({"created", "exited", "dead", "stopped"})
_WAIT_FOR_LOG_TAIL: int = 200
_TIMEOUT_LOG_TAIL: int = 50
_RUNTIME_STASH_KEY = pytest.StashKey[ContainerRuntimeConfig]()
_REGISTERED_ATEXIT_RUNS: set[tuple[str, str]] = set()
_COMPLETED_SESSION_RUNS: set[tuple[str, str]] = set()
_ACTIVE_PROCESS_LEASES: dict[tuple[str, str], list[tuple[filelock.BaseFileLock, Path]]] = {}


class ServiceReadinessTimeoutError(TimeoutError, ValueError):
    """Raised when a container service fails readiness checks before the configured timeout."""


class ContainerService(AbstractContextManager):
    """Manager for ephemeral test database containers."""

    def __init__(
        self,
        client: DockerClient,
        tmp_path: Path,
        session: pytest.Session | None = None,
        runtime_config: ContainerRuntimeConfig | None = None,
        owner_id: str | None = None,
        *,
        keep_containers: bool = False,
        owns_client: bool = False,
        owned_temp_dir: tempfile.TemporaryDirectory[str] | None = None,
    ) -> None:
        self._client = client
        self._tmp_path = tmp_path
        self._session = session
        self._is_xdist = session is not None and get_xdist_worker_id() is not None
        self._runtime_config = runtime_config
        rootpath = session.config.rootpath if session is not None else Path.cwd()
        namespace = _resolve_session_namespace(session.config) if session is not None else None
        self._owner_id = owner_id if owner_id is not None else derive_session_owner_id(rootpath, namespace=namespace)
        self._run_id = self._derive_run_id(tmp_path)
        self._keep_containers = keep_containers
        self._owns_client = owns_client
        self._owned_temp_dir = owned_temp_dir
        self._session_lease: filelock.BaseFileLock | None = None
        self._session_lease_path: Path | None = None

    def __enter__(self) -> Self:
        _COMPLETED_SESSION_RUNS.discard((self._owner_id, self._run_id))
        ctrl_file = _get_ctrl_file(self._session) if self._session is not None else None
        keep = self._should_keep_containers()

        def _on_acquired(other_active: bool) -> None:
            if self._is_xdist and ctrl_file is not None:
                with filelock.FileLock(ctrl_file.with_suffix(".lock")):
                    if not ctrl_file.exists():
                        ctrl_file.write_text(self._owner_id, encoding="utf-8")
                        if not keep and not other_active:
                            self._stop_owned_containers()
            else:
                if ctrl_file is not None:
                    ctrl_file.write_text(self._owner_id, encoding="utf-8")
                if not keep and not other_active:
                    self._stop_owned_containers()

        try:
            self._session_lease, self._session_lease_path, _other_active = _acquire_session_lease(
                self._owner_id,
                self._run_id,
                on_acquired=_on_acquired,
            )
            if not self._is_xdist:
                _register_atexit_cleanup(
                    self._owner_id,
                    self._run_id,
                    self._runtime_config,
                    self._session.config if self._session is not None else None,
                    keep_containers=self._keep_containers,
                )
        except BaseException:
            if self._session_lease is not None or self._session_lease_path is not None:
                _release_session_lease(
                    self._owner_id,
                    self._run_id,
                    self._session_lease,
                    self._session_lease_path,
                )
                self._session_lease = None
                self._session_lease_path = None
            self._close_owned_resources()
            raise
        return self

    def __exit__(
        self,
        /,
        __exc_type: type[BaseException] | None,
        __exc_value: BaseException | None,
        __traceback: TracebackType | None,
    ) -> None:
        lease = self._session_lease
        lease_path = self._session_lease_path
        self._session_lease = None
        self._session_lease_path = None
        keep = self._should_keep_containers()
        run_key = (self._owner_id, self._run_id)

        def _on_last_session() -> None:
            if not self._is_xdist:
                if keep:
                    _COMPLETED_SESSION_RUNS.add(run_key)
                else:
                    self._stop_owned_containers()
                    _COMPLETED_SESSION_RUNS.add(run_key)

        try:
            other_active = _release_session_lease(
                self._owner_id,
                self._run_id,
                lease,
                lease_path,
                on_last_session=_on_last_session,
            )
            if not self._is_xdist and other_active and keep:
                _COMPLETED_SESSION_RUNS.add(run_key)
        finally:
            self._close_owned_resources()

    @classmethod
    def standalone(
        cls,
        *,
        runtime: ContainerRuntimeConfig | None = None,
        namespace: str | None = None,
        temp_dir: Path | None = None,
        keep_containers: bool = False,
    ) -> ContainerService:
        """Create a standalone ``ContainerService`` usable outside a pytest session.

        Resolves a container runtime (or reuses ``runtime``), constructs a client owned by the service context, and
        creates a managed temporary directory when ``temp_dir`` is omitted. Both resources are cleaned up on context
        exit.

        Args:
            runtime: Optional pre-resolved container runtime configuration.
            namespace: Optional namespace suffix mixed into the derived owner identifier.
            temp_dir: Optional directory for lock files; a managed temporary directory is created when omitted.
            keep_containers: Whether to retain containers on context exit.

        Returns:
            A configured ``ContainerService`` context manager.
        """
        resolved_runtime = runtime if runtime is not None else resolve_container_runtime()
        owned_temp_dir: tempfile.TemporaryDirectory[str] | None = None
        if temp_dir is None:
            owned_temp_dir = tempfile.TemporaryDirectory(prefix="pytest-databases-")
            resolved_tmp = Path(owned_temp_dir.name)
        else:
            resolved_tmp = Path(temp_dir)
            resolved_tmp.mkdir(parents=True, exist_ok=True)
        try:
            client = resolved_runtime.create_client()
        except BaseException:
            if owned_temp_dir is not None:
                owned_temp_dir.cleanup()
            raise
        owner_id = derive_session_owner_id(Path.cwd(), namespace=namespace)
        return cls(
            client=client,
            tmp_path=resolved_tmp,
            session=None,
            runtime_config=resolved_runtime,
            owner_id=owner_id,
            keep_containers=keep_containers,
            owns_client=True,
            owned_temp_dir=owned_temp_dir,
        )

    @property
    def owner_id(self) -> str:
        """Deterministic session owner identifier."""
        return self._owner_id

    @property
    def client(self) -> DockerClient:
        """Active Docker client managed by this service."""
        return self._client

    @property
    def temp_dir(self) -> Path:
        """Shared session temporary directory used for cross-worker lock files."""
        return self._tmp_path

    def container_name(self, service_name: str) -> str:
        """Generate a session-scoped container name.

        Args:
            service_name: The logical service identifier.

        Returns:
            A unique container name scoped by owner.
        """
        logical_name = service_name.removeprefix("pytest_databases_")
        return f"pytest_databases_{logical_name}_{self._owner_id}"

    def container_labels(self, service_name: str) -> dict[str, str]:
        """Generate metadata labels including ownership for container tracking.

        Args:
            service_name: The logical service identifier.

        Returns:
            Dictionary of container metadata labels.
        """
        logical_name = service_name.removeprefix("pytest_databases_")
        return {
            MANAGED_LABEL: "true",
            OWNER_LABEL: self._owner_id,
            SERVICE_LABEL: logical_name,
        }

    @staticmethod
    def _normalize_network_name(name: str) -> str:
        """Normalize a logical network name and reject empty values."""
        logical_name = name.strip().removeprefix("pytest_databases_").strip()
        if not logical_name:
            msg = "Network name must not be empty"
            raise ValueError(msg)
        return logical_name

    def network_name(self, name: str) -> str:
        """Generate a session-scoped container network name.

        Args:
            name: The logical network identifier.

        Returns:
            A unique network name scoped by owner.
        """
        logical_name = self._normalize_network_name(name)
        return f"pytest_databases_{logical_name}_{self._owner_id}"

    def network_labels(self, name: str) -> dict[str, str]:
        """Generate metadata labels including ownership for network tracking.

        Args:
            name: The logical network identifier.

        Returns:
            Dictionary of network metadata labels.
        """
        logical_name = self._normalize_network_name(name)
        return {
            MANAGED_LABEL: "true",
            OWNER_LABEL: self._owner_id,
            NETWORK_LABEL: logical_name,
        }

    def ensure_network(
        self,
        name: str,
        *,
        driver: str = "bridge",
        internal: bool = False,
    ) -> str:
        """Create or reuse a session-owned container network under a per-network lock.

        Args:
            name: Logical network identifier.
            driver: Network driver name (defaults to ``"bridge"``).
            internal: Whether to restrict external network access.

        Returns:
            The resolved session-scoped network name.
        """
        scoped_name = self.network_name(name)
        labels = self.network_labels(name)
        self._tmp_path.mkdir(parents=True, exist_ok=True)
        safe_net = re.sub(r"[^a-zA-Z0-9_.-]+", "_", scoped_name)
        with filelock.FileLock(self._tmp_path / f"{safe_net}.net.lock"):
            existing = self._client.networks.list(names=[scoped_name])
            if any(getattr(net, "name", None) == scoped_name for net in existing):
                return scoped_name
            try:
                self._client.networks.create(
                    scoped_name,
                    driver=driver,
                    internal=internal,
                    labels=labels,
                )
            except APIError as exc:
                if exc.status_code != 409:
                    raise
        return scoped_name

    @staticmethod
    def _normalize_network_options(
        network: str | None,
        network_aliases: Sequence[str] | None,
        *,
        network_mode: object = None,
    ) -> tuple[str | None, list[str]]:
        """Validate and normalize ``network`` and ``network_aliases`` options."""
        normalized_network: str | None
        if network is not None:
            if not isinstance(network, str) or not network.strip():
                msg = "network must not be empty"
                raise ValueError(msg)
            normalized_network = network.strip()
        else:
            normalized_network = None

        if normalized_network is not None and network_mode is not None:
            msg = "network and network_mode cannot be used together"
            raise ValueError(msg)

        cleaned_aliases: list[str] = []
        if network_aliases is not None:
            if isinstance(network_aliases, (str, bytes)):
                msg = "network_aliases must be a sequence of strings, not a single str or bytes"
                raise ValueError(msg)
            for alias in network_aliases:
                if not isinstance(alias, str) or not alias.strip():
                    msg = "network_aliases entries must be non-empty strings"
                    raise ValueError(msg)
                cleaned_aliases.append(alias.strip())
            if cleaned_aliases and normalized_network is None:
                msg = "network_aliases requires network to be specified"
                raise ValueError(msg)

        return normalized_network, cleaned_aliases

    def resolve_service_host(self, container_host: str = "127.0.0.1") -> str:
        """Resolve the reachable host for container port communication.

        Args:
            container_host: The requested container host default.

        Returns:
            The resolved reachable host string.
        """
        if container_host != "127.0.0.1":
            return container_host
        host_override = os.getenv(CONTAINER_HOST_OVERRIDE_ENV, "").strip()
        if host_override:
            return host_override
        if self._runtime_config is not None:
            return default_host_from_base_url(self._runtime_config.endpoint)
        return "127.0.0.1"

    @staticmethod
    def resolve_port(
        container: Container,
        container_port: int,
        protocol: str = "tcp",
    ) -> int:
        """Extract the bound host port for a given container port and protocol.

        Args:
            container: The container instance.
            container_port: Internal container port number.
            protocol: Communication protocol (tcp, udp, or both).

        Returns:
            The host port integer.
        """
        container.reload()
        return _resolve_binding(container, container_port, protocol)

    @staticmethod
    def get_internal_network_ip(
        container: Container,
        network_name: str | None = None,
    ) -> str:
        """Extract the internal network IP address of the container.

        Args:
            container: The container to inspect.
            network_name: Optional network name to read IP address from.

        Returns:
            The internal IP address string.
        """
        return get_container_internal_ip(container, network_name=network_name)

    def _try_remove_orphan_container(self, container_name: str) -> bool:
        """Inspect and remove a non-running orphan container holding ``container_name``.

        Returns ``True`` when the container has already vanished or was removed, and ``False`` when the container
        is still running, restarting, paused, or cannot be inspected or removed.
        """
        try:
            orphan = self._client.containers.get(container_name)
        except NotFound:
            return True
        except APIError:
            return False
        status = getattr(orphan, "status", None)
        if status not in _NON_RUNNING_ORPHAN_STATUSES:
            return False
        try:
            orphan.remove(force=True)
        except NotFound:
            return True
        except APIError:
            return False
        return True

    def run_container(
        self,
        image: str,
        *args: Any,
        service_name: str,
        network: str | None = None,
        network_aliases: Sequence[str] | None = None,
        **kwargs: Any,
    ) -> Container:
        """Create a managed container with session ownership labels.

        Recovers once from HTTP 409 name conflicts caused by non-running orphan containers without consuming
        the dynamic port collision retry budget.

        Args:
            image: The container image to run.
            *args: Positional arguments forwarded to containers.run.
            service_name: The logical service identifier.
            network: Optional container network name to attach at creation time.
            network_aliases: Optional DNS aliases to register on ``network``.
            **kwargs: Keyword arguments forwarded to containers.run.

        Returns:
            The created container instance.
        """
        effective_network = network if network is not None else kwargs.get("network")
        normalized_network, cleaned_aliases = self._normalize_network_options(
            effective_network,
            network_aliases,
            network_mode=kwargs.get("network_mode"),
        )
        if normalized_network is not None:
            kwargs["network"] = normalized_network
            if cleaned_aliases:
                raw_version = getattr(getattr(self._client, "api", None), "_version", None)
                api_version = raw_version if isinstance(raw_version, str) and raw_version else "1.44"
                kwargs["networking_config"] = {
                    normalized_network: EndpointConfig(api_version, aliases=cleaned_aliases),
                }

        kwargs["labels"] = self.container_labels(service_name)
        if not kwargs.get("name"):
            kwargs["name"] = self.container_name(service_name)

        container_name = str(kwargs["name"])
        ports = kwargs.get("ports")
        all_dynamic_ports = isinstance(ports, dict) and bool(ports) and all(v is None for v in ports.values())
        max_port_attempts = 3 if all_dynamic_ports else 1
        orphan_recovered = False
        port_attempt = 0

        while True:
            try:
                return cast("Container", self._client.containers.run(image, *args, **kwargs))
            except APIError as exc:
                if exc.status_code == 409:
                    if not orphan_recovered and self._try_remove_orphan_container(container_name):
                        orphan_recovered = True
                        time.sleep(0.05)
                        continue
                    raise

                self._try_remove_orphan_container(container_name)
                err_msg = str(exc).lower()
                is_port_conflict = any(
                    marker in err_msg
                    for marker in ("address already in use", "portmanager.addport", "port is already allocated")
                )
                if not is_port_conflict or port_attempt >= max_port_attempts - 1:
                    raise
                port_attempt += 1
                time.sleep(0.05 * port_attempt)

    @contextmanager
    def run(
        self,
        image: str,
        container_port: int,
        name: str,
        container_host: str = "127.0.0.1",
        command: str | list[str] | None = None,
        env: dict[str, Any] | None = None,
        exec_after_start: str | list[str] | None = None,
        check: Callable[[ServiceContainer], bool] | None = None,
        wait_for_log: str | bytes | None = None,
        timeout: int = 10,
        pause: float = 0.1,
        transient: bool = False,
        ulimits: list[Ulimit] | None = None,
        shm_size: int | str | None = None,
        mem_limit: str | None = None,
        platform: str | None = None,
        protocol: str = "tcp",
        host_port: int | None = None,
        extra_ports: dict[int, int | None] | None = None,
        *,
        wait_for_health: bool = False,
        entrypoint: str | list[str] | None = None,
        privileged: bool = False,
        ipc_mode: str | None = None,
        cap_add: list[str] | None = None,
        devices: list[str] | None = None,
        hostname: str | None = None,
        volumes: dict[str, dict[str, str]] | list[str] | None = None,
        user: str | int | None = None,
        tmpfs: dict[str, str] | None = None,
        extra_hosts: dict[str, str] | None = None,
        network: str | None = None,
        network_aliases: Sequence[str] | None = None,
    ) -> Generator[ServiceContainer, None, None]:
        """Start and manage an ephemeral container service lifecycle.

        Args:
            image: The container image to run.
            container_port: The internal container port to expose.
            name: The service name identifier.
            container_host: The host address to expose.
            command: The command to run in the container.
            env: Environment variables to pass into the container.
            exec_after_start: Command executed once per container after readiness passes.
            check: Readiness check function receiving ServiceContainer.
            wait_for_log: Log substring to wait for during startup.
            timeout: Maximum wait time in seconds.
            pause: Sleep interval between polling attempts.
            transient: Whether to remove container on context exit.
            ulimits: Custom ulimits for the container.
            shm_size: Shared memory size in bytes or size string.
            mem_limit: Memory limit string.
            platform: Target container platform.
            protocol: Port protocol (tcp, udp, or both).
            host_port: Optional fixed host port binding.
            extra_ports: Additional internal-to-host port mappings to expose.
            wait_for_health: Whether to poll native container health status until healthy.
            entrypoint: Optional container entrypoint override.
            privileged: Whether to run the container in privileged mode.
            ipc_mode: Optional IPC namespace mode (for example ``"host"``).
            cap_add: Optional list of Linux capabilities to add (for example ``["SYS_ADMIN"]``).
            devices: Optional list of host device mappings (for example ``["/dev/fuse"]``).
            hostname: Optional container hostname override.
            volumes: Optional host-to-container volume mappings or volume binding specs.
            user: Optional container user or numeric ``uid[:gid]`` override.
            tmpfs: Optional container tmpfs mount mapping (for example ``{"/run": "size=64m"}``).
            extra_hosts: Optional extra ``/etc/hosts`` hostname-to-IP mappings.
            network: Optional container network name to join at creation time.
            network_aliases: Optional DNS aliases to attach on ``network``.

        Yields:
            A ServiceContainer handle with host and port bindings.
        """
        if wait_for_log is not None and not wait_for_log:
            msg = "wait_for_log must not be empty"
            raise ValueError(msg)
        if check is None and wait_for_log is None and not wait_for_health:
            msg = "Must set at least check, wait_for_log, or wait_for_health"
            raise ValueError(msg)
        normalized_network, cleaned_aliases = self._normalize_network_options(network, network_aliases)

        extra_run_kwargs = self._build_extra_run_kwargs(
            platform=platform,
            shm_size=shm_size,
            entrypoint=entrypoint,
            privileged=privileged,
            ipc_mode=ipc_mode,
            cap_add=cap_add,
            devices=devices,
            hostname=hostname,
            volumes=volumes,
            user=user,
            tmpfs=tmpfs,
            extra_hosts=extra_hosts,
        )

        service_name = f"pytest_databases_{name}"
        container, reused = self._start_or_reuse_container(
            image,
            command,
            service_name,
            container_port=container_port,
            host_port=host_port,
            extra_ports=extra_ports,
            env=env,
            ulimits=ulimits,
            mem_limit=mem_limit,
            platform=platform,
            extra_run_kwargs=extra_run_kwargs,
            network=normalized_network,
            network_aliases=cleaned_aliases or None,
        )
        try:
            host_port_val = _resolve_binding(container, container_port, protocol)
            service = ServiceContainer(
                container=container,
                host=self.resolve_service_host(container_host),
                port=host_port_val,
                container_port=container_port,
            )

            _wait_for_readiness(
                service,
                service_name,
                wait_for_log,
                check,
                timeout,
                pause,
                wait_for_health=wait_for_health,
                reused=reused,
            )

            if exec_after_start:
                self._run_exec_after_start(container, service_name, exec_after_start, transient=transient)
        except BaseException:
            if not reused:
                self._cleanup_failed_start(container)
            raise

        try:
            yield service
        finally:
            self._teardown_transient_container(container, transient=transient)

    def _should_keep_containers(self) -> bool:
        """Return whether containers managed by this service should be retained on exit."""
        if self._keep_containers:
            return True
        return should_keep_containers(self._session.config if self._session is not None else None)

    def _close_owned_resources(self) -> None:
        """Close any standalone client and temporary directory owned by this service."""
        if self._owns_client:
            self._client.close()
        if self._owned_temp_dir is not None:
            self._owned_temp_dir.cleanup()
            self._owned_temp_dir = None

    def _lock_dir(self) -> Path:
        """Return the directory for per-service lifecycle and post-start locks."""
        if self._session is not None:
            return _session_lock_dir(self._owner_id)
        return self._tmp_path

    def _start_or_reuse_container(
        self,
        image: str,
        command: str | list[str] | None,
        service_name: str,
        *,
        container_port: int,
        host_port: int | None,
        extra_ports: dict[int, int | None] | None,
        env: dict[str, Any] | None,
        ulimits: list[Ulimit] | None,
        mem_limit: str | None,
        platform: str | None,
        extra_run_kwargs: dict[str, object],
        network: str | None = None,
        network_aliases: Sequence[str] | None = None,
    ) -> tuple[Container, bool]:
        """Acquire the per-service lock, ensure the image is present, and start or reload the container.

        Returns:
            A ``(container, reused)`` tuple where ``reused`` is ``True`` when an existing managed container was
            found and reloaded.
        """
        safe_service = re.sub(r"[^a-zA-Z0-9_.-]+", "_", service_name)
        lock_dir = self._lock_dir()
        lock_dir.mkdir(parents=True, exist_ok=True)
        with filelock.FileLock(lock_dir / f"{safe_service}.lock"):
            container = self._get_container(service_name)
            _ensure_image(self._client, image, platform)
            reused = container is not None
            if container is None:
                ports_dict: dict[int | str, int | None] = {container_port: host_port}
                if extra_ports:
                    ports_dict.update(extra_ports.items())
                container = self.run_container(
                    image,
                    command,
                    service_name=service_name,
                    network=network,
                    network_aliases=network_aliases,
                    detach=True,
                    ports=ports_dict,
                    environment=env,
                    ulimits=ulimits,
                    mem_limit=mem_limit,
                    **extra_run_kwargs,
                )
                try:
                    self._wait_for_port_bindings(container, service_name)
                except BaseException:
                    self._cleanup_failed_start(container)
                    raise
            else:
                container.reload()
        return container, reused

    @staticmethod
    def _wait_for_port_bindings(container: Container, service_name: str) -> None:
        """Poll until the newly started container exposes at least one host port binding."""
        for i in range(10):
            _check_container_alive(container, service_name)
            if any(v for v in container.ports.values()):
                break
            time.sleep(0.1 + (i / 10))
        else:
            _check_container_alive(container, service_name)
            msg = f"Service {service_name!r} failed to create container"
            raise ValueError(msg)

    def _cleanup_failed_start(self, container: Container) -> None:
        """Discard a new container without masking the original startup failure."""
        with contextlib.suppress(DockerException, OSError):
            self._teardown_transient_container(container, transient=True)

    def _teardown_transient_container(self, container: Container | None, *, transient: bool) -> None:
        """Kill and remove a transient container immediately unless containers are kept."""
        if container is None or not transient or self._should_keep_containers():
            return
        if getattr(container, "status", None) not in _NON_RUNNING_ORPHAN_STATUSES:
            try:
                container.kill()
            except APIError as exc:
                if exc.status_code not in {404, 409}:
                    raise
        try:
            container.remove(force=True)
        except APIError as exc:
            if exc.status_code not in {404, 409}:
                raise

    def _run_exec_after_start(
        self,
        container: Container,
        service_name: str,
        command: str | list[str],
        *,
        transient: bool,
    ) -> None:
        """Execute ``exec_after_start`` at most once per shared container under lock."""
        raw_id = getattr(container, "id", None)
        raw_token = raw_id[:12] if isinstance(raw_id, str) and raw_id else f"obj{id(container):x}"
        container_token = re.sub(r"[^a-zA-Z0-9_.-]+", "_", raw_token)
        cmd_text = command if isinstance(command, str) else "\x00".join(command)
        cmd_digest = hashlib.sha256(cmd_text.encode("utf-8")).hexdigest()[:12]
        safe_service = re.sub(r"[^a-zA-Z0-9_.-]+", "_", service_name)
        marker_stem = f"{safe_service}_{container_token}_{cmd_digest}.after_start"
        lock_dir = self._lock_dir()
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / f"{marker_stem}.lock"
        done_path = lock_dir / f"{marker_stem}.done"
        with filelock.FileLock(lock_path):
            if not transient and done_path.exists():
                return
            self._invoke_exec_after_start(container, service_name, command)
            if not transient:
                done_path.write_text("1", encoding="utf-8")

    def _get_container(self, name: str) -> Container | None:
        logical_name = name.removeprefix("pytest_databases_")
        containers = self._client.containers.list(
            filters={
                "label": [
                    f"{MANAGED_LABEL}=true",
                    f"{OWNER_LABEL}={self._owner_id}",
                    f"{SERVICE_LABEL}={logical_name}",
                ]
            },
            ignore_removed=True,
        )
        if len(containers) > 1:
            msg = "More than one running container found"
            raise ValueError(msg)
        if containers:
            return containers[0]
        return None

    def _stop_owned_containers(self) -> None:
        stop_owned_containers(self._client, self._owner_id)

    @staticmethod
    def _build_extra_run_kwargs(
        *,
        platform: str | None = None,
        shm_size: int | str | None,
        entrypoint: str | list[str] | None,
        privileged: bool,
        ipc_mode: str | None,
        cap_add: list[str] | None,
        devices: list[str] | None,
        hostname: str | None,
        volumes: dict[str, dict[str, str]] | list[str] | None,
        user: str | int | None,
        tmpfs: dict[str, str] | None,
        extra_hosts: dict[str, str] | None,
    ) -> dict[str, object]:
        """Assemble optional container creation keyword arguments for ``containers.run``."""
        optional_values: tuple[tuple[str, object], ...] = (
            ("platform", platform),
            ("shm_size", shm_size),
            ("entrypoint", entrypoint),
            ("ipc_mode", ipc_mode),
            ("cap_add", cap_add),
            ("devices", devices),
            ("hostname", hostname),
            ("volumes", volumes),
            ("user", user),
            ("tmpfs", tmpfs),
            ("extra_hosts", extra_hosts),
        )
        extra_run_kwargs: dict[str, object] = {key: value for key, value in optional_values if value is not None}
        if privileged:
            extra_run_kwargs["privileged"] = True
        return extra_run_kwargs

    @staticmethod
    def _invoke_exec_after_start(container: Container, service_name: str, command: str | list[str]) -> None:
        """Execute ``exec_after_start`` and raise ``RuntimeError`` on integer non-zero exit status."""
        result = container.exec_run(command)
        exit_code: object = result[0] if isinstance(result, tuple) else getattr(result, "exit_code", 0)
        if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0:
            raw_output: Any = result[1] if isinstance(result, tuple) else getattr(result, "output", b"")
            detail = (
                exec_output_to_bytes(raw_output).decode("utf-8", errors="replace").strip()
                if raw_output is None or isinstance(raw_output, (bytes, str, Iterator))
                else ""
            )
            msg = f"Service {service_name!r} exec_after_start failed with exit code {exit_code}: {detail}"
            raise RuntimeError(msg)

    @staticmethod
    def _derive_run_id(base_tmp_path: Path) -> str:
        """Compute a deterministic identifier for a single pytest invocation's base temporary directory."""
        return hashlib.sha256(str(base_tmp_path.resolve()).encode("utf-8")).hexdigest()[:12]


DockerService = ContainerService


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register CLI options and ini parameters for pytest-databases.

    Args:
        parser: The pytest CLI and configuration parser.
    """
    parser.addoption(
        "--container-runtime",
        action="store",
        choices=("auto", "docker", "podman"),
        default=None,
        help="Container runtime to use for database containers (auto, docker, podman).",
    )
    parser.addoption(
        "--keep-containers",
        action="store_true",
        default=False,
        help="Keep database containers running after the pytest session finishes.",
    )
    parser.addoption(
        "--skip-unavailable-runtime",
        action="store_true",
        default=False,
        help="Skip tests requiring a container runtime when no Docker or Podman endpoint is reachable.",
    )
    parser.addoption(
        "--postgres-backend",
        action="store",
        dest="postgres_backend",
        choices=("docker", "embedded"),
        default=None,
        help="Backend selected by postgres_any_service ('docker' or 'embedded').",
    )
    parser.addoption(
        "--session-id",
        action="store",
        dest="session_id",
        default=None,
        help="Session namespace identifier for isolating concurrent pytest runs.",
    )
    parser.addini(
        "container_runtime",
        help="Default container runtime (auto, docker, podman).",
        default=None,
    )
    parser.addini(
        "skip_unavailable_runtime",
        type="bool",
        help="Skip tests requiring a container runtime when no Docker or Podman endpoint is reachable.",
        default=False,
    )
    parser.addini(
        "postgres_backend",
        help="Default backend for postgres_any_service ('docker' or 'embedded').",
        default="",
    )
    parser.addini(
        "session_id",
        help="Default session namespace identifier for isolating concurrent pytest runs.",
        default="",
    )


def register_plugins(
    config: pytest.Config,
    *plugins: str,
    ignore_missing: bool = False,
) -> tuple[str, ...]:
    """Register one or more ``pytest_databases`` fixture plugins with ``config``.

    Short names such as ``"postgres"`` resolve to ``"pytest_databases.docker.postgres"``, ``"docker"`` and
    ``"embedded"`` resolve to ``"pytest_databases.docker"`` / ``"pytest_databases.embedded"``, names prefixed with
    ``"docker."`` or ``"embedded."`` gain the ``"pytest_databases."`` prefix, and fully qualified
    ``"pytest_databases.*"`` names are kept verbatim. Already-registered plugins are skipped.

    Args:
        config: Active pytest configuration whose plugin manager loads the plugins.
        *plugins: Plugin shorthands or dotted module names to register.
        ignore_missing: Suppress ``ImportError`` and ``pytest.UsageError`` when a plugin cannot be loaded.

    Returns:
        Tuple of normalized plugin module names newly registered during this call.
    """
    registered: list[str] = []
    seen: set[str] = set()
    for raw_name in plugins:
        plugin = _normalize_plugin_name(raw_name)
        if plugin in seen or config.pluginmanager.has_plugin(plugin):
            continue
        seen.add(plugin)
        try:
            config.pluginmanager.import_plugin(plugin)
        except (ImportError, pytest.UsageError):
            if not ignore_missing:
                raise
            continue
        registered.append(plugin)
    return tuple(registered)


def resolve_postgres_backend(config: pytest.Config) -> PostgresBackend:
    """Resolve active PostgreSQL backend (``'docker'`` or ``'embedded'``) from CLI, ini, env, or default.

    Returns:
        Active PostgreSQL backend literal.

    Raises:
        pytest.UsageError: If ini ``postgres_backend`` or ``PYTEST_DATABASES_POSTGRES_BACKEND`` is non-empty
            and outside ``('docker', 'embedded')``.
    """
    cli_value = config.getoption("postgres_backend", default=None)
    if isinstance(cli_value, str) and cli_value.strip():
        return _normalize_postgres_backend(cli_value)
    ini_value = config.getini("postgres_backend")
    if isinstance(ini_value, str) and ini_value.strip():
        return _normalize_postgres_backend(ini_value)
    env_value = os.getenv(POSTGRES_BACKEND_ENV, "")
    if env_value.strip():
        return _normalize_postgres_backend(env_value)
    return "docker"


def should_keep_containers(config: pytest.Config | None = None) -> bool:
    """Determine whether session-managed containers should be retained on exit.

    Args:
        config: Optional pytest configuration to inspect for ``--keep-containers``.

    Returns:
        ``True`` if ``PYTEST_DATABASES_KEEP_CONTAINERS`` is set to a truthy value or ``--keep-containers`` is active.
    """
    if os.getenv("PYTEST_DATABASES_KEEP_CONTAINERS", "").strip() in TRUE_VALUES:
        return True
    return config is not None and config.getoption("--keep-containers", default=False) is True


def should_skip_unavailable_runtime(config: pytest.Config | None = None) -> bool:
    """Determine whether unavailable container runtimes should skip tests instead of failing.

    Checks ``PYTEST_DATABASES_SKIP_UNAVAILABLE``, the ``--skip-unavailable-runtime`` CLI flag, and the
    ``skip_unavailable_runtime`` ini option (defaults to ``False``).

    Args:
        config: Optional pytest configuration to inspect.

    Returns:
        ``True`` if unavailable container runtimes should trigger ``pytest.skip``.
    """
    if os.getenv(SKIP_UNAVAILABLE_RUNTIME_ENV, "").strip() in TRUE_VALUES:
        return True
    if config is None:
        return False
    if config.getoption("--skip-unavailable-runtime", default=False) is True:
        return True
    ini_value = config.getini("skip_unavailable_runtime")
    if isinstance(ini_value, bool):
        return ini_value
    if isinstance(ini_value, str):
        return ini_value.strip() in TRUE_VALUES
    return False


def derive_session_owner_id(rootpath: Path, namespace: str | None = None) -> str:
    """Derive a deterministic container owner ID for a pytest rootpath and optional namespace.

    Args:
        rootpath: Root path of the pytest project session.
        namespace: Optional namespace override or suffix.

    Returns:
        A deterministic session identifier.
    """
    resolved = str(rootpath.resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:12]
    raw_namespace = namespace if namespace is not None else os.getenv("PYTEST_DATABASES_NAMESPACE")
    if raw_namespace:
        clean_ns = re.sub(r"[^a-z0-9_]+", "_", raw_namespace.lower()).strip("_")[:16]
        if clean_ns:
            return f"{digest}_{clean_ns}"
    return digest


def has_active_owner_sessions(owner_id: str, *, exclude_run_id: str | None = None) -> bool:
    """Return whether any live pytest session currently holds an active lease for ``owner_id``.

    Stale lease files left behind by crashed processes or processes terminated with ``SIGKILL`` are unlocked
    automatically by the operating system kernel and swept during the probe.

    Args:
        owner_id: Deterministic session owner identifier.
        exclude_run_id: Optional session run identifier to exclude (for example the caller's own session).

    Returns:
        ``True`` if at least one live external session holds an active lease for ``owner_id``.
    """
    session_dir = _session_lock_dir(owner_id)
    if not session_dir.exists():
        return False
    with filelock.FileLock(session_dir / ".coord.lock"):
        return _sweep_and_detect_active_leases(session_dir, exclude_run_id=exclude_run_id)


def get_docker_host() -> str:
    """Return the resolved container runtime host endpoint.

    Returns:
        The host endpoint string for the resolved container runtime.
    """
    return resolve_container_runtime().endpoint


def get_docker_client() -> DockerClient:
    """Return a DockerClient connected to the resolved container runtime.

    Returns:
        A DockerClient instance connected to the resolved runtime.
    """
    return resolve_container_runtime().create_client()


def remove_owned_networks(client: DockerClient, owner_id: str) -> None:
    """Remove all networks owned by a specific session owner ID.

    Args:
        client: The Docker client to issue network removal calls against.
        owner_id: The session owner identifier.
    """
    _remove_networks_by_filter(client, {"label": f"{OWNER_LABEL}={owner_id}"})


def stop_owned_containers(client: DockerClient, owner_id: str) -> None:
    """Stop all containers and remove all networks owned by a specific session owner ID.

    Args:
        client: The Docker client to issue stop and remove calls against.
        owner_id: The session owner identifier.
    """
    _stop_containers_by_filter(client, {"label": f"{OWNER_LABEL}={owner_id}"})
    remove_owned_networks(client, owner_id)


def stop_all_containers(client: DockerClient) -> None:
    """Stop all containers and remove all networks managed by pytest_databases.

    Args:
        client: The Docker client to issue stop and remove calls against.
    """
    _stop_containers_by_filter(client, {"label": MANAGED_LABEL})
    _remove_networks_by_filter(client, {"label": MANAGED_LABEL})


def wait_for_container_health(
    container: Container,
    service_name: str,
    timeout: int,
    pause: float,
) -> None:
    """Poll native Docker or Podman ``State.Health.Status`` until ``healthy``.

    Args:
        container: The container instance to inspect.
        service_name: Service identifier for error messages.
        timeout: Maximum wait time in seconds.
        pause: Sleep interval between polling attempts.

    Raises:
        RuntimeError: If the image has no ``HEALTHCHECK``, or the container reports ``unhealthy``, exits, or
            times out.
    """
    started = time.time()
    last_status = "unknown"
    last_health: Mapping[str, object] = {}
    while time.time() - started < timeout:
        _check_container_alive(container, service_name)
        attrs = container.attrs or {}
        health = (attrs.get("State") or {}).get("Health")
        if not health:
            image_name = (attrs.get("Config") or {}).get("Image") or "<unknown>"
            msg = (
                f"Service {service_name!r} was started with wait_for_health=True, but image "
                f"{image_name!r} defines no HEALTHCHECK."
            )
            raise RuntimeError(msg)
        last_health = health
        last_status = str(health.get("Status", "unknown"))
        if last_status == "healthy":
            return
        if last_status == "unhealthy":
            msg = (
                f"Service {service_name!r} container became unhealthy.\nHealthcheck logs:\n{_format_health_log(health)}"
            )
            raise RuntimeError(msg)
        time.sleep(pause)

    msg = (
        f"Service {service_name!r} container healthcheck did not become healthy within {timeout}s "
        f"(last status: {last_status!r}).\n"
        f"Healthcheck logs:\n{_format_health_log(last_health)}"
    )
    raise RuntimeError(msg)


@pytest.fixture(scope="session")
def container_runtime(request: pytest.FixtureRequest) -> ContainerRuntimeConfig:
    """Session-scoped container runtime configuration.

    Args:
        request: The pytest fixture request.

    Returns:
        The resolved container runtime configuration.
    """
    try:
        runtime = resolve_container_runtime(_requested_runtime(request.config))
    except RuntimeResolutionError as exc:
        if should_skip_unavailable_runtime(request.config):
            pytest.skip(str(exc))
        raise
    request.config.stash[_RUNTIME_STASH_KEY] = runtime
    return runtime


@pytest.fixture(scope="session")
def container_client(container_runtime: ContainerRuntimeConfig) -> Generator[DockerClient, None, None]:
    """Session-scoped DockerClient connected to the resolved container runtime.

    Args:
        container_runtime: The resolved runtime configuration.

    Yields:
        A connected DockerClient instance.
    """
    client = container_runtime.create_client()
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(scope="session")
def docker_client(container_client: DockerClient) -> Generator[DockerClient, None, None]:
    """Backward-compatible alias for container_client.

    Args:
        container_client: The active container client.

    Yields:
        The active DockerClient instance.
    """
    yield container_client


@pytest.fixture(scope="session")
def container_service(
    container_client: DockerClient,
    container_runtime: ContainerRuntimeConfig,
    tmp_path_factory: pytest.TempPathFactory,
    request: pytest.FixtureRequest,
) -> Generator[ContainerService, None, None]:
    """Session-scoped container lifecycle and execution manager.

    Args:
        container_client: The active container client.
        container_runtime: The resolved runtime configuration.
        tmp_path_factory: The pytest temporary directory factory.
        request: The pytest fixture request.

    Yields:
        A ContainerService manager instance.
    """
    tmp_path = _get_base_tmp_path(tmp_path_factory, is_worker=hasattr(request.config, "workerinput"))
    with ContainerService(
        client=container_client,
        tmp_path=tmp_path,
        session=request.session,
        runtime_config=container_runtime,
    ) as service:
        yield service


@pytest.fixture(scope="session")
def docker_service(container_service: ContainerService) -> Generator[ContainerService, None, None]:
    """Backward-compatible alias for container_service.

    Args:
        container_service: The active container service.

    Yields:
        The active ContainerService manager instance.
    """
    yield container_service


@pytest.fixture(autouse=False, scope="session")
def postgres_any_service(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[PostgresServiceProtocol, None, None]:
    """Provide a session-scoped Docker or embedded PostgreSQL service selected via ``--postgres-backend``.

    Yields:
        Active PostgreSQL service conforming to :class:`~pytest_databases.types.PostgresServiceProtocol`.
    """
    embedded_pg_module = importlib.import_module("pytest_databases.embedded.postgres")
    with embedded_pg_module.provide_postgres_any_service(request, tmp_path_factory) as service:
        yield service


@pytest.hookimpl(wrapper=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> Generator[Any, Any, Any]:
    """Tear down all managed containers on root process completion.

    Args:
        session: The completing pytest session.
        exitstatus: The process exit status code.

    Yields:
        Control to the wrapped hook implementations.
    """
    try:
        return (yield)
    finally:
        ctrl_file = _get_ctrl_file(session)
        if (
            not hasattr(session.config, "workerinput")
            and ctrl_file.exists()
            and not should_keep_containers(session.config)
        ):
            _cleanup_session_containers(session, ctrl_file)


def _normalize_plugin_name(name: str) -> str:
    """Expand a shorthand pytest-databases plugin name to its dotted module path."""
    cleaned = name.strip()
    if not cleaned:
        msg = "Plugin name must not be empty"
        raise ValueError(msg)
    if cleaned.startswith("pytest_databases."):
        return cleaned
    if cleaned in {"docker", "embedded"} or cleaned.startswith(("docker.", "embedded.")):
        return f"pytest_databases.{cleaned}"
    return f"pytest_databases.docker.{cleaned}"


def _normalize_postgres_backend(raw: str) -> PostgresBackend:
    """Validate and normalize a PostgreSQL backend selector string.

    Returns:
        Validated backend literal (``'docker'`` or ``'embedded'``).

    Raises:
        pytest.UsageError: If ``raw`` does not normalize to ``'docker'`` or ``'embedded'``.
    """
    normalized = raw.strip().lower()
    if normalized not in _VALID_POSTGRES_BACKENDS:
        msg = f"Invalid postgres backend {raw!r}; expected 'docker' or 'embedded'."
        raise pytest.UsageError(msg)
    return "embedded" if normalized == "embedded" else "docker"


def _stop_containers_by_filter(client: DockerClient, filters: dict[str, str | list[str] | bool]) -> None:
    """Stop and remove all containers matching ``filters``."""
    containers: list[Container] = client.containers.list(
        all=True,
        filters=filters,
        ignore_removed=True,
    )
    for container in containers:
        try:
            _stop_single_container(container)
        except APIError as exc:
            if exc.status_code not in {404, 409}:
                raise


def _remove_networks_by_filter(client: DockerClient, filters: dict[str, str | list[str] | bool]) -> None:
    """Remove all container networks matching ``filters``."""
    networks_api = getattr(client, "networks", None)
    if networks_api is None:
        return
    for network in networks_api.list(filters=filters):
        for attempt in range(3):
            try:
                network.remove()
                break
            except APIError as exc:
                if exc.status_code == 404:
                    break
                if exc.status_code in {403, 409}:
                    if attempt < 2:
                        time.sleep(0.05 * (attempt + 1))
                    continue
                raise


def _resolve_session_namespace(config: pytest.Config | None) -> str | None:
    """Resolve optional session namespace override from ``--session-id`` CLI or ``session_id`` ini option."""
    if config is None:
        return None
    cli_value = config.getoption("session_id", default=None)
    if isinstance(cli_value, str) and cli_value.strip():
        return cli_value.strip()
    ini_value = config.getini("session_id")
    if isinstance(ini_value, str) and ini_value.strip():
        return ini_value.strip()
    return None


def _requested_runtime(config: pytest.Config) -> str | None:
    """Return the runtime requested through ``--container-runtime`` or the ``container_runtime`` ini option.

    Args:
        config: The pytest configuration.

    Returns:
        The requested runtime name, or ``None`` for automatic selection.
    """
    return config.getoption("--container-runtime", default=None) or config.getini("container_runtime") or None


def _cleanup_session_containers(session: pytest.Session, ctrl_file: Path) -> None:
    """Stop the containers owned by this session from the controller process.

    The owner recorded in the control file and the runtime already resolved in this process are reused. Under
    ``pytest-xdist`` the controller resolves the runtime itself. When another concurrent pytest session actively holds
    a lease on the same ``owner_id``, container teardown is deferred to the final exiting session. Cleanup failures are
    reported as warnings so they never replace the test session result.

    Args:
        session: The completing pytest session.
        ctrl_file: The session control file written by the first container service.
    """
    owner_id = ctrl_file.read_text(encoding="utf-8").strip() or derive_session_owner_id(
        session.config.rootpath,
        namespace=_resolve_session_namespace(session.config),
    )
    run_id = ContainerService._derive_run_id(ctrl_file.parent)
    run_key = (owner_id, run_id)
    if run_key in _COMPLETED_SESSION_RUNS:
        return

    def _stop_under_lock() -> None:
        try:
            runtime = session.config.stash.get(_RUNTIME_STASH_KEY, None) or resolve_container_runtime(
                _requested_runtime(session.config)
            )
            client = runtime.create_client()
        except (DockerException, RuntimeResolutionError) as exc:
            warnings.warn(
                f"pytest-databases could not clean up session containers: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )
            return
        try:
            stop_owned_containers(client, owner_id)
            _COMPLETED_SESSION_RUNS.add(run_key)
        except DockerException as exc:
            warnings.warn(
                f"pytest-databases could not clean up session containers: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )
        finally:
            client.close()

    _coordinate_owner_cleanup(owner_id, run_id, _stop_under_lock)


def _stop_single_container(container: Container) -> None:
    """Stop or remove a single container based on its state.

    Args:
        container: The container to terminate.
    """
    status = container.status
    if status == "running":
        container.kill()
        with contextlib.suppress(NotFound, APIError):
            container.remove(force=True)
    elif status in {"created", "exited", "stopped", "dead"}:
        container.remove(force=True)
    elif status != "removing":
        msg = f"Cannot handle container in state {status}"
        raise RuntimeError(msg)


def _parse_image_reference(image: str) -> tuple[str, str | None]:
    """Split a Docker image reference into ``(repository, tag)`` preserving digests and registry ports."""
    if "@" in image:
        return image, None
    colon_idx = image.rfind(":")
    if colon_idx > image.rfind("/"):
        return image[:colon_idx], image[colon_idx + 1 :]
    return image, None


def _ensure_image(client: DockerClient, image: str, platform: str | None = None) -> None:
    """Ensure image is present locally, pulling if missing with retry.

    Args:
        client: DockerClient to use for querying and pulling.
        image: Image reference string (with optional registry port, tag, or digest).
        platform: Optional target container platform.
    """
    try:
        client.images.get(image)
    except ImageNotFound:
        image_name, image_tag = _parse_image_reference(image)
        for attempt in range(3):
            try:
                if platform is not None:
                    client.images.pull(image_name, tag=image_tag, platform=platform)
                else:
                    client.images.pull(image_name, tag=image_tag)
                break
            except APIError:
                if attempt == 2:
                    raise
                time.sleep(2**attempt)


def _resolve_binding(container: Container, container_port: int, protocol: str) -> int:
    """Extract the bound host port for a given container port and protocol.

    Args:
        container: The container instance.
        container_port: Internal port number.
        protocol: Communication protocol.

    Returns:
        The host port integer.
    """
    if protocol == "both":
        binding = container.ports.get(f"{container_port}/tcp") or container.ports.get(f"{container_port}/udp")
    elif protocol in {"tcp", "udp"}:
        binding = container.ports.get(f"{container_port}/{protocol}")
    else:
        msg = f"Invalid protocol '{protocol}'. Must be 'tcp', 'udp', or 'both'."
        raise ValueError(msg)

    if not binding:
        msg = (
            f"Container port {container_port}/{protocol} not found in exposed ports. "
            f"Available ports: {list(container.ports.keys())}"
        )
        raise RuntimeError(msg)
    return int(binding[0]["HostPort"])


def _read_container_log_tail(container: Container, *, tail: int = _TIMEOUT_LOG_TAIL) -> str:
    """Read and decode the trailing log lines from ``container``."""
    try:
        text = container.logs(tail=tail).decode("utf-8", errors="replace").strip()
    except NotFound:
        return "<container removed>"
    except (DockerException, OSError) as exc:
        return f"<failed to read container logs: {exc}>"
    return text or "<no logs available>"


def _check_container_alive(container: Container, service_name: str) -> None:
    """Verify that the container has not exited prematurely during startup.

    Args:
        container: The container instance being polled.
        service_name: Name of the service for diagnostic error reporting.

    Raises:
        RuntimeError: If the container disappeared, exited, or is dead.
    """
    try:
        container.reload()
    except NotFound as exc:
        msg = f"Service {service_name!r} container disappeared during startup."
        raise RuntimeError(msg) from exc
    except (DockerException, OSError):
        return
    status = container.status
    if status in {"exited", "dead"}:
        state = (container.attrs or {}).get("State") or {}
        details = ", ".join(f"{key}={state[key]}" for key in ("ExitCode", "OOMKilled") if key in state)
        suffix = f" ({details})" if details else ""
        log_preview = _read_container_log_tail(container, tail=_TIMEOUT_LOG_TAIL)
        msg = (
            f"Service {service_name!r} container exited prematurely with status {status!r}{suffix}.\n"
            f"Container logs (tail {_TIMEOUT_LOG_TAIL} lines):\n{log_preview}"
        )
        raise RuntimeError(msg)


def _format_health_log(health: Mapping[str, object]) -> str:
    """Format the most recent container healthcheck log entries for diagnostics."""
    log_entries = health.get("Log")
    if not isinstance(log_entries, list) or not log_entries:
        return "<no healthcheck logs available>"
    formatted: list[str] = []
    for entry in log_entries[-5:]:
        if isinstance(entry, dict):
            code = entry.get("ExitCode", "?")
            output = str(entry.get("Output", "")).strip()
            formatted.append(f"[exit={code}] {output}")
    return "\n".join(formatted) if formatted else "<no healthcheck logs available>"


def _wait_for_readiness(
    service: ServiceContainer,
    service_name: str,
    wait_for_log: str | bytes | None,
    check: Callable[[ServiceContainer], bool] | None,
    timeout: int,
    pause: float,
    *,
    wait_for_health: bool = False,
    reused: bool = False,
) -> None:
    """Wait until a service passes its native healthcheck, log check, and check callable.

    Args:
        service: The service container instance.
        service_name: Name of the service.
        wait_for_log: Log message to await.
        check: Callable readiness check.
        timeout: Maximum seconds to wait.
        pause: Seconds between polling attempts.
        wait_for_health: Whether to poll native container health status first.
        reused: Whether ``service.container`` was reused from an earlier start in this session.
    """
    if wait_for_log is not None and not wait_for_log:
        msg = "wait_for_log must not be empty"
        raise ValueError(msg)

    started = time.time()
    if wait_for_health:
        wait_for_container_health(
            service.container,
            service_name,
            timeout=timeout,
            pause=pause,
        )

    if wait_for_log is not None:
        log_bytes = wait_for_log.encode() if isinstance(wait_for_log, str) else wait_for_log
        checked_full_logs_on_reuse = False
        while True:
            _check_container_alive(service.container, service_name)
            if log_bytes in service.container.logs(tail=_WAIT_FOR_LOG_TAIL):
                break
            if reused and not checked_full_logs_on_reuse:
                checked_full_logs_on_reuse = True
                if log_bytes in service.container.logs():
                    break
            if time.time() - started >= timeout:
                if log_bytes in service.container.logs():
                    break
                log_preview = _read_container_log_tail(service.container, tail=_TIMEOUT_LOG_TAIL)
                msg = (
                    f"Service {service_name!r} failed to come online within {timeout}s.\n"
                    f"Container logs (tail {_TIMEOUT_LOG_TAIL} lines):\n{log_preview}"
                )
                raise ServiceReadinessTimeoutError(msg)
            time.sleep(pause)

    if check is not None:
        while True:
            _check_container_alive(service.container, service_name)
            if check(service) is True:
                break
            if time.time() - started >= timeout:
                log_preview = _read_container_log_tail(service.container, tail=_TIMEOUT_LOG_TAIL)
                msg = (
                    f"Service {service_name!r} failed to come online within {timeout}s.\n"
                    f"Container logs (tail {_TIMEOUT_LOG_TAIL} lines):\n{log_preview}"
                )
                raise ServiceReadinessTimeoutError(msg)
            time.sleep(pause)


def _register_atexit_cleanup(
    owner_id: str,
    run_id: str,
    runtime_config: ContainerRuntimeConfig | None,
    session_config: pytest.Config | None,
    *,
    keep_containers: bool = False,
) -> None:
    """Register an interpreter-exit fallback that stops this session's containers.

    Registered only when not running under ``pytest-xdist``, where the session's own container service runs in this
    process. It releases any remaining leases held by this run and skips stopping containers when another concurrent
    local session still holds a lease on ``owner_id`` or ``--keep-containers`` is active.

    Args:
        owner_id: Session owner identifier.
        run_id: Session run identifier derived from the session temporary directory.
        runtime_config: Runtime resolved for the session, if any.
        session_config: Optional pytest configuration.
        keep_containers: Whether the owning service explicitly requested retaining containers.
    """
    run_key = (owner_id, run_id)
    if run_key in _REGISTERED_ATEXIT_RUNS:
        return
    _REGISTERED_ATEXIT_RUNS.add(run_key)

    def _cleanup() -> None:
        _release_all_run_leases(owner_id, run_id)
        if run_key in _COMPLETED_SESSION_RUNS or keep_containers or should_keep_containers(session_config):
            return

        def _stop_under_lock() -> None:
            client = runtime_config.create_client() if runtime_config is not None else get_docker_client()
            try:
                stop_owned_containers(client, owner_id)
                _COMPLETED_SESSION_RUNS.add(run_key)
            finally:
                client.close()

        with contextlib.suppress(DockerException, RuntimeResolutionError, OSError):
            _coordinate_owner_cleanup(owner_id, run_id, _stop_under_lock)

    atexit.register(_cleanup)


def _session_lock_dir(owner_id: str) -> Path:
    """Return the host lock directory tracking concurrent local sessions for ``owner_id``."""
    configured_root = os.getenv(SESSION_LOCK_DIR_ENV)
    root = Path(configured_root) if configured_root else Path(tempfile.gettempdir()) / "pytest_databases_sessions"
    safe_owner = re.sub(r"[^a-zA-Z0-9_.-]+", "_", owner_id)
    return root / safe_owner


def _release_lease_unlocked(
    owner_id: str,
    run_id: str,
    lease_lock: filelock.BaseFileLock | None,
    lease_path: Path | None,
) -> None:
    """Release and unlink a single lease file while ``.coord.lock`` is already held."""
    if lease_lock is not None and lease_lock.is_locked:
        lease_lock.release()
    if lease_path is not None:
        with contextlib.suppress(OSError):
            lease_path.unlink()
    tracked = _ACTIVE_PROCESS_LEASES.get((owner_id, run_id))
    if tracked is not None:
        _ACTIVE_PROCESS_LEASES[owner_id, run_id] = [
            entry for entry in tracked if entry[1] != lease_path and entry[0].is_locked
        ]
        if not _ACTIVE_PROCESS_LEASES[owner_id, run_id]:
            _ACTIVE_PROCESS_LEASES.pop((owner_id, run_id), None)


def _coordinate_owner_cleanup(
    owner_id: str,
    run_id: str,
    action: Callable[[], None],
) -> bool:
    """Execute ``action`` under ``.coord.lock`` only when no peer session holds an active lease."""
    session_dir = _session_lock_dir(owner_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(session_dir / ".coord.lock"):
        if _sweep_and_detect_active_leases(session_dir, exclude_run_id=run_id):
            return False
        action()
        return True


def _acquire_session_lease(
    owner_id: str,
    run_id: str,
    *,
    on_acquired: Callable[[bool], None] | None = None,
) -> tuple[filelock.BaseFileLock, Path, bool]:
    """Acquire an OS file-descriptor flock lease for ``(owner_id, run_id)`` under ``.coord.lock``.

    When ``on_acquired`` is provided, it executes with ``other_active`` while ``.coord.lock`` is still held so startup
    cleanup cannot race against concurrent sessions. Any exception from ``on_acquired`` releases the newly created
    lease before propagating.
    """
    session_dir = _session_lock_dir(owner_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(session_dir / ".coord.lock"):
        other_active = _sweep_and_detect_active_leases(session_dir, exclude_run_id=run_id)
        lease_path = session_dir / f"{run_id}__{os.getpid()}_{uuid.uuid4().hex[:8]}.lease"
        lease_lock: filelock.BaseFileLock = filelock.FileLock(lease_path)
        lease_lock.acquire(timeout=0)
        _ACTIVE_PROCESS_LEASES.setdefault((owner_id, run_id), []).append((lease_lock, lease_path))
        if on_acquired is not None:
            try:
                on_acquired(other_active)
            except BaseException:
                _release_lease_unlocked(owner_id, run_id, lease_lock, lease_path)
                raise
        return lease_lock, lease_path, other_active


def _release_session_lease(
    owner_id: str,
    run_id: str,
    lease_lock: filelock.BaseFileLock | None,
    lease_path: Path | None,
    *,
    on_last_session: Callable[[], None] | None = None,
) -> bool:
    """Release a session lease under ``.coord.lock`` and optionally run ``on_last_session`` atomically."""
    session_dir = _session_lock_dir(owner_id)
    session_dir.mkdir(parents=True, exist_ok=True)
    with filelock.FileLock(session_dir / ".coord.lock"):
        _release_lease_unlocked(owner_id, run_id, lease_lock, lease_path)
        other_active = _sweep_and_detect_active_leases(session_dir, exclude_run_id=run_id)
        if not other_active and on_last_session is not None:
            on_last_session()
        return other_active


def _release_all_run_leases(owner_id: str, run_id: str) -> None:
    """Release any unclosed process-local leases recorded for ``(owner_id, run_id)``."""
    tracked = _ACTIVE_PROCESS_LEASES.pop((owner_id, run_id), [])
    if not tracked:
        return
    session_dir = _session_lock_dir(owner_id)
    with contextlib.suppress(OSError), filelock.FileLock(session_dir / ".coord.lock"):
        for lease_lock, lease_path in tracked:
            if lease_lock.is_locked:
                lease_lock.release()
            with contextlib.suppress(OSError):
                lease_path.unlink()


def _sweep_and_detect_active_leases(session_dir: Path, *, exclude_run_id: str | None) -> bool:
    """Sweep stale lease files inside ``session_dir`` and detect active peer session leases.

    Must be called while holding ``session_dir / '.coord.lock'``.
    """
    other_active = False
    excluded_prefix = f"{exclude_run_id}__" if exclude_run_id else None
    for candidate in sorted(session_dir.glob("*.lease")):
        if excluded_prefix is not None and candidate.name.startswith(excluded_prefix):
            continue
        probe = filelock.FileLock(candidate)
        try:
            probe.acquire(timeout=0)
        except filelock.Timeout:
            other_active = True
            continue
        probe.release()
        with contextlib.suppress(OSError):
            candidate.unlink()
    return other_active


def _get_base_tmp_path(tmp_path_factory: pytest.TempPathFactory, *, is_worker: bool | None = None) -> Path:
    tmp_path: Path = tmp_path_factory.getbasetemp()
    worker_active = get_xdist_worker_id() is not None if is_worker is None else is_worker
    if worker_active:
        tmp_path = tmp_path.parent
    return tmp_path


def _get_ctrl_file(session: pytest.Session) -> Path:
    config: Any = session.config
    tmp_path_factory: pytest.TempPathFactory = config._tmp_path_factory
    tmp_path = _get_base_tmp_path(tmp_path_factory, is_worker=hasattr(config, "workerinput"))
    return tmp_path / "ctrl"
