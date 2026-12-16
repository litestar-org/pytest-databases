"""pytest-databases: Ephemeral database fixtures for pytest."""

from __future__ import annotations

from pytest_databases._service import (
    CONTAINER_HOST_OVERRIDE_ENV,
    MANAGED_LABEL,
    NETWORK_LABEL,
    OWNER_LABEL,
    SERVICE_LABEL,
    ContainerService,
    DockerService,
    ServiceReadinessTimeoutError,
    derive_session_owner_id,
    has_active_owner_sessions,
    postgres_any_service,
    register_plugins,
    remove_owned_networks,
    resolve_postgres_backend,
    should_keep_containers,
    should_skip_unavailable_runtime,
    stop_all_containers,
    stop_owned_containers,
    wait_for_container_health,
)
from pytest_databases.helpers import create_s3_bucket, send_http_request
from pytest_databases.runtime import (
    ContainerRuntimeConfig,
    RuntimeCandidate,
    RuntimeResolutionError,
    RuntimeType,
)
from pytest_databases.types import (
    PostgresBackend,
    PostgresServiceProtocol,
    ServiceContainer,
    copy_from_container,
    copy_to_container,
    exec_container_command,
)

__all__ = (
    "CONTAINER_HOST_OVERRIDE_ENV",
    "MANAGED_LABEL",
    "NETWORK_LABEL",
    "OWNER_LABEL",
    "SERVICE_LABEL",
    "ContainerRuntimeConfig",
    "ContainerService",
    "DockerService",
    "PostgresBackend",
    "PostgresServiceProtocol",
    "RuntimeCandidate",
    "RuntimeResolutionError",
    "RuntimeType",
    "ServiceContainer",
    "ServiceReadinessTimeoutError",
    "copy_from_container",
    "copy_to_container",
    "create_s3_bucket",
    "derive_session_owner_id",
    "exec_container_command",
    "has_active_owner_sessions",
    "postgres_any_service",
    "register_plugins",
    "remove_owned_networks",
    "resolve_postgres_backend",
    "send_http_request",
    "should_keep_containers",
    "should_skip_unavailable_runtime",
    "stop_all_containers",
    "stop_owned_containers",
    "wait_for_container_health",
)
