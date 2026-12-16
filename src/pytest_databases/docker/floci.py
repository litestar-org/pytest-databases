"""Floci multi-cloud (GCP, OCI, AWS, Azure) emulator container fixtures and stdlib HTTP helpers.

Each Floci image serves one cloud on its own gateway port and health path, listed in ``FLOCI_CONTAINER_PORTS`` and
``FLOCI_HEALTH_PATHS``.
"""

from __future__ import annotations

import email.utils
import hashlib
import html
import http.client
import http.server
import json
import os
import urllib.parse
import urllib.request
import xml.parsers.expat
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Final, Literal

import pytest

from pytest_databases.docker.azure_blob import AZURE_API_VERSION, build_shared_key_authorization
from pytest_databases.helpers import (
    TRUE_VALUES,
    build_service_url,
    create_s3_bucket,
    env_port,
    env_positive_int,
    env_str,
    get_xdist_worker_num,
    http_get_json,
    http_request,
    raise_for_http_status,
    read_http_handler_body,
    send_http_request,
    start_loopback_http_proxy,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

    from pytest_databases._service import ContainerService

__all__ = (
    "DEFAULT_FLOCI_AWS_IMAGE",
    "DEFAULT_FLOCI_AZ_IMAGE",
    "DEFAULT_FLOCI_GCP_IMAGE",
    "DEFAULT_FLOCI_OCI_COMPARTMENT_ID",
    "DEFAULT_FLOCI_OCI_IMAGE",
    "DEFAULT_FLOCI_OCI_NAMESPACE",
    "DEFAULT_FLOCI_STARTUP_TIMEOUT",
    "FLOCI_CONTAINER_PORTS",
    "FLOCI_HEALTH_PATHS",
    "FlociAWSService",
    "FlociAzureService",
    "FlociCloud",
    "FlociGCPService",
    "FlociOCIService",
    "FlociService",
    "check_floci_health",
    "ensure_az_container",
    "ensure_gcs_bucket",
    "ensure_oci_bucket",
    "floci_aws_access_key",
    "floci_aws_default_bucket_name",
    "floci_aws_image",
    "floci_aws_port",
    "floci_aws_region",
    "floci_aws_secret_key",
    "floci_aws_service",
    "floci_az_account_key",
    "floci_az_account_name",
    "floci_az_default_container_name",
    "floci_az_image",
    "floci_az_port",
    "floci_az_service",
    "floci_env",
    "floci_gcp_compat_proxy",
    "floci_gcp_default_bucket_name",
    "floci_gcp_image",
    "floci_gcp_port",
    "floci_gcp_project",
    "floci_gcp_service",
    "floci_mem_limit",
    "floci_oci_compartment_id",
    "floci_oci_default_bucket_name",
    "floci_oci_image",
    "floci_oci_namespace",
    "floci_oci_port",
    "floci_oci_region",
    "floci_oci_service",
    "floci_platform",
    "floci_resource_prefix",
    "floci_startup_timeout",
    "floci_tmpfs",
    "provide_floci_container",
    "provide_floci_gcp_service",
    "xdist_floci_isolation_level",
)

FlociCloud = Literal["aws", "azure", "gcp", "oci"]

FLOCI_CONTAINER_PORTS: Final[dict[FlociCloud, int]] = {"aws": 4566, "azure": 4577, "gcp": 4588, "oci": 4599}
FLOCI_HEALTH_PATHS: Final[dict[FlociCloud, str]] = {
    "aws": "/_floci/health",
    "azure": "/_floci/health",
    "gcp": "/_floci-gcp/health",
    "oci": "/_floci-oci/health",
}
DEFAULT_FLOCI_AWS_IMAGE = "floci/floci:2.7.0"
DEFAULT_FLOCI_AZ_IMAGE = "floci/floci-az:0.19.0"
DEFAULT_FLOCI_GCP_IMAGE = "floci/floci-gcp:0.15.0"
DEFAULT_FLOCI_OCI_IMAGE = "floci/floci-oci:0.9.0"
DEFAULT_FLOCI_OCI_NAMESPACE = "floci-local"
DEFAULT_FLOCI_OCI_COMPARTMENT_ID = "ocid1.tenancy.oc1..flocilocaltenancy0000000000000000000000000000000000000000"
DEFAULT_FLOCI_STARTUP_TIMEOUT = 60
_AZURITE_DEFAULT_ACCOUNT = "devstoreaccount1"
_AZURITE_DEFAULT_KEY = "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw=="
_HOP_BY_HOP_REQUEST_HEADERS = frozenset({
    "accept-encoding",
    "connection",
    "content-length",
    "host",
    "transfer-encoding",
})
_HOP_BY_HOP_RESPONSE_HEADERS = frozenset({"connection", "content-encoding", "content-length", "transfer-encoding"})


@dataclass
class FlociService(ServiceContainer):
    """Base connection metadata for a Floci cloud emulator container."""

    endpoint_url: str
    resource_prefix: str


@dataclass
class FlociGCPService(FlociService):
    """Connection metadata and helpers for a Floci GCP emulator (GCS, Pub/Sub, Firestore, Bigtable, KMS, Secret Manager)."""

    project: str

    @property
    def storage_emulator_host(self) -> str:
        """The HTTP URL value suitable for ``STORAGE_EMULATOR_HOST``."""
        return self.endpoint_url

    @property
    def pubsub_emulator_host(self) -> str:
        """The ``host:port`` value suitable for ``PUBSUB_EMULATOR_HOST``."""
        return f"{self.host}:{self.port}"

    @property
    def fsspec_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for constructing an ``fsspec`` / ``gcsfs`` filesystem against this emulator."""
        return {
            "token": "anon",
            "endpoint_url": self.endpoint_url,
        }

    @property
    def obstore_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for constructing an ``obstore`` GCS store against this emulator."""
        return {
            "base_url": self.endpoint_url,
            "bearer_token": "anon",
            "skip_signature": True,
            "client_options": {"allow_http": not self.endpoint_url.startswith("https://")},
        }

    def ensure_bucket(self, bucket_name: str) -> dict[str, Any]:
        """Create a GCS bucket on the running Floci GCP emulator without a host SDK."""
        return ensure_gcs_bucket(self.host, self.port, bucket_name, project=self.project)


@dataclass
class FlociOCIService(FlociService):
    """Connection metadata and helpers for a Floci OCI emulator (Object Storage, Queue, Vault, Secrets, Streaming)."""

    namespace: str
    region: str
    compartment_id: str

    def ensure_bucket(self, bucket_name: str) -> dict[str, Any]:
        """Create an OCI Object Storage bucket on the running Floci OCI emulator without a host SDK."""
        return ensure_oci_bucket(
            self.host,
            self.port,
            self.namespace,
            bucket_name,
            compartment_id=self.compartment_id,
        )


@dataclass
class FlociAWSService(FlociService):
    """Connection metadata and S3 bucket helper for a Floci AWS emulator (S3, SQS, SNS, DynamoDB, Secrets Manager)."""

    region: str
    access_key: str
    secret_key: str

    @property
    def fsspec_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for constructing an ``fsspec`` / ``s3fs`` filesystem against this emulator."""
        use_ssl = self.endpoint_url.startswith("https://")
        return {
            "endpoint_url": self.endpoint_url,
            "key": self.access_key,
            "secret": self.secret_key,
            "use_ssl": use_ssl,
            "client_kwargs": {"endpoint_url": self.endpoint_url, "region_name": self.region, "verify": False},
            "config_kwargs": {"s3": {"addressing_style": "path"}},
        }

    @property
    def obstore_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for constructing an ``obstore`` S3 store against this emulator."""
        return {
            "aws_endpoint": self.endpoint_url,
            "aws_access_key_id": self.access_key,
            "aws_secret_access_key": self.secret_key,
            "aws_region": self.region,
            "aws_virtual_hosted_style_request": False,
            "client_options": {"allow_http": not self.endpoint_url.startswith("https://")},
        }

    def ensure_bucket(self, bucket_name: str) -> None:
        """Create ``bucket_name`` idempotently on the running Floci AWS emulator via stdlib SigV4 ``PUT``."""
        create_s3_bucket(
            self.endpoint_url,
            bucket_name,
            access_key=self.access_key,
            secret_key=self.secret_key,
            region=self.region,
        )


@dataclass
class FlociAzureService(FlociService):
    """Connection metadata for a Floci Azure emulator (Blob Storage, Queue Storage, Service Bus, Key Vault, Cosmos DB)."""

    account_name: str
    account_key: str

    @property
    def blob_endpoint(self) -> str:
        """The path-style Azure Blob Storage endpoint URL."""
        return f"{self.endpoint_url}/{self.account_name}"

    @property
    def connection_string(self) -> str:
        """The Azure Storage connection string for this emulator."""
        return (
            "DefaultEndpointsProtocol=http;"
            f"AccountName={self.account_name};"
            f"AccountKey={self.account_key};"
            f"BlobEndpoint={self.blob_endpoint};"
        )

    @property
    def fsspec_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for constructing an ``fsspec`` / ``adlfs`` filesystem against this emulator."""
        return {
            "account_name": self.account_name,
            "account_key": self.account_key,
            "connection_string": self.connection_string,
        }

    @property
    def obstore_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for constructing an ``obstore`` Azure store against this emulator."""
        return {
            "account_name": self.account_name,
            "account_key": self.account_key,
            "endpoint": self.blob_endpoint,
            "client_options": {"allow_http": not self.blob_endpoint.startswith("https://")},
        }

    def ensure_container(self, container_name: str, *, timeout: float = 5.0) -> None:
        """Create ``container_name`` idempotently on the running Floci Azure emulator without a host SDK."""
        ensure_az_container(
            self.host,
            self.port,
            container_name,
            account_name=self.account_name,
            account_key=self.account_key,
            timeout=timeout,
        )


def check_floci_health(
    host: str,
    port: int,
    health_path: str = FLOCI_HEALTH_PATHS["aws"],
    *,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Probe a Floci health endpoint.

    Args:
        host: Mapped container host address.
        port: Mapped container gateway port.
        health_path: Health endpoint path of the image, one of ``FLOCI_HEALTH_PATHS``.
        timeout: HTTP request timeout in seconds.

    Returns:
        The health JSON object when the endpoint answers HTTP 200 with a JSON object, otherwise ``None``.
    """
    payload = http_get_json(f"http://{host}:{port}{health_path}", timeout=timeout)
    return payload if isinstance(payload, dict) else None


def ensure_az_container(
    host: str,
    port: int,
    container_name: str,
    *,
    account_name: str = _AZURITE_DEFAULT_ACCOUNT,
    account_key: str = _AZURITE_DEFAULT_KEY,
    timeout: float = 5.0,
) -> bool:
    """Create an Azure Blob Storage container on a Floci Azure emulator via stdlib HTTP.

    An existing container (HTTP 409 with ``x-ms-error-code: ContainerAlreadyExists``) returns ``False`` instead of
    raising.

    Args:
        host: Mapped container host address.
        port: Mapped container gateway port.
        container_name: Name of the Blob container to create.
        account_name: Azure storage account name.
        account_key: Base64-encoded Azure storage account key.
        timeout: HTTP request timeout in seconds.

    Returns:
        ``True`` when the container was newly created, or ``False`` when it already existed.

    Raises:
        RuntimeError: On network errors or unexpected HTTP error responses.
    """
    ms_date = email.utils.formatdate(usegmt=True)
    authorization = build_shared_key_authorization(
        method="PUT",
        account_name=account_name,
        account_key=account_key,
        container_name=container_name,
        ms_date=ms_date,
    )
    url = f"{build_service_url('http', host, port)}/{account_name}/{container_name}?restype=container"
    headers = {
        "x-ms-date": ms_date,
        "x-ms-version": AZURE_API_VERSION,
        "Authorization": authorization,
        "Content-Length": "0",
    }
    try:
        status, resp_headers, body = send_http_request(url, method="PUT", headers=headers, timeout=timeout)
    except (OSError, http.client.HTTPException) as exc:
        msg = f"Failed to create Azure Blob container {container_name!r} at {url}: {exc}"
        raise RuntimeError(msg) from exc
    if status == 201:
        return True
    if status == 409:
        error_code = next((value for key, value in resp_headers.items() if key.lower() == "x-ms-error-code"), "")
        if error_code == "ContainerAlreadyExists":
            return False
    detail = body.decode("utf-8", errors="replace").strip()
    suffix = f" ({detail})" if detail else ""
    msg = f"Failed to create Azure Blob container {container_name!r} at {url}: HTTP {status}{suffix}"
    raise RuntimeError(msg)


def ensure_gcs_bucket(
    host: str,
    port: int,
    bucket_name: str,
    *,
    project: str = "pytest-databases",
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Create a Google Cloud Storage bucket on a Floci GCP emulator via stdlib HTTP.

    An existing bucket (HTTP 409) is not an error.

    Args:
        host: Mapped container host address.
        port: Mapped container gateway port.
        bucket_name: Name of the GCS bucket to create.
        project: GCP project ID.
        timeout: HTTP request timeout in seconds.

    Returns:
        Bucket metadata returned by the emulator, or ``{"name", "project"}`` when the bucket already existed.
    """
    encoded_project = urllib.parse.quote(project, safe="")
    return _post_json(
        f"http://{host}:{port}/storage/v1/b?project={encoded_project}",
        {"name": bucket_name},
        existing={"name": bucket_name, "project": project},
        timeout=timeout,
    )


def ensure_oci_bucket(
    host: str,
    port: int,
    namespace: str,
    bucket_name: str,
    *,
    compartment_id: str = DEFAULT_FLOCI_OCI_COMPARTMENT_ID,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Create an Oracle Cloud Infrastructure Object Storage bucket on a Floci OCI emulator via stdlib HTTP.

    Floci OCI accepts unsigned requests and attributes them to its local tenancy, whose Object Storage namespace is
    ``DEFAULT_FLOCI_OCI_NAMESPACE`` and whose root compartment is ``DEFAULT_FLOCI_OCI_COMPARTMENT_ID``. An existing
    bucket (HTTP 409) is not an error.

    Args:
        host: Mapped container host address.
        port: Mapped container gateway port.
        namespace: OCI Object Storage namespace.
        bucket_name: Name of the OCI bucket to create.
        compartment_id: OCI compartment OCID that owns the bucket.
        timeout: HTTP request timeout in seconds.

    Returns:
        Bucket metadata returned by the emulator, or ``{"name", "namespace"}`` when the bucket already existed.
    """
    encoded_ns = urllib.parse.quote(namespace, safe="")
    return _post_json(
        f"http://{host}:{port}/n/{encoded_ns}/b/",
        {"name": bucket_name, "compartmentId": compartment_id},
        existing={"name": bucket_name, "namespace": namespace},
        timeout=timeout,
    )


@contextmanager
def provide_floci_container(
    container_service: ContainerService,
    *,
    image: str,
    name: str,
    container_port: int,
    health_path: str,
    isolation_level: XdistIsolationLevel = "database",
    host_port: int | None = None,
    timeout: int = DEFAULT_FLOCI_STARTUP_TIMEOUT,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[ServiceContainer, None, None]:
    """Start and yield a ready Floci emulator container.

    Args:
        container_service: Container runtime service.
        image: Floci image to run.
        name: Base container name; ``_<worker number>`` is appended under xdist with ``server`` isolation.
        container_port: Gateway port inside the container, one of ``FLOCI_CONTAINER_PORTS``.
        health_path: Health endpoint path, one of ``FLOCI_HEALTH_PATHS``.
        isolation_level: pytest-xdist isolation level.
        host_port: Optional pinned host TCP port for the cloud gateway container port.
        timeout: Maximum seconds to wait for container readiness.
        tmpfs: Optional container tmpfs mount mapping.
        mem_limit: Optional container memory limit string.
        env: Optional extra environment variables passed to the container.
        platform: Optional container platform override.

    Yields:
        A ready ServiceContainer instance.

    Raises:
        ValueError: If ``timeout`` is not a positive integer.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    worker_num = get_xdist_worker_num()
    transient = False
    if worker_num is not None and isolation_level == "server":
        name = f"{name}_{worker_num}"
        transient = True

    with container_service.run(
        image=image,
        name=name,
        container_port=container_port,
        check=partial(_is_floci_ready, health_path=health_path),
        timeout=timeout,
        pause=0.25,
        transient=transient,
        host_port=host_port,
        tmpfs=tmpfs,
        mem_limit=mem_limit,
        env=dict(env) if env is not None else None,
        platform=platform,
    ) as service:
        yield service


@pytest.fixture(scope="session")
def xdist_floci_isolation_level() -> XdistIsolationLevel:
    """Provide the pytest-xdist isolation level for Floci emulators."""
    return "database"


@pytest.fixture(scope="session")
def floci_startup_timeout() -> int:
    """Return the Floci emulator startup timeout in seconds (``FLOCI_STARTUP_TIMEOUT``)."""
    return env_positive_int("FLOCI_STARTUP_TIMEOUT", DEFAULT_FLOCI_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def floci_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for Floci containers."""
    return None


@pytest.fixture(scope="session")
def floci_mem_limit() -> str | None:
    """Return an optional memory limit override for Floci containers (``FLOCI_MEM_LIMIT``)."""
    return env_str("FLOCI_MEM_LIMIT")


@pytest.fixture(scope="session")
def floci_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables passed to Floci containers."""
    return None


@pytest.fixture(scope="session")
def floci_platform() -> str | None:
    """Return an optional container platform override for Floci containers (``FLOCI_PLATFORM``)."""
    return env_str("FLOCI_PLATFORM")


@pytest.fixture(scope="session")
def floci_resource_prefix(xdist_floci_isolation_level: XdistIsolationLevel) -> str:
    """Provide a worker-scoped resource name prefix for Floci emulators."""
    env_value = os.getenv("FLOCI_RESOURCE_PREFIX")
    base = env_value or "pytest-databases-"
    worker_num = get_xdist_worker_num()
    if worker_num is not None and (xdist_floci_isolation_level == "database" or not env_value):
        return f"{base}{worker_num}-" if base.endswith("-") else f"{base}-{worker_num}-"
    return base


@pytest.fixture(scope="session")
def floci_gcp_image() -> str:
    """Provide the Floci GCP emulator container image."""
    return os.getenv("FLOCI_GCP_IMAGE", DEFAULT_FLOCI_GCP_IMAGE)


@pytest.fixture(scope="session")
def floci_gcp_project(xdist_floci_isolation_level: XdistIsolationLevel) -> str:
    """Provide a worker-scoped GCP project ID for Floci GCP tests."""
    env_value = os.getenv("FLOCI_GCP_PROJECT")
    base = env_value or "pytest-databases"
    worker_num = get_xdist_worker_num()
    if worker_num is not None and (xdist_floci_isolation_level == "database" or not env_value):
        return f"{base}-{worker_num}"
    return base


@contextmanager
def provide_floci_gcp_service(
    container_service: ContainerService,
    *,
    image: str = DEFAULT_FLOCI_GCP_IMAGE,
    project: str = "pytest-databases",
    resource_prefix: str = "pytest-databases-",
    isolation_level: XdistIsolationLevel = "database",
    compat_proxy: bool = True,
    host_port: int | None = None,
    timeout: int = DEFAULT_FLOCI_STARTUP_TIMEOUT,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[FlociGCPService, None, None]:
    """Start Floci GCP and optionally front it with the GCS XML/JSON compatibility proxy.

    Args:
        container_service: Container runtime service.
        image: Floci GCP image to run.
        project: GCP project ID.
        resource_prefix: Worker-scoped resource prefix.
        isolation_level: ``pytest-xdist`` isolation level.
        compat_proxy: Whether to front Floci GCP with the GCS compatibility proxy.
        host_port: Optional pinned host TCP port for the Floci GCP gateway container port.
        timeout: Maximum seconds to wait for container readiness.
        tmpfs: Optional container tmpfs mount mapping.
        mem_limit: Optional container memory limit string.
        env: Optional extra environment variables passed to the container.
        platform: Optional container platform override.

    Yields:
        A configured FlociGCPService instance.

    Raises:
        ValueError: If ``timeout`` is not a positive integer.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    with provide_floci_container(
        container_service,
        image=image,
        name="floci_gcp",
        container_port=FLOCI_CONTAINER_PORTS["gcp"],
        health_path=FLOCI_HEALTH_PATHS["gcp"],
        isolation_level=isolation_level,
        host_port=host_port,
        timeout=timeout,
        tmpfs=tmpfs,
        mem_limit=mem_limit,
        env=env,
        platform=platform,
    ) as service:
        endpoint_cm = (
            _start_floci_gcp_compat_proxy(service.host, service.port)
            if compat_proxy
            else nullcontext((service.host, service.port))
        )
        with endpoint_cm as (endpoint_host, endpoint_port):
            yield FlociGCPService(
                container=service.container,
                host=endpoint_host,
                port=endpoint_port,
                endpoint_url=f"http://{endpoint_host}:{endpoint_port}",
                resource_prefix=resource_prefix,
                project=project,
            )


@pytest.fixture(scope="session")
def floci_gcp_compat_proxy() -> bool:
    """Return whether ``floci_gcp_service`` starts the GCS compatibility proxy."""
    raw = os.getenv("FLOCI_GCP_COMPAT_PROXY")
    if raw is None:
        return True
    return raw.strip().lower() in TRUE_VALUES


@pytest.fixture(scope="session")
def floci_gcp_port() -> int | None:
    """Return an optional pinned host TCP port for Floci GCP (``FLOCI_GCP_PORT``)."""
    return env_port("FLOCI_GCP_PORT")


@pytest.fixture(scope="session")
def floci_gcp_default_bucket_name(
    floci_resource_prefix: str,
    xdist_floci_isolation_level: XdistIsolationLevel,
) -> str:
    """Provide a worker-isolated default GCS bucket name for Floci GCP tests."""
    return _resolve_floci_default_name(
        "FLOCI_GCP_DEFAULT_BUCKET_NAME",
        floci_resource_prefix,
        "gcs",
        xdist_floci_isolation_level,
    )


@pytest.fixture(scope="session")
def floci_gcp_service(
    container_service: ContainerService,
    floci_gcp_image: str,
    floci_gcp_project: str,
    floci_resource_prefix: str,
    xdist_floci_isolation_level: XdistIsolationLevel,
    floci_gcp_compat_proxy: bool,
    floci_gcp_port: int | None,
    floci_startup_timeout: int,
    floci_tmpfs: dict[str, str] | None,
    floci_mem_limit: str | None,
    floci_env: Mapping[str, str] | None,
    floci_platform: str | None,
) -> Generator[FlociGCPService, None, None]:
    """Start and yield a ready Floci GCP emulator service container.

    Yields:
        A configured FlociGCPService instance.
    """
    with provide_floci_gcp_service(
        container_service,
        image=floci_gcp_image,
        project=floci_gcp_project,
        resource_prefix=floci_resource_prefix,
        isolation_level=xdist_floci_isolation_level,
        compat_proxy=floci_gcp_compat_proxy,
        host_port=floci_gcp_port,
        timeout=floci_startup_timeout,
        tmpfs=floci_tmpfs,
        mem_limit=floci_mem_limit,
        env=floci_env,
        platform=floci_platform,
    ) as service:
        yield service


@pytest.fixture(scope="session")
def floci_oci_image() -> str:
    """Provide the Floci OCI emulator container image."""
    return os.getenv("FLOCI_OCI_IMAGE", DEFAULT_FLOCI_OCI_IMAGE)


@pytest.fixture(scope="session")
def floci_oci_namespace() -> str:
    """Provide the OCI Object Storage namespace of the Floci OCI local tenancy."""
    return os.getenv("FLOCI_OCI_NAMESPACE", DEFAULT_FLOCI_OCI_NAMESPACE)


@pytest.fixture(scope="session")
def floci_oci_region() -> str:
    """Provide the default OCI region for the Floci OCI emulator."""
    return os.getenv("FLOCI_OCI_REGION", "us-ashburn-1")


@pytest.fixture(scope="session")
def floci_oci_compartment_id() -> str:
    """Provide the compartment OCID for Floci OCI resources (the local tenancy root compartment)."""
    return os.getenv("FLOCI_OCI_COMPARTMENT_ID", DEFAULT_FLOCI_OCI_COMPARTMENT_ID)


@pytest.fixture(scope="session")
def floci_oci_port() -> int | None:
    """Return an optional pinned host TCP port for Floci OCI (``FLOCI_OCI_PORT``)."""
    return env_port("FLOCI_OCI_PORT")


@pytest.fixture(scope="session")
def floci_oci_default_bucket_name(
    floci_resource_prefix: str,
    xdist_floci_isolation_level: XdistIsolationLevel,
) -> str:
    """Provide a worker-isolated default Object Storage bucket name for Floci OCI tests."""
    return _resolve_floci_default_name(
        "FLOCI_OCI_DEFAULT_BUCKET_NAME",
        floci_resource_prefix,
        "oci",
        xdist_floci_isolation_level,
    )


@pytest.fixture(scope="session")
def floci_oci_service(
    container_service: ContainerService,
    floci_oci_image: str,
    floci_oci_namespace: str,
    floci_oci_region: str,
    floci_oci_compartment_id: str,
    floci_resource_prefix: str,
    xdist_floci_isolation_level: XdistIsolationLevel,
    floci_oci_port: int | None,
    floci_startup_timeout: int,
    floci_tmpfs: dict[str, str] | None,
    floci_mem_limit: str | None,
    floci_env: Mapping[str, str] | None,
    floci_platform: str | None,
) -> Generator[FlociOCIService, None, None]:
    """Start and yield a ready Floci OCI emulator service container.

    Yields:
        A configured FlociOCIService instance.
    """
    with provide_floci_container(
        container_service,
        image=floci_oci_image,
        name="floci_oci",
        container_port=FLOCI_CONTAINER_PORTS["oci"],
        health_path=FLOCI_HEALTH_PATHS["oci"],
        isolation_level=xdist_floci_isolation_level,
        host_port=floci_oci_port,
        timeout=floci_startup_timeout,
        tmpfs=floci_tmpfs,
        mem_limit=floci_mem_limit,
        env=floci_env,
        platform=floci_platform,
    ) as service:
        yield FlociOCIService(
            container=service.container,
            host=service.host,
            port=service.port,
            endpoint_url=f"http://{service.host}:{service.port}",
            resource_prefix=floci_resource_prefix,
            namespace=floci_oci_namespace,
            region=floci_oci_region,
            compartment_id=floci_oci_compartment_id,
        )


@pytest.fixture(scope="session")
def floci_aws_image() -> str:
    """Provide the Floci AWS emulator container image."""
    return os.getenv("FLOCI_AWS_IMAGE", DEFAULT_FLOCI_AWS_IMAGE)


@pytest.fixture(scope="session")
def floci_aws_region() -> str:
    """Provide the default AWS region for the Floci AWS emulator."""
    return os.getenv("FLOCI_AWS_REGION", "us-east-1")


@pytest.fixture(scope="session")
def floci_aws_access_key() -> str:
    """Provide the test AWS access key ID for the Floci AWS emulator."""
    return os.getenv("FLOCI_AWS_ACCESS_KEY", "test")


@pytest.fixture(scope="session")
def floci_aws_secret_key() -> str:
    """Provide the test AWS secret access key for the Floci AWS emulator."""
    return os.getenv("FLOCI_AWS_SECRET_KEY", "test")


@pytest.fixture(scope="session")
def floci_aws_port() -> int | None:
    """Return an optional pinned host TCP port for Floci AWS (``FLOCI_AWS_PORT``)."""
    return env_port("FLOCI_AWS_PORT")


@pytest.fixture(scope="session")
def floci_aws_default_bucket_name(
    floci_resource_prefix: str,
    xdist_floci_isolation_level: XdistIsolationLevel,
) -> str:
    """Provide a worker-isolated default S3 bucket name for Floci AWS tests."""
    return _resolve_floci_default_name(
        "FLOCI_AWS_DEFAULT_BUCKET_NAME",
        floci_resource_prefix,
        "s3",
        xdist_floci_isolation_level,
    )


@pytest.fixture(scope="session")
def floci_aws_service(
    container_service: ContainerService,
    floci_aws_image: str,
    floci_aws_region: str,
    floci_aws_access_key: str,
    floci_aws_secret_key: str,
    floci_resource_prefix: str,
    xdist_floci_isolation_level: XdistIsolationLevel,
    floci_aws_port: int | None,
    floci_startup_timeout: int,
    floci_tmpfs: dict[str, str] | None,
    floci_mem_limit: str | None,
    floci_env: Mapping[str, str] | None,
    floci_platform: str | None,
) -> Generator[FlociAWSService, None, None]:
    """Start and yield a ready Floci AWS emulator service container.

    Yields:
        A configured FlociAWSService instance.
    """
    with provide_floci_container(
        container_service,
        image=floci_aws_image,
        name="floci_aws",
        container_port=FLOCI_CONTAINER_PORTS["aws"],
        health_path=FLOCI_HEALTH_PATHS["aws"],
        isolation_level=xdist_floci_isolation_level,
        host_port=floci_aws_port,
        timeout=floci_startup_timeout,
        tmpfs=floci_tmpfs,
        mem_limit=floci_mem_limit,
        env=floci_env,
        platform=floci_platform,
    ) as service:
        yield FlociAWSService(
            container=service.container,
            host=service.host,
            port=service.port,
            endpoint_url=f"http://{service.host}:{service.port}",
            resource_prefix=floci_resource_prefix,
            region=floci_aws_region,
            access_key=floci_aws_access_key,
            secret_key=floci_aws_secret_key,
        )


@pytest.fixture(scope="session")
def floci_az_image() -> str:
    """Provide the Floci Azure emulator container image."""
    return os.getenv("FLOCI_AZ_IMAGE", DEFAULT_FLOCI_AZ_IMAGE)


@pytest.fixture(scope="session")
def floci_az_account_name() -> str:
    """Provide the default Azure storage account name for the Floci Azure emulator."""
    return os.getenv("FLOCI_AZ_ACCOUNT_NAME", _AZURITE_DEFAULT_ACCOUNT)


@pytest.fixture(scope="session")
def floci_az_account_key() -> str:
    """Provide the default Azure storage account key for the Floci Azure emulator."""
    return os.getenv("FLOCI_AZ_ACCOUNT_KEY", _AZURITE_DEFAULT_KEY)


@pytest.fixture(scope="session")
def floci_az_port() -> int | None:
    """Return an optional pinned host TCP port for Floci Azure (``FLOCI_AZ_PORT``)."""
    return env_port("FLOCI_AZ_PORT")


@pytest.fixture(scope="session")
def floci_az_default_container_name(
    floci_resource_prefix: str,
    xdist_floci_isolation_level: XdistIsolationLevel,
) -> str:
    """Provide a worker-isolated default Blob Storage container name for Floci Azure tests."""
    return _resolve_floci_default_name(
        "FLOCI_AZ_DEFAULT_CONTAINER_NAME",
        floci_resource_prefix,
        "az",
        xdist_floci_isolation_level,
    )


@pytest.fixture(scope="session")
def floci_az_service(
    container_service: ContainerService,
    floci_az_image: str,
    floci_az_account_name: str,
    floci_az_account_key: str,
    floci_resource_prefix: str,
    xdist_floci_isolation_level: XdistIsolationLevel,
    floci_az_port: int | None,
    floci_startup_timeout: int,
    floci_tmpfs: dict[str, str] | None,
    floci_mem_limit: str | None,
    floci_env: Mapping[str, str] | None,
    floci_platform: str | None,
) -> Generator[FlociAzureService, None, None]:
    """Start and yield a ready Floci Azure emulator service container.

    Yields:
        A configured FlociAzureService instance.
    """
    with provide_floci_container(
        container_service,
        image=floci_az_image,
        name="floci_az",
        container_port=FLOCI_CONTAINER_PORTS["azure"],
        health_path=FLOCI_HEALTH_PATHS["azure"],
        isolation_level=xdist_floci_isolation_level,
        host_port=floci_az_port,
        timeout=floci_startup_timeout,
        tmpfs=floci_tmpfs,
        mem_limit=floci_mem_limit,
        env=floci_env,
        platform=floci_platform,
    ) as service:
        yield FlociAzureService(
            container=service.container,
            host=service.host,
            port=service.port,
            endpoint_url=f"http://{service.host}:{service.port}",
            resource_prefix=floci_resource_prefix,
            account_name=floci_az_account_name,
            account_key=floci_az_account_key,
        )


class _FlociGCPCompatHTTPServer(http.server.ThreadingHTTPServer):
    """Daemon loopback server fronting a Floci GCP container."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        super().__init__(("127.0.0.1", 0), _FlociGCPCompatHandler)


class _FlociGCPCompatHandler(http.server.BaseHTTPRequestHandler):
    """HTTP compatibility handler translating GCS XML HEAD, copy, and listing metadata."""

    def do_GET(self) -> None:
        """Forward a GET request and normalize 2xx headers/XML metadata."""
        self._handle_standard_request()

    def do_POST(self) -> None:
        """Forward a POST request."""
        self._handle_standard_request()

    def do_PUT(self) -> None:
        """Translate ``x-goog-copy-source`` PUTs to JSON ``copyTo``, or forward regular PUTs."""
        copy_source = next(
            (value for key, value in self.headers.items() if key.lower() == "x-goog-copy-source"),
            None,
        )
        if copy_source is not None:
            self._handle_xml_copy(copy_source)
            return
        self._handle_standard_request()

    def do_DELETE(self) -> None:
        """Forward a DELETE request."""
        self._handle_standard_request()

    def do_PATCH(self) -> None:
        """Forward a PATCH request."""
        self._handle_standard_request()

    def do_HEAD(self) -> None:
        """Serve XML/REST HEAD requests via upstream GET with exact Content-Length and empty body."""
        self._handle_head_via_get()

    def do_OPTIONS(self) -> None:
        """Forward an OPTIONS request."""
        self._handle_standard_request()

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Suppress HTTP access logging during test runs."""
        _ = (self.command, code, size)

    @staticmethod
    def _augment_list_bucket_xml(body: bytes) -> bytes:
        """Inject missing ``<ETag>`` and ``<LastModified>`` elements into S3 ``ListBucketResult`` XML ``<Contents>``."""
        if b"ListBucketResult" not in body:
            return body

        in_contents = False
        current_prefix = ""
        has_etag = False
        has_last_modified = False
        capture_key = False
        key_parts: list[str] = []
        insertions: list[tuple[int, bytes]] = []
        parser = xml.parsers.expat.ParserCreate()

        def start_element(name: str, _attrs: dict[str, str]) -> None:
            nonlocal capture_key, current_prefix, has_etag, has_last_modified, in_contents, key_parts
            prefix, sep, local = name.rpartition(":")
            elem_prefix = f"{prefix}{sep}"
            if local == "Contents":
                in_contents = True
                current_prefix = elem_prefix
                has_etag = False
                has_last_modified = False
                capture_key = False
                key_parts = []
                return
            if not in_contents:
                return
            if local == "ETag":
                has_etag = True
            elif local == "LastModified":
                has_last_modified = True
            elif local == "Key":
                capture_key = True

        def char_data(data: str) -> None:
            if in_contents and capture_key:
                key_parts.append(data)

        def end_element(name: str) -> None:
            nonlocal capture_key, in_contents
            _, _, local = name.rpartition(":")
            if not in_contents:
                return
            if local == "Key":
                capture_key = False
                return
            if local == "Contents":
                chunks: list[bytes] = []
                if not has_etag:
                    key_bytes = "".join(key_parts).encode("utf-8")
                    etag_hex = hashlib.md5(key_bytes, usedforsecurity=False).hexdigest()
                    chunks.append(f"<{current_prefix}ETag>&quot;{etag_hex}&quot;</{current_prefix}ETag>".encode())
                if not has_last_modified:
                    iso_ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    chunks.append(f"<{current_prefix}LastModified>{iso_ts}</{current_prefix}LastModified>".encode())
                if chunks:
                    insertions.append((parser.CurrentByteIndex, b"".join(chunks)))
                in_contents = False
                capture_key = False

        parser.StartElementHandler = start_element
        parser.CharacterDataHandler = char_data
        parser.EndElementHandler = end_element
        try:
            parser.Parse(body, True)
        except xml.parsers.expat.ExpatError:
            return body
        if not insertions:
            return body
        mutable = bytearray(body)
        for offset, insertion in reversed(insertions):
            mutable[offset:offset] = insertion
        return bytes(mutable)

    @staticmethod
    def _format_etag_from_body(body: bytes) -> str:
        """Format a quoted MD5 ETag header value from response bytes."""
        return f'"{hashlib.md5(body, usedforsecurity=False).hexdigest()}"'

    @staticmethod
    def _normalize_copy_etag(payload: object, fallback_body: bytes) -> str:
        """Extract or synthesize a quoted ETag from a GCS ``copyTo`` JSON payload."""
        if isinstance(payload, dict):
            raw_etag = payload.get("etag") or payload.get("md5Hash")
            if isinstance(raw_etag, str) and raw_etag:
                stripped = raw_etag.strip('"')
                return f'"{stripped}"'
        return _FlociGCPCompatHandler._format_etag_from_body(fallback_body)

    def _get_server(self) -> _FlociGCPCompatHTTPServer:
        server = self.server
        if not isinstance(server, _FlociGCPCompatHTTPServer):
            msg = f"Unexpected server type: {type(server).__name__}"
            raise TypeError(msg)
        return server

    def _forward_headers(self) -> dict[str, str]:
        return {key: value for key, value in self.headers.items() if key.lower() not in _HOP_BY_HOP_REQUEST_HEADERS}

    def _read_request_body(self) -> bytes:
        return read_http_handler_body(self.headers, self.rfile)

    def _is_xml_bucket_listing_request(self, body: bytes) -> bool:
        if self.command != "GET":
            return False
        path = urllib.parse.urlsplit(self.path).path.strip("/")
        if not path or "/" in path:
            return False
        trimmed = body.lstrip()
        return trimmed.startswith((b"<?xml", b"<ListBucketResult"))

    def _send_upstream_failure(self, status: int, message: str) -> None:
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _write_normalized_response(
        self,
        status: int,
        upstream_headers: dict[str, str],
        body: bytes,
        *,
        is_head: bool = False,
    ) -> None:
        final_body = body
        if not is_head and 200 <= status < 300 and self._is_xml_bucket_listing_request(final_body):
            final_body = self._augment_list_bucket_xml(final_body)
        headers_out: list[tuple[str, str]] = [
            (key, value) for key, value in upstream_headers.items() if key.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS
        ]
        if 200 <= status < 300:
            lower_keys = {key.lower() for key, _ in headers_out}
            if "etag" not in lower_keys:
                headers_out.append(("ETag", self._format_etag_from_body(final_body)))
            if "last-modified" not in lower_keys:
                headers_out.append(("Last-Modified", email.utils.formatdate(usegmt=True)))
        self.send_response(status)
        for key, value in headers_out:
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(final_body)))
        self.end_headers()
        if not is_head and final_body:
            self.wfile.write(final_body)

    def _handle_head_via_get(self) -> None:
        server = self._get_server()
        upstream_url = f"http://{server.upstream_host}:{server.upstream_port}{self.path}"
        req = urllib.request.Request(upstream_url, headers=self._forward_headers(), method="GET")
        try:
            status, resp_headers, resp_body = send_http_request(req, timeout=30.0)
        except (OSError, http.client.HTTPException) as exc:
            self._send_upstream_failure(502, str(exc))
            return
        self._write_normalized_response(status, resp_headers, resp_body, is_head=True)

    def _parse_copy_coordinates(self, copy_source: str) -> tuple[str, str, str, str] | None:
        src_clean = copy_source.split("?", 1)[0].lstrip("/")
        if "/" not in src_clean:
            self._send_upstream_failure(400, f"Invalid x-goog-copy-source header: {copy_source!r}")
            return None
        dst_clean = urllib.parse.urlsplit(self.path).path.lstrip("/")
        if "/" not in dst_clean:
            self._send_upstream_failure(400, f"Invalid copy destination path: {self.path!r}")
            return None
        raw_src_b, raw_src_k = src_clean.split("/", 1)
        raw_dst_b, raw_dst_k = dst_clean.split("/", 1)
        coords = (
            urllib.parse.unquote(raw_src_b),
            urllib.parse.unquote(raw_src_k),
            urllib.parse.unquote(raw_dst_b),
            urllib.parse.unquote(raw_dst_k),
        )
        if not all(coords):
            self._send_upstream_failure(400, "Copy source and destination buckets and object keys must be non-empty")
            return None
        return coords

    def _handle_xml_copy(self, copy_source: str) -> None:
        coords = self._parse_copy_coordinates(copy_source)
        if coords is None:
            return
        src_b, src_k, dst_b, dst_k = coords
        server = self._get_server()
        copy_url = (
            f"http://{server.upstream_host}:{server.upstream_port}/storage/v1/b/"
            f"{urllib.parse.quote(src_b, safe='')}/o/{urllib.parse.quote(src_k, safe='')}/copyTo/"
            f"b/{urllib.parse.quote(dst_b, safe='')}/o/{urllib.parse.quote(dst_k, safe='')}"
        )
        req = urllib.request.Request(
            copy_url,
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            status, resp_headers, resp_body = send_http_request(req, timeout=30.0)
        except (OSError, http.client.HTTPException) as exc:
            self._send_upstream_failure(502, str(exc))
            return
        if status >= 400:
            self._write_normalized_response(status, resp_headers, resp_body)
            return
        try:
            parsed = json.loads(resp_body.decode("utf-8")) if resp_body else {}
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = {}
        etag = self._normalize_copy_etag(parsed, resp_body)
        iso_ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        xml_body = (
            f"<CopyObjectResult><LastModified>{iso_ts}</LastModified>"
            f"<ETag>{html.escape(etag, quote=True)}</ETag></CopyObjectResult>"
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.send_header("ETag", etag)
        self.send_header("Last-Modified", email.utils.formatdate(usegmt=True))
        self.send_header("Content-Length", str(len(xml_body)))
        self.end_headers()
        self.wfile.write(xml_body)

    def _handle_standard_request(self) -> None:
        server = self._get_server()
        try:
            raw_body = self._read_request_body()
        except ValueError as exc:
            self._send_upstream_failure(400, f"Invalid HTTP request body: {exc}")
            return
        upstream_url = f"http://{server.upstream_host}:{server.upstream_port}{self.path}"
        outgoing_headers = self._forward_headers()
        if raw_body or self.command in {"POST", "PUT", "PATCH"}:
            outgoing_headers["Content-Length"] = str(len(raw_body))
        request_data = raw_body if raw_body or self.command in {"POST", "PUT", "PATCH"} else None
        req = urllib.request.Request(upstream_url, data=request_data, headers=outgoing_headers, method=self.command)
        try:
            status, resp_headers, resp_body = send_http_request(req, timeout=30.0)
        except (OSError, http.client.HTTPException) as exc:
            self._send_upstream_failure(502, str(exc))
            return
        self._write_normalized_response(status, resp_headers, resp_body)


def _resolve_floci_default_name(
    env_var: str,
    floci_resource_prefix: str,
    suffix: str,
    isolation_level: XdistIsolationLevel,
) -> str:
    """Resolve a default Floci bucket or container name with worker isolation on env overrides."""
    env_value = env_str(env_var)
    if env_value is not None:
        worker_num = get_xdist_worker_num()
        if worker_num is not None and isolation_level == "database":
            return f"{env_value}-{worker_num}"
        return env_value
    return f"{floci_resource_prefix}{suffix}"


def _post_json(url: str, payload: dict[str, Any], *, existing: dict[str, Any], timeout: float) -> dict[str, Any]:
    """POST a JSON document and return the JSON object response, or ``existing`` on HTTP 409."""
    status, body = http_request(
        url,
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )
    if status == 409:
        return existing
    raise_for_http_status(url, status, body)
    parsed = json.loads(body) if body.strip() else None
    return parsed if isinstance(parsed, dict) else existing


def _is_floci_ready(service: ServiceContainer, *, health_path: str) -> bool:
    """Return ``True`` when the Floci health endpoint answers with a JSON object."""
    return check_floci_health(service.host, service.port, health_path) is not None


@contextmanager
def _start_floci_gcp_compat_proxy(upstream_host: str, upstream_port: int) -> Generator[tuple[str, int], None, None]:
    """Start the ephemeral loopback compatibility proxy fronting a Floci GCP container.

    Yields:
        Tuple of ``(host, port)`` for the bound loopback proxy socket.
    """
    with start_loopback_http_proxy(_FlociGCPCompatHTTPServer(upstream_host, upstream_port)) as endpoint:
        yield endpoint
