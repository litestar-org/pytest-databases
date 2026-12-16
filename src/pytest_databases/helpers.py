"""Helper utilities for hashing, pytest-xdist worker discovery, HTTP probes, S3 provisioning, and Postgres templates."""

from __future__ import annotations

import contextlib
import dataclasses
import email.message
import hashlib
import hmac
import http.client
import http.server
import io
import json
import os
import platform
import re
import shlex
import socket
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.request
import warnings
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, Self
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request

import filelock

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence

    import pytest

__all__ = (
    "BUCKET_EXISTS_CODES",
    "DEFAULT_REGION",
    "DEFAULT_TEMPLATE_NAME",
    "DEFAULT_WORKER_PREFIX",
    "EMPTY_PAYLOAD_SHA256",
    "IDENTIFIER_PATTERN",
    "MAX_IDENTIFIER_LENGTH",
    "SIGNED_HEADERS",
    "STAGING_SUFFIX",
    "TRUE_VALUES",
    "PostgresConnectionSupport",
    "PostgresTemplateSupport",
    "S3ServiceSupport",
    "SQLRunner",
    "build_bucket_request",
    "build_service_url",
    "clone_database",
    "compute_fingerprint",
    "container_file_lock",
    "create_database_from_template",
    "create_s3_bucket",
    "derive_signing_key",
    "drop_database",
    "ensure_template",
    "env_command",
    "env_port",
    "env_positive_int",
    "env_str",
    "exec_output_to_bytes",
    "first_registered_fixture",
    "get_cpu_architecture",
    "get_xdist_worker_count",
    "get_xdist_worker_id",
    "get_xdist_worker_num",
    "has_external_fixture_override",
    "http_get_json",
    "http_get_ok",
    "http_request",
    "is_fixture_registered",
    "make_connection_string",
    "normalize_command",
    "raise_for_http_status",
    "read_http_handler_body",
    "read_init_scripts",
    "resolve_legacy_platform",
    "resolve_template_name",
    "run_container_init_once",
    "run_container_init_scripts",
    "send_http_request",
    "simple_string_hash",
    "split_template_setup",
    "start_loopback_http_proxy",
    "sweep_databases",
    "tcp_port_open",
    "unverified_ssl_context",
    "validate_identifier",
)

TRUE_VALUES: set[str] = {"True", "true", "1", "yes", "y", "Y", "T", "on", "enabled", "ok"}
DEFAULT_REGION = "us-east-1"
EMPTY_PAYLOAD_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
SIGNED_HEADERS = "host;x-amz-content-sha256;x-amz-date"
BUCKET_EXISTS_CODES = ("BucketAlreadyOwnedByYou", "BucketAlreadyExists")
DEFAULT_TEMPLATE_NAME = "pytest_databases_template"
DEFAULT_WORKER_PREFIX = "pytest_databases_"
STAGING_SUFFIX = "_staging"
MAX_IDENTIFIER_LENGTH = 63
IDENTIFIER_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_RETRYABLE_HTTP_STATUS = 503
_RETRY_INTERVAL_SECONDS = 0.25
_LIBPQ_PLAIN_VALUE = re.compile(r"[^\s'\\]+")
_LOCK_SCOPE_UNSAFE = re.compile(r"[^A-Za-z0-9]+")
_UNVERIFIED_SSL_CONTEXT: ssl.SSLContext | None = None
_DIRECT_UNVERIFIED_OPENER: urllib.request.OpenerDirector | None = None


class _BinaryReader(Protocol):
    """Structural readable binary stream protocol for HTTP request bodies."""

    def read(self, size: int, /) -> bytes: ...

    def readline(self, size: int, /) -> bytes: ...


class _ByteHasher(Protocol):
    """Structural incremental hash protocol accepting byte chunks."""

    def update(self, data: bytes, /) -> object: ...


class _HeaderGetter(Protocol):
    """Structural lookup protocol satisfied by ``Mapping`` and ``email.message.Message``."""

    def get(self, key: str, /) -> object: ...


class SQLRunner(Protocol):
    """Execute one SQL statement against ``database`` and return ``(exit_code, output)``."""

    def __call__(self, database: str, sql: str, *, tuples_only: bool = False) -> tuple[int, bytes]: ...


class PostgresConnectionSupport:
    """Connection string and URL properties shared by PostgreSQL service dataclasses.

    Subclasses are dataclasses with ``host``, ``port``, ``user``, ``password``, and ``database`` fields.
    """

    host: str
    port: int
    user: str
    password: str
    database: str

    @property
    def dsn(self) -> str:
        """Libpq keyword/value connection string for this service.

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
        """Standard ``postgresql://`` connection URI for this service.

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


class PostgresTemplateSupport(PostgresConnectionSupport):
    """Connection string, clone, drop, and template methods shared by the PostgreSQL service dataclasses.

    Subclasses are dataclasses with ``host``, ``port``, ``user``, ``password``, and ``database`` fields and implement
    :meth:`_run_sql`.
    """

    def clone_template_database(self, target_db: str, *, source_db: str | None = None) -> str:
        """Clone ``source_db`` (defaults to ``self.database``) into ``target_db``.

        Returns:
            The name of the created database.
        """
        return clone_database(self._run_sql, source=source_db or self.database, target=target_db)

    def drop_database_force(self, db_name: str) -> None:
        """Terminate active backends and drop ``db_name`` if it exists."""
        drop_database(self._run_sql, db_name)

    def ensure_template(
        self,
        template_name: str = DEFAULT_TEMPLATE_NAME,
        *,
        setup_fn: Callable[[Self], object] | None = None,
        setup_sql: str | Path | Sequence[str | Path] | None = None,
        init_sql: str | Path | Sequence[str | Path] | None = None,
        fingerprint_sources: Sequence[str | bytes | Path] = (),
        lock_dir: Path | str | None = None,
        lock_timeout: float = 180.0,
    ) -> str:
        """Build a template database once and return its name.

        The name is ``template_name`` plus a 12-character digest of ``init_sql``, ``setup_sql`` (SQL text and file
        contents), and ``fingerprint_sources``, so a changed setup builds a new template instead of reusing a stale one.
        A setup callable cannot be fingerprinted; list its inputs in ``fingerprint_sources``. A file lock in
        ``lock_dir`` (default: the system temp directory) scoped to this server makes concurrent workers build it only
        once.

        Args:
            template_name: Template name, or the name prefix when a digest is appended.
            setup_fn: Callable receiving a copy of this service pointed at the staging database.
            setup_sql: SQL statements or ``.sql`` file paths executed against the staging database.
            init_sql: Optional provider extension bootstrap statements or ``.sql`` paths executed strictly before
                ``setup_sql`` and ``setup_fn``.
            fingerprint_sources: Extra strings, bytes, files, or directories folded into the digest.
            lock_dir: Directory for the cross-process lock file.
            lock_timeout: Seconds to wait for the lock.

        Returns:
            The template database name.
        """
        return ensure_template(
            self._run_sql,
            template_name=template_name,
            setup_sql=self._as_statements(setup_sql),
            init_sql=self._as_statements(init_sql),
            setup_fn=None if setup_fn is None else lambda staging: setup_fn(self._with_database(staging)),
            fingerprint_sources=fingerprint_sources,
            lock_dir=lock_dir,
            lock_timeout=lock_timeout,
            lock_scope=f"{self.host}_{self.port}",
        )

    def create_worker_database_from_template(self, template_name: str, worker_db: str) -> str:
        """Drop ``worker_db`` if present and recreate it from ``template_name``.

        Returns:
            The name of the created database.
        """
        return create_database_from_template(self._run_sql, template=template_name, target=worker_db)

    def sweep_worker_databases(self, prefix: str = DEFAULT_WORKER_PREFIX) -> list[str]:
        """Drop non-template databases whose names start with ``prefix``.

        This is a session-end helper: it also drops databases that other workers are still using. Template and
        ``*_staging`` databases, ``postgres``, and this service's own database are kept.

        Returns:
            The dropped database names.
        """
        return sweep_databases(self._run_sql, prefix=prefix, exclude=(self.database, "postgres"))

    @staticmethod
    def compute_fingerprint(*sources: str | bytes | Path) -> str:
        """Compute a 12-character SHA-256 digest of strings, bytes, files, or directories.

        Returns:
            The lowercase hex digest.
        """
        return compute_fingerprint(*sources)

    def _with_database(self, database: str) -> Self:
        """Return a copy of this service pointed at ``database``.

        Returns:
            The copied service.
        """
        return dataclasses.replace(self, database=database)  # type: ignore[type-var]

    def _run_sql(self, database: str, sql: str, *, tuples_only: bool = False) -> tuple[int, bytes]:
        """Execute ``sql`` against ``database`` on this server.

        Raises:
            NotImplementedError: Always; service classes override it.
        """
        raise NotImplementedError

    @staticmethod
    def _as_statements(setup_sql: str | Path | Sequence[str | Path] | None) -> tuple[str | Path, ...]:
        """Normalize ``setup_sql`` into a tuple of statements and paths.

        Returns:
            The statements and paths in order.
        """
        if setup_sql is None:
            return ()
        if isinstance(setup_sql, (str, Path)):
            return (setup_sql,)
        return tuple(setup_sql)


class S3ServiceSupport:
    """Endpoint URL, client configuration, and bucket creation helpers shared by S3-compatible service dataclasses.

    Subclasses are dataclasses with ``endpoint``, ``access_key``, ``secret_key``, and ``secure`` fields.
    """

    endpoint: str
    access_key: str
    secret_key: str
    secure: bool

    @property
    def endpoint_url(self) -> str:
        """S3 endpoint URL, ``https`` when ``secure`` is set.

        Returns:
            Formatted ``http://`` or ``https://`` endpoint URL.
        """
        scheme = "https" if self.secure else "http"
        return f"{scheme}://{self.endpoint}"

    @property
    def fsspec_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for constructing an ``fsspec`` / ``s3fs`` filesystem against this service.

        Returns:
            Dictionary of ``fsspec`` / ``s3fs`` client keyword arguments.
        """
        endpoint_url = self.endpoint_url
        return {
            "endpoint_url": endpoint_url,
            "key": self.access_key,
            "secret": self.secret_key,
            "use_ssl": self.secure,
            "client_kwargs": {"endpoint_url": endpoint_url, "verify": False},
            "config_kwargs": {"s3": {"addressing_style": "path"}},
        }

    @property
    def obstore_kwargs(self) -> dict[str, Any]:
        """Keyword arguments for constructing an ``obstore`` S3 store against this service.

        Returns:
            Dictionary of ``obstore`` S3 store keyword arguments.
        """
        return {
            "aws_endpoint": self.endpoint_url,
            "aws_access_key_id": self.access_key,
            "aws_secret_access_key": self.secret_key,
            "aws_virtual_hosted_style_request": False,
            "client_options": {"allow_http": not self.secure},
        }

    def ensure_bucket(self, bucket_name: str) -> None:
        """Create ``bucket_name`` unless it already exists.

        Args:
            bucket_name: Bucket to create.
        """
        create_s3_bucket(self.endpoint_url, bucket_name, access_key=self.access_key, secret_key=self.secret_key)


def exec_output_to_bytes(output: bytes | str | Iterator[bytes] | None) -> bytes:
    """Normalize Docker ``exec_run`` output payloads into ``bytes``."""
    if output is None:
        return b""
    if isinstance(output, bytes):
        return output
    if isinstance(output, str):
        return output.encode()
    return b"".join(output)


def unverified_ssl_context() -> ssl.SSLContext:
    """Return a cached TLS context that skips certificate and hostname verification."""
    context = _UNVERIFIED_SSL_CONTEXT
    if context is None:
        context = _build_unverified_ssl_context()
        globals()["_UNVERIFIED_SSL_CONTEXT"] = context
    return context


def build_service_url(
    scheme: str,
    host: str,
    port: int | None,
    *,
    user: str | None = None,
    password: str | None = None,
    path: str | None = None,
    query: Mapping[str, str] | None = None,
) -> str:
    """Build a percent-encoded service URL with IPv6 host bracketing and optional credentials.

    Omits ``:password`` when ``password`` is empty or ``None``. When ``user`` is empty or ``None`` and ``password``
    is provided, emits ``:<password>@`` for password-only protocols such as Redis.

    Args:
        scheme: URL scheme without ``://`` (for example ``"postgresql"``, ``"redis"``, or ``"http"``).
        host: Hostname or IPv4/IPv6 address.
        port: Optional TCP port number.
        user: Optional username to percent-encode.
        password: Optional password to percent-encode.
        path: Optional path or database name appended after ``/``.
        query: Optional query string parameter mapping.

    Returns:
        Formatted service URL string.
    """
    formatted_host = f"[{host}]" if ":" in host and not (host.startswith("[") and host.endswith("]")) else host
    if user:
        encoded_user = quote(user, safe="")
        auth = f"{encoded_user}:{quote(password, safe='')}@" if password else f"{encoded_user}@"
    elif password:
        auth = f":{quote(password, safe='')}@"
    else:
        auth = ""
    port_part = f":{port}" if port is not None else ""
    path_part = f"/{quote(path.lstrip('/'), safe='/')}" if path else ""
    query_part = f"?{urlencode(query, quote_via=quote)}" if query else ""
    return f"{scheme}://{auth}{formatted_host}{port_part}{path_part}{query_part}"


def is_fixture_registered(request: pytest.FixtureRequest, name: str) -> bool:
    """Return whether pytest has registered a fixture named ``name`` for the current node."""
    return bool(request.session._fixturemanager.getfixturedefs(name, request.node))


def has_external_fixture_override(request: pytest.FixtureRequest, name: str) -> bool:
    """Return whether ``name`` is overridden by a fixture defined outside ``pytest_databases``.

    Args:
        request: Active pytest fixture request.
        name: Fixture name to inspect.

    Returns:
        ``True`` when the active fixture definition for ``name`` lives outside ``pytest_databases.``.
    """
    fixturedefs = request._fixturemanager.getfixturedefs(name, request._pyfuncitem)
    return bool(fixturedefs and not fixturedefs[-1].func.__module__.startswith("pytest_databases."))


def first_registered_fixture(request: pytest.FixtureRequest, candidates: Sequence[str]) -> str | None:
    """Return the first fixture name in ``candidates`` registered for the current node.

    Args:
        request: Active pytest fixture request.
        candidates: Ordered fixture names to check.

    Returns:
        The first registered fixture name, or ``None`` when none are registered.
    """
    for name in candidates:
        if is_fixture_registered(request, name):
            return name
    return None


def simple_string_hash(string_to_hash: str) -> str:
    """Generate a deterministic 12-character SHA-256 hex digest prefix."""
    return hashlib.sha256(string_to_hash.encode("utf-8")).hexdigest()[:12]


def get_xdist_worker_id() -> str | None:
    """Return the active ``pytest-xdist`` worker identifier, if any."""
    return os.getenv("PYTEST_XDIST_WORKER")


def get_xdist_worker_num() -> int | None:
    """Return the numeric ``pytest-xdist`` worker index, or ``None`` on master."""
    worker_id = get_xdist_worker_id()
    if worker_id is None or worker_id == "master":
        return None
    return int(worker_id.replace("gw", ""))


def get_xdist_worker_count() -> int:
    """Return the configured ``pytest-xdist`` worker count."""
    return int(os.getenv("PYTEST_XDIST_WORKER_COUNT", "0"))


def get_cpu_architecture() -> Literal["x86_64", "arm", "unknown"]:
    """Detect whether the host CPU architecture is ``x86_64``, ``arm``, or ``unknown``."""
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        return "x86_64"
    if machine.startswith(("arm", "aarch")):
        return "arm"
    return "unknown"


def tcp_port_open(host: str, port: int, timeout: float = 2.0) -> bool:
    """Return whether a TCP connection to ``host:port`` can be opened from the test process.

    Readiness checks that run inside the container do not prove that the published host port is forwarded yet
    (rootless Podman, gvproxy, or Docker Desktop), so callers combine them with this probe.

    Args:
        host: Host name or IP address to connect to.
        port: TCP port to connect to.
        timeout: Connection timeout in seconds.

    Returns:
        True when the connection succeeds, otherwise False.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_get_ok(url: str, *, timeout: float = 2.0, ssl_context: ssl.SSLContext | None = None) -> bool:
    """Return whether an HTTP ``GET`` of ``url`` answers with status 200.

    Connection errors, timeouts, HTTP error statuses, and malformed responses count as not ready. HTTP error
    responses are closed so probes that run in a loop do not leak sockets.

    Args:
        url: URL to request.
        timeout: Socket timeout in seconds.
        ssl_context: Optional TLS context for ``https://`` requests.

    Returns:
        True when the response status is 200, otherwise False.
    """
    return _http_get(url, timeout=timeout, ssl_context=ssl_context) is not None


def http_get_json(url: str, *, timeout: float = 2.0) -> Any | None:
    """Return the decoded JSON body of an HTTP ``GET`` of ``url`` that answers with status 200.

    Args:
        url: URL to request.
        timeout: Socket timeout in seconds.

    Returns:
        The decoded JSON document, or None when the request fails, the status is not 200, or the body is not JSON.
    """
    body = _http_get(url, timeout=timeout)
    if body is None:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def resolve_legacy_platform(request: pytest.FixtureRequest, replacement: str | None, default: str | None) -> str | None:
    """Return a user override of the bare ``platform`` fixture, or ``default``.

    Up to v0.19.0 the MySQL, Dolt, and BigQuery services requested a fixture named ``platform``. The
    ``<backend>_platform`` fixtures replace it, and this function keeps a ``platform`` override defined
    outside ``pytest_databases`` (for example in a ``conftest.py``) working until v1.0.0. When such an
    override is visible from the requesting test, it emits one ``DeprecationWarning`` and returns the
    override's value.

    Args:
        request: The ``request`` of the fixture that used to depend on ``platform``.
        replacement: Fixture to override instead, or None when the image is multi-arch and needs no platform.
        default: Value to return when ``platform`` is not overridden.

    Returns:
        The overriding ``platform`` value, or ``default``.
    """
    if not has_external_fixture_override(request, "platform"):
        return default
    guidance = (
        f"Override '{replacement}' instead."
        if replacement is not None
        else "The image is multi-arch, so remove the override; it is ignored from v1.0.0."
    )
    warnings.warn(
        f"Overriding the 'platform' fixture is deprecated in v0.20.0 and will be removed in v1.0.0. {guidance}",
        DeprecationWarning,
        stacklevel=2,
    )
    return request.getfixturevalue("platform")


def send_http_request(
    url_or_request: str | urllib.request.Request,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """Send an HTTP or HTTPS request bypassing environment proxies.

    When ``url_or_request`` is a :class:`urllib.request.Request`, the instance is opened directly without
    modifying its headers, body, or method so pre-signed AWS SigV4 and Azure SharedKey signatures stay intact.
    HTTP error responses are read and closed deterministically instead of raising :class:`urllib.error.HTTPError`.

    Args:
        url_or_request: Target ``http://`` or ``https://`` URL string or pre-built ``Request``.
        method: HTTP method when ``url_or_request`` is a URL string.
        data: Request body when ``url_or_request`` is a URL string.
        headers: Request headers when ``url_or_request`` is a URL string.
        timeout: Socket timeout in seconds.
        ssl_context: Optional TLS context for ``https://`` requests.

    Returns:
        Tuple of ``(status, headers, body)``.

    Raises:
        ValueError: If the target URL does not start with ``http://`` or ``https://``, or if ``data`` or
            ``headers`` are passed alongside a pre-built ``Request`` object.
    """
    target_url = url_or_request.full_url if isinstance(url_or_request, urllib.request.Request) else url_or_request
    if urlsplit(target_url).scheme.lower() not in {"http", "https"}:
        msg = f"Only http:// and https:// URLs can be requested, got {target_url!r}"
        raise ValueError(msg)
    if isinstance(url_or_request, urllib.request.Request):
        if data is not None or headers is not None:
            msg = "Cannot pass 'data' or 'headers' when 'url_or_request' is already a Request instance."
            raise ValueError(msg)
        request = url_or_request
    else:
        request = urllib.request.Request(url_or_request, data=data, method=method, headers=dict(headers or {}))

    if ssl_context is None:
        opener = _DIRECT_OPENER
    elif ssl_context is unverified_ssl_context():
        opener = _get_direct_unverified_opener()
    else:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ssl_context),
        )
    try:
        with opener.open(request, timeout=timeout) as response:
            resp_headers = dict(response.headers.items()) if response.headers is not None else {}
            return int(response.status), resp_headers, response.read()
    except urllib.error.HTTPError as exc:
        try:
            err_headers = dict(exc.headers.items()) if exc.headers is not None else {}
            return int(exc.code), err_headers, exc.read()
        finally:
            exc.close()


def http_request(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[int, bytes]:
    """Send an HTTP request to a container endpoint and return its status and body.

    Like the probes, the request bypasses ``HTTP_PROXY`` / ``HTTPS_PROXY``. HTTP error statuses are returned instead of
    raised, and their response is closed after the body is read.

    Args:
        url: ``http://`` or ``https://`` URL to request.
        method: HTTP method.
        data: Request body, or None to send no body.
        headers: Request headers.
        timeout: Socket timeout in seconds.
        ssl_context: Optional TLS context for ``https://`` requests.

    Returns:
        Tuple of ``(status, body)``.

    Raises:
        ValueError: If ``url`` is not an ``http://`` or ``https://`` URL.
    """
    status, _resp_headers, body = send_http_request(
        url,
        method=method,
        data=data,
        headers=headers,
        timeout=timeout,
        ssl_context=ssl_context,
    )
    return status, body


@contextlib.contextmanager
def start_loopback_http_proxy(
    server: http.server.HTTPServer,
    *,
    join_timeout: float = 5.0,
) -> Generator[tuple[str, int], None, None]:
    """Run ``server`` in a daemon thread on loopback and tear it down on context exit.

    Args:
        server: Pre-bound :class:`http.server.HTTPServer` instance.
        join_timeout: Seconds to wait for the server thread to join after shutdown.

    Yields:
        Tuple of ``("127.0.0.1", port)`` for the bound server socket.
    """
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "127.0.0.1", int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=join_timeout)


def raise_for_http_status(
    url: str,
    status: int,
    body: bytes,
    *,
    headers: Mapping[str, str] | None = None,
    ok_statuses: Collection[int] = (),
    require_2xx: bool = False,
) -> None:
    """Raise :class:`urllib.error.HTTPError` when ``status`` is not accepted.

    Args:
        url: Request URL associated with the response.
        status: HTTP status code returned by the server.
        body: Raw response body bytes attached to the raised ``HTTPError``.
        headers: Optional response headers attached to the raised ``HTTPError``.
        ok_statuses: Additional status codes treated as successful.
        require_2xx: When ``True``, accept only ``200..299`` (plus ``ok_statuses``) instead of any ``< 400`` status.

    Raises:
        urllib.error.HTTPError: If ``status`` is outside the accepted range and not in ``ok_statuses``.
    """
    is_ok = (200 <= status < 300) if require_2xx else (status < 400)
    if is_ok or status in ok_statuses:
        return
    msg_headers = email.message.Message()
    if headers is not None:
        for key, value in headers.items():
            msg_headers[key] = value
    raise urllib.error.HTTPError(url, status, f"HTTP {status}", msg_headers, io.BytesIO(body))


def read_http_handler_body(headers: _HeaderGetter, rfile: _BinaryReader) -> bytes:
    """Read an HTTP/1.x request body from ``rfile`` honoring ``Transfer-Encoding: chunked`` and ``Content-Length``.

    Args:
        headers: Request header mapping from ``BaseHTTPRequestHandler``.
        rfile: Readable binary request body stream.

    Returns:
        Decoded request body bytes.

    Raises:
        ValueError: If ``Content-Length`` is malformed/negative or chunked framing is invalid.
    """
    raw_transfer = headers.get("Transfer-Encoding")
    transfer_encoding = str(raw_transfer) if raw_transfer is not None else ""
    if "chunked" in transfer_encoding.lower():
        return _read_chunked_body(rfile)
    raw_length = headers.get("Content-Length")
    if raw_length is None:
        return b""
    length_str = str(raw_length).strip()
    if not length_str:
        return b""
    content_length = int(length_str)
    if content_length < 0:
        msg = f"Negative Content-Length: {content_length}"
        raise ValueError(msg)
    return rfile.read(content_length) if content_length > 0 else b""


def env_port(var_name: str) -> int | None:
    """Return an integer TCP port from environment variable ``var_name`` when set and non-empty.

    Args:
        var_name: Environment variable name to inspect.

    Returns:
        Parsed integer port, or ``None`` when unset or empty.

    Raises:
        ValueError: If the environment variable is non-integer or outside ``1..65535``.
    """
    raw_value = os.environ.get(var_name)
    value = raw_value.strip() if raw_value is not None else ""
    if not value:
        return None
    port = int(value)
    if port < 1 or port > 65535:
        msg = f"{var_name} must be between 1 and 65535, got {port}."
        raise ValueError(msg)
    return port


def env_positive_int(env_var: str, default: int) -> int:
    """Return a positive integer from ``env_var``, or ``default`` when unset or empty.

    Args:
        env_var: Environment variable name to inspect.
        default: Value returned when ``env_var`` is unset or whitespace-only.

    Returns:
        Parsed positive integer, or ``default``.

    Raises:
        ValueError: If the environment variable value is not an integer or is ``<= 0``.
    """
    raw_value = os.environ.get(env_var)
    value = raw_value.strip() if raw_value is not None else ""
    if not value:
        return default
    parsed = int(value)
    if parsed <= 0:
        msg = f"{env_var} must be a positive integer, got {parsed}."
        raise ValueError(msg)
    return parsed


def env_str(env_var: str, default: str | None = None) -> str | None:
    """Return a stripped string from ``env_var``, or ``default`` when unset or empty.

    Args:
        env_var: Environment variable name to inspect.
        default: Value returned when ``env_var`` is unset or whitespace-only.

    Returns:
        Stripped environment value, or ``default``.
    """
    raw_value = os.environ.get(env_var)
    value = raw_value.strip() if raw_value is not None else ""
    return value or default


def env_command(env_var: str) -> list[str] | None:
    """Parse a shell-quoted command string from ``env_var`` via :func:`shlex.split`.

    Args:
        env_var: Environment variable name to inspect.

    Returns:
        Split command argument list, or ``None`` when ``env_var`` is unset or whitespace-only.
    """
    raw_value = os.environ.get(env_var)
    value = raw_value.strip() if raw_value is not None else ""
    if not value:
        return None
    return shlex.split(value)


def normalize_command(command: str | Sequence[str] | None) -> str | list[str] | None:
    """Normalize a command string or sequence into ``str | list[str] | None``.

    Args:
        command: Command string, argument sequence, or ``None``.

    Returns:
        ``None``, the original ``str``, or a ``list`` copy of ``command``.
    """
    if command is None or isinstance(command, str):
        return command
    return list(command)


def container_file_lock(
    container: object,
    lock_name: str,
    *,
    lock_dir: Path | str | None = None,
    timeout: float = 180.0,
) -> contextlib.AbstractContextManager[object]:
    """Return a cross-process file lock scoped to ``container`` and ``lock_name``.

    When ``container`` (or ``container.id``) is not a non-empty string, returns :func:`contextlib.nullcontext`
    without creating lock files on disk. Optional ``"{container_id}"`` and ``"{container_id_short}"``
    placeholders inside ``lock_name`` expand to the stripped container ID and its 12-character prefix.

    Args:
        container: Container handle exposing an ``id`` attribute, or a container identifier string.
        lock_name: Lock filename or template supporting ``{container_id}`` and ``{container_id_short}``.
        lock_dir: Optional directory for the lock file; non-``(str, Path)`` values fall back to
            ``tempfile.gettempdir()``.
        timeout: Maximum seconds to wait for the lock.

    Returns:
        A :class:`filelock.FileLock` context manager or :func:`contextlib.nullcontext`.
    """
    raw_id = container if isinstance(container, str) else getattr(container, "id", None)
    if not isinstance(raw_id, str) or not raw_id.strip():
        return contextlib.nullcontext()
    container_id = raw_id.strip()
    resolved_name = lock_name.replace("{container_id}", container_id).replace("{container_id_short}", container_id[:12])
    base_dir = Path(lock_dir) if isinstance(lock_dir, (str, Path)) else Path(tempfile.gettempdir())
    base_dir.mkdir(parents=True, exist_ok=True)
    return filelock.FileLock(str(base_dir / resolved_name), timeout=timeout)


def read_init_scripts(scripts: str | Path | Sequence[str | Path] | None) -> tuple[str, ...]:
    """Normalize initialization SQL/JS statements and script file paths into non-empty UTF-8 strings.

    ``Path`` entries are read from disk as UTF-8 text; ``str`` entries are treated as literal script
    statements so multiline SQL or JS text never collides with filesystem lookups.

    Args:
        scripts: Single statement string, ``Path`` to a script file, sequence of strings/paths, or ``None``.

    Returns:
        Ordered tuple of non-empty script strings.
    """
    if scripts is None:
        return ()
    items: Sequence[str | Path] = (scripts,) if isinstance(scripts, (str, Path)) else scripts
    resolved: list[str] = []
    for item in items:
        content = item.read_text(encoding="utf-8") if isinstance(item, Path) else item
        if content.strip():
            resolved.append(content)
    return tuple(resolved)


def run_container_init_once(
    container: object,
    scope: str,
    fingerprint: str,
    action: Callable[[], None],
    *,
    timeout: float = 180.0,
    lock_dir: Path | str | None = None,
) -> bool:
    """Execute ``action`` at most once per ``(container.id, scope, fingerprint)`` across workers.

    When ``container.id`` is not a non-empty string (for example on lightweight unit-test doubles),
    ``action`` runs directly without creating lock or marker files on disk.

    Args:
        container: Container handle exposing an ``id`` attribute, or an external endpoint identifier string.
        scope: Logical resource scope inside the container (such as ``"mysql:db_0"`` or ``"sybase:mda"``).
        fingerprint: Digest or key distinguishing distinct initialization payloads on the same scope.
        action: Callback performing the initialization work; exceptions propagate without writing the marker.
        timeout: Maximum seconds to wait for the cross-worker file lock.
        lock_dir: Optional directory for lock and completion marker files.

    Returns:
        ``True`` when ``action`` executed in this call, ``False`` when a prior caller already completed it.
    """
    container_id = container if isinstance(container, str) else getattr(container, "id", None)
    if not isinstance(container_id, str) or not container_id:
        action()
        return True
    key = simple_string_hash(f"{container_id}:{scope}:{fingerprint}")
    base_dir = Path(lock_dir) if isinstance(lock_dir, (str, Path)) else Path(tempfile.gettempdir())
    base_dir.mkdir(parents=True, exist_ok=True)
    done_path = base_dir / f"pytest-databases-init-{key}.done"
    if done_path.exists():
        return False
    lock_path = base_dir / f"pytest-databases-init-{key}.lock"
    with filelock.FileLock(str(lock_path), timeout=timeout):
        if done_path.exists():
            return False
        action()
        done_path.write_text("ok\n", encoding="utf-8")
        return True


def run_container_init_scripts(
    container: object,
    scope: str,
    scripts: str | Path | Sequence[str | Path] | None,
    execute: Callable[[str], tuple[int, bytes]],
    *,
    error_prefix: str,
    separator: str = "\n;\n",
    fingerprint_fn: Callable[[Sequence[str]], str] | None = None,
    lock_dir: Path | str | None = None,
    timeout: float = 180.0,
) -> bool:
    """Execute initialization scripts at most once per ``(container.id, scope, fingerprint)``.

    Args:
        container: Container handle exposing an ``id`` attribute, or an external endpoint identifier string.
        scope: Logical resource scope inside the container.
        scripts: Single statement string, script file ``Path``, sequence of strings/paths, or ``None``.
        execute: Callback executing one statement and returning ``(exit_code, output)``.
        error_prefix: Prefix included in the ``RuntimeError`` message when a statement exits non-zero.
        separator: Delimiter used when joining statements for the default fingerprint.
        fingerprint_fn: Optional custom function computing a digest from the normalized statements.
        lock_dir: Optional directory for lock and completion marker files.
        timeout: Maximum seconds to wait for the cross-worker file lock.

    Returns:
        ``True`` when scripts executed during this call, ``False`` when ``scripts`` is empty or already applied.

    Raises:
        RuntimeError: If ``execute`` returns a non-zero exit code for any statement.
    """
    statements = read_init_scripts(scripts)
    if not statements:
        return False
    fingerprint = (
        fingerprint_fn(statements) if fingerprint_fn is not None else simple_string_hash(separator.join(statements))
    )

    def _run() -> None:
        for statement in statements:
            code, output = execute(statement)
            if code != 0:
                detail = output.decode("utf-8", errors="replace").strip()
                msg = f"{error_prefix} (exit {code}): {detail}"
                raise RuntimeError(msg)

    return run_container_init_once(container, scope, fingerprint, _run, timeout=timeout, lock_dir=lock_dir)


def derive_signing_key(secret_key: str, *, date_stamp: str, region: str, service: str) -> bytes:
    """Derive an AWS Signature Version 4 signing key.

    Args:
        secret_key: Secret access key.
        date_stamp: Request date as ``YYYYMMDD``.
        region: Signing region.
        service: Signing service name.

    Returns:
        The derived signing key.
    """
    key_date = hmac.new(f"AWS4{secret_key}".encode(), date_stamp.encode(), hashlib.sha256).digest()
    key_region = hmac.new(key_date, region.encode(), hashlib.sha256).digest()
    key_service = hmac.new(key_region, service.encode(), hashlib.sha256).digest()
    return hmac.new(key_service, b"aws4_request", hashlib.sha256).digest()


def build_bucket_request(
    method: str,
    endpoint_url: str,
    bucket_name: str,
    *,
    access_key: str,
    secret_key: str,
    region: str = DEFAULT_REGION,
    timestamp: datetime | None = None,
) -> Request:
    """Build a SigV4-signed path-style bucket request with an empty body.

    Args:
        method: HTTP method, such as ``PUT`` to create the bucket or ``HEAD`` to check that it exists.
        endpoint_url: ``http`` or ``https`` endpoint of the S3 service. A path, such as ``/cdn-cgi/local/r2/s3``,
            is kept as the prefix of the bucket path.
        bucket_name: Target bucket.
        access_key: Access key ID.
        secret_key: Secret access key.
        region: Signing region.
        timestamp: Signing time; defaults to the current UTC time.

    Returns:
        The signed request.

    Raises:
        ValueError: If ``endpoint_url`` is not an absolute ``http`` or ``https`` URL.
    """
    parsed = urlsplit(endpoint_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        msg = f"S3 endpoint_url must be a valid http(s) URL, got {endpoint_url!r}"
        raise ValueError(msg)

    signed_at = (timestamp or datetime.now(UTC)).astimezone(UTC)
    amz_date = signed_at.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = signed_at.strftime("%Y%m%d")
    canonical_uri = f"{parsed.path.rstrip('/')}/{bucket_name}"
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    canonical_headers = f"host:{parsed.netloc}\nx-amz-content-sha256:{EMPTY_PAYLOAD_SHA256}\nx-amz-date:{amz_date}\n"
    canonical_request = f"{method}\n{canonical_uri}\n\n{canonical_headers}\n{SIGNED_HEADERS}\n{EMPTY_PAYLOAD_SHA256}"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n{hashlib.sha256(canonical_request.encode()).hexdigest()}"
    )
    signing_key = derive_signing_key(secret_key, date_stamp=date_stamp, region=region, service="s3")
    signature = hmac.new(signing_key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    headers = {
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={SIGNED_HEADERS}, Signature={signature}"
        ),
        "Content-Length": "0",
        "x-amz-content-sha256": EMPTY_PAYLOAD_SHA256,
        "x-amz-date": amz_date,
    }
    return Request(f"{parsed.scheme}://{parsed.netloc}{canonical_uri}", data=None, method=method, headers=headers)


def create_s3_bucket(
    endpoint_url: str,
    bucket_name: str,
    *,
    access_key: str,
    secret_key: str,
    region: str = DEFAULT_REGION,
    timeout: float = 10.0,
    ssl_context: ssl.SSLContext | None = None,
) -> bool:
    """Create a bucket idempotently with a SigV4-signed HTTP ``PUT`` bypassing proxies.

    An existing bucket returns ``False`` instead of raising an error. Transient HTTP ``503`` responses
    (such as RustFS waiting for storage quorum) are retried until ``timeout`` elapses. ``https`` endpoints
    default to an unverified TLS context when ``ssl_context`` is ``None`` because targets are typically local
    emulators with self-signed certificates.

    Args:
        endpoint_url: ``http`` or ``https`` endpoint of the S3 service.
        bucket_name: Bucket to create.
        access_key: Access key ID.
        secret_key: Secret access key.
        region: Signing region.
        timeout: Socket and retry deadline timeout in seconds.
        ssl_context: Optional TLS context for ``https`` endpoints.

    Returns:
        ``True`` when the bucket is newly created (HTTP ``200`` or ``204``), and ``False`` when it already
        exists (HTTP ``409`` carrying ``BucketAlreadyOwnedByYou`` or ``BucketAlreadyExists``).

    Raises:
        RuntimeError: If the service rejects the request or cannot be reached.
    """
    request = build_bucket_request(
        "PUT", endpoint_url, bucket_name, access_key=access_key, secret_key=secret_key, region=region
    )
    context = (
        ssl_context
        if ssl_context is not None
        else (unverified_ssl_context() if urlsplit(request.full_url).scheme.lower() == "https" else None)
    )
    deadline = time.monotonic() + timeout
    attempt_timeout = timeout
    while True:
        try:
            status, _headers, raw_body = send_http_request(request, timeout=attempt_timeout, ssl_context=context)
        except (OSError, http.client.HTTPException) as exc:
            msg = f"Failed to create bucket {bucket_name!r} on {endpoint_url}: {exc}"
            raise RuntimeError(msg) from exc
        if status in {200, 204}:
            return True
        body = raw_body.decode("utf-8", errors="replace")
        if status == 409 and any(code in body for code in BUCKET_EXISTS_CODES):
            return False
        if status == _RETRYABLE_HTTP_STATUS:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(_RETRY_INTERVAL_SECONDS, remaining))
                attempt_timeout = max(0.05, deadline - time.monotonic())
                request = build_bucket_request(
                    "PUT", endpoint_url, bucket_name, access_key=access_key, secret_key=secret_key, region=region
                )
                continue
        msg = f"Failed to create bucket {bucket_name!r}: HTTP {status}" + (f" - {body}" if body else "")
        raise RuntimeError(msg)


def validate_identifier(identifier: str) -> str:
    """Return ``identifier`` if it is a plain PostgreSQL identifier of at most 63 characters.

    Returns:
        The unchanged identifier.

    Raises:
        ValueError: If the identifier contains anything other than letters, digits, ``_``, or ``$``.
    """
    if len(identifier) > MAX_IDENTIFIER_LENGTH or IDENTIFIER_PATTERN.fullmatch(identifier) is None:
        msg = f"Invalid PostgreSQL database identifier: {identifier!r}"
        raise ValueError(msg)
    return identifier


def make_connection_string(host: str, port: int, user: str, password: str, database: str) -> str:
    """Format a libpq keyword/value connection string.

    Values containing whitespace, quotes, or backslashes are single-quoted and escaped; empty values are omitted.

    Returns:
        The connection string.
    """
    pairs = (("dbname", database), ("user", user), ("host", host), ("port", str(port)), ("password", password))
    return " ".join(f"{key}={_quote_libpq_value(value)}" for key, value in pairs if value)


def compute_fingerprint(*sources: str | bytes | Path) -> str:
    """Compute a 12-character SHA-256 digest of strings, bytes, files, or directories.

    A ``str`` naming an existing path is hashed as that path; any other ``str`` is hashed as text.

    Returns:
        The lowercase hex digest.
    """
    hasher = hashlib.sha256()
    for source in sources:
        if isinstance(source, bytes):
            hasher.update(b"bytes:")
            hasher.update(source)
            continue
        path = _resolve_existing_path(source)
        if path is not None:
            _hash_path(hasher, path)
        elif isinstance(source, Path):
            hasher.update(b"path:")
            hasher.update(str(source).encode())
        else:
            hasher.update(b"str:")
            hasher.update(source.encode())
    return hasher.hexdigest()[:12]


def split_template_setup(
    setup: Callable[[Any], object] | str | Path | Sequence[str | Path] | None,
) -> tuple[Callable[[Any], object] | None, str | Path | Sequence[str | Path] | None]:
    """Split a fixture-style template setup into ``(setup_fn, setup_sql)``.

    Returns:
        The callable (or None) and the SQL statements or paths (or None).
    """
    if callable(setup):
        return setup, None
    return None, setup


def resolve_template_name(
    template_name: str = DEFAULT_TEMPLATE_NAME,
    *,
    setup_sql: Sequence[str | Path] = (),
    init_sql: Sequence[str | Path] = (),
    fingerprint_sources: Sequence[str | bytes | Path] = (),
) -> str:
    """Return ``template_name`` with a digest of the init SQL, setup SQL, and fingerprint sources appended.

    Returns:
        The validated template name.
    """
    sources: list[str | bytes | Path] = []
    for statement in init_sql:
        sources.extend((b"init:", statement if isinstance(statement, Path) else statement.encode()))
    sources.extend(statement if isinstance(statement, Path) else statement.encode() for statement in setup_sql)
    sources.extend(fingerprint_sources)
    if not sources:
        return validate_identifier(template_name)
    return validate_identifier(f"{template_name}_{compute_fingerprint(*sources)}")


def drop_database(run_sql: SQLRunner, database: str) -> None:
    """Terminate backends connected to ``database`` and drop it if it exists.

    Raises:
        RuntimeError: If ``DROP DATABASE`` fails.
    """
    name = validate_identifier(database)
    _terminate_backends(run_sql, name)
    _require_success(run_sql("postgres", f'DROP DATABASE IF EXISTS "{name}";'), f"Failed to drop database {name!r}")


def clone_database(run_sql: SQLRunner, *, source: str, target: str) -> str:
    """Create ``target`` with ``CREATE DATABASE ... TEMPLATE source`` after disconnecting ``source`` sessions.

    Returns:
        The target database name.

    Raises:
        RuntimeError: If ``CREATE DATABASE`` fails.
    """
    source_name = validate_identifier(source)
    target_name = validate_identifier(target)
    _terminate_backends(run_sql, source_name)
    _require_success(
        run_sql("postgres", f'CREATE DATABASE "{target_name}" TEMPLATE "{source_name}";'),
        f"Failed to clone template database {source_name!r} to {target_name!r}",
    )
    return target_name


def create_database_from_template(run_sql: SQLRunner, *, template: str, target: str) -> str:
    """Drop ``target`` if present, recreate it from ``template``, and verify it accepts connections.

    ``CREATE DATABASE`` cannot run inside a transaction block, so it is sent on its own. The clone gets
    ``datallowconn = true`` by default even though the template has connections disabled.

    Returns:
        The target database name.

    Raises:
        RuntimeError: If the clone or the verification query fails.
    """
    template_name = validate_identifier(template)
    target_name = validate_identifier(target)
    drop_database(run_sql, target_name)
    _require_success(
        run_sql("postgres", f'CREATE DATABASE "{target_name}" TEMPLATE "{template_name}";'),
        f"Failed to clone template database {template_name!r} into {target_name!r}",
    )
    exit_code, output = run_sql(target_name, "SELECT 1", tuples_only=True)
    if exit_code != 0 or _last_output_line(output) != b"1":
        msg = f"Verification SELECT against {target_name!r} failed: {output.decode(errors='replace').strip()}"
        raise RuntimeError(msg)
    return target_name


def ensure_template(
    run_sql: SQLRunner,
    *,
    template_name: str = DEFAULT_TEMPLATE_NAME,
    setup_sql: Sequence[str | Path] = (),
    init_sql: Sequence[str | Path] = (),
    setup_fn: Callable[[str], object] | None = None,
    fingerprint_sources: Sequence[str | bytes | Path] = (),
    lock_dir: Path | str | None = None,
    lock_timeout: float = 180.0,
    lock_scope: str = "",
) -> str:
    """Build a template database once and return its name.

    The template is built in ``<name>_staging`` (``init_sql``, then ``setup_sql``, then ``setup_fn(staging_name)``),
    marked ``is_template = true allow_connections = false``, and renamed. An existing template with the same name is
    reused; the double-checked file lock makes concurrent callers build it only once.

    Returns:
        The template database name.

    Raises:
        RuntimeError: If a setup statement or a DDL step fails.
    """
    name = resolve_template_name(
        template_name,
        setup_sql=setup_sql,
        init_sql=init_sql,
        fingerprint_sources=fingerprint_sources,
    )
    staging = _staging_database_name(name)
    if _template_exists(run_sql, name):
        return name
    lock_base = Path(lock_dir) if lock_dir is not None else Path(tempfile.gettempdir())
    lock_base.mkdir(parents=True, exist_ok=True)
    scope = _LOCK_SCOPE_UNSAFE.sub("_", lock_scope).strip("_")
    lock_path = lock_base / f"pytest_databases_tpl_{scope + '_' if scope else ''}{name}.lock"
    with filelock.FileLock(str(lock_path), timeout=lock_timeout):
        if _template_exists(run_sql, name):
            return name
        _clear_template_flag(run_sql, staging)
        drop_database(run_sql, staging)
        _require_success(
            run_sql("postgres", f'CREATE DATABASE "{staging}";'), f"Failed to create staging database {staging!r}"
        )
        try:
            _build_template(
                run_sql,
                staging=staging,
                name=name,
                init_sql=init_sql,
                setup_sql=setup_sql,
                setup_fn=setup_fn,
            )
        except BaseException:
            _drop_staging(run_sql, staging)
            raise
    return name


def sweep_databases(run_sql: SQLRunner, *, prefix: str, exclude: Collection[str] = ()) -> list[str]:
    """Drop non-template databases whose names start with ``prefix``.

    ``_`` in the prefix is matched literally, and ``*_staging`` databases and names in ``exclude`` are kept.

    Returns:
        The dropped database names.

    Raises:
        RuntimeError: If listing the databases fails.
    """
    safe_prefix = validate_identifier(prefix)
    query = (
        "SELECT datname FROM pg_database "
        f"WHERE datname LIKE '{_escape_like(safe_prefix)}%' ESCAPE '\\' "
        f"AND datname NOT LIKE '%{_escape_like(STAGING_SUFFIX)}' ESCAPE '\\' "
        "AND datistemplate = false ORDER BY datname;"
    )
    exit_code, output = run_sql("postgres", query, tuples_only=True)
    _require_success((exit_code, output), f"Failed to list databases matching {safe_prefix!r}")
    dropped: list[str] = []
    for name in _decode_names(output.splitlines()):
        if name in exclude:
            continue
        drop_database(run_sql, name)
        dropped.append(name)
    return dropped


def _build_unverified_ssl_context() -> ssl.SSLContext:
    """Create a TLS context that skips certificate and hostname verification."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _get_direct_unverified_opener() -> urllib.request.OpenerDirector:
    """Return a cached proxy-bypassing opener using the shared unverified TLS context."""
    opener = _DIRECT_UNVERIFIED_OPENER
    if opener is None:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=unverified_ssl_context()),
        )
        globals()["_DIRECT_UNVERIFIED_OPENER"] = opener
    return opener


def _http_get(url: str, *, timeout: float, ssl_context: ssl.SSLContext | None = None) -> bytes | None:
    """Return the body of an HTTP ``GET`` of ``url`` when it answers with status 200, otherwise None.

    Raises:
        ValueError: If ``url`` is not an ``http://`` or ``https://`` URL.
    """
    try:
        status, body = http_request(url, timeout=timeout, ssl_context=ssl_context)
    except (OSError, http.client.HTTPException):
        return None
    return body if status == 200 else None


def _staging_database_name(name: str) -> str:
    """Derive a valid PostgreSQL staging database identifier within the 63-character limit."""
    candidate = f"{name}{STAGING_SUFFIX}"
    if len(candidate) <= MAX_IDENTIFIER_LENGTH:
        return validate_identifier(candidate)
    suffix = f"_{simple_string_hash(name)}{STAGING_SUFFIX}"
    prefix_length = MAX_IDENTIFIER_LENGTH - len(suffix)
    return validate_identifier(f"{name[:prefix_length]}{suffix}")


def _clear_template_flag(run_sql: SQLRunner, database: str) -> None:
    """Clear ``is_template`` on ``database`` before dropping it, ignoring failures when it does not exist."""
    run_sql("postgres", f'ALTER DATABASE "{database}" WITH is_template = false;')


def _build_template(
    run_sql: SQLRunner,
    *,
    staging: str,
    name: str,
    setup_sql: Sequence[str | Path],
    setup_fn: Callable[[str], object] | None,
    init_sql: Sequence[str | Path] = (),
) -> None:
    """Run init SQL and setup in the existing ``staging`` database, mark it as a template, and rename it."""
    for statement in init_sql:
        sql = statement.read_text(encoding="utf-8") if isinstance(statement, Path) else statement
        _require_success(run_sql(staging, sql), f"Template init SQL failed on {staging!r}")
    for statement in setup_sql:
        sql = statement.read_text(encoding="utf-8") if isinstance(statement, Path) else statement
        _require_success(run_sql(staging, sql), f"Template setup SQL failed on {staging!r}")
    if setup_fn is not None:
        setup_fn(staging)
    _require_success(
        run_sql("postgres", f'ALTER DATABASE "{staging}" WITH is_template = true allow_connections = false;'),
        f"Failed to mark {staging!r} as a template",
    )
    _terminate_backends(run_sql, staging)
    drop_database(run_sql, name)
    _require_success(
        run_sql("postgres", f'ALTER DATABASE "{staging}" RENAME TO "{name}";'),
        f"Failed to rename {staging!r} to {name!r}",
    )


def _decode_names(lines: Iterable[bytes]) -> list[str]:
    """Decode ``psql -tA`` output lines into valid identifiers, skipping anything else.

    Returns:
        The decoded names.
    """
    names: list[str] = []
    for line in lines:
        name = line.decode(errors="replace").strip()
        if name and len(name) <= MAX_IDENTIFIER_LENGTH and IDENTIFIER_PATTERN.fullmatch(name):
            names.append(name)
    return names


def _drop_staging(run_sql: SQLRunner, staging: str) -> None:
    """Drop a half-built staging database, keeping the original error if the drop fails too."""
    _clear_template_flag(run_sql, staging)
    try:
        drop_database(run_sql, staging)
    except RuntimeError:
        return


def _escape_like(value: str) -> str:
    """Escape ``LIKE`` wildcards (``_`` and ``%``) with a backslash.

    Returns:
        The escaped pattern fragment.
    """
    return value.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%")


def _read_chunked_body(rfile: _BinaryReader) -> bytes:
    """Decode an HTTP/1.1 ``Transfer-Encoding: chunked`` byte stream from ``rfile``."""
    chunks: list[bytes] = []
    while True:
        size_line = rfile.readline(65537)
        if not size_line or not size_line.endswith(b"\n"):
            msg = "Unexpected EOF reading chunk size line"
            raise ValueError(msg)
        size_token = size_line.split(b";", 1)[0].strip()
        if not size_token:
            msg = "Empty chunk size token"
            raise ValueError(msg)
        chunk_size = int(size_token, 16)
        if chunk_size < 0:
            msg = f"Negative chunk size: {chunk_size}"
            raise ValueError(msg)
        if chunk_size == 0:
            while True:
                trailer = rfile.readline(65537)
                if not trailer or trailer in {b"\r\n", b"\n"}:
                    return b"".join(chunks)
        payload = rfile.read(chunk_size)
        if len(payload) != chunk_size:
            msg = "Unexpected EOF reading chunk payload"
            raise ValueError(msg)
        crlf = rfile.readline(4)
        if crlf not in {b"\r\n", b"\n"}:
            msg = "Missing CRLF after chunk payload"
            raise ValueError(msg)
        chunks.append(payload)


def _resolve_existing_path(source: str | Path) -> Path | None:
    """Return ``Path(source)`` when it resolves to an existing filesystem entry, else ``None``."""
    try:
        candidate = Path(source)
        return candidate if candidate.exists() else None
    except (OSError, ValueError):
        return None


def _hash_path(hasher: _ByteHasher, path: Path) -> None:
    """Feed a file, or every file below a directory in sorted order, into ``hasher``."""
    if path.is_file():
        hasher.update(b"file:")
        hasher.update(path.name.encode())
        hasher.update(path.read_bytes())
        return
    hasher.update(b"dir:")
    hasher.update(path.name.encode())
    for entry in sorted(path.rglob("*")):
        if entry.is_file():
            hasher.update(entry.relative_to(path).as_posix().encode())
            hasher.update(entry.read_bytes())


def _quote_libpq_value(value: str) -> str:
    """Quote a libpq connection string value when it is not a plain token.

    Returns:
        The value, single-quoted and escaped when needed.
    """
    if _LIBPQ_PLAIN_VALUE.fullmatch(value):
        return value
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def _require_success(result: tuple[int, bytes], message: str) -> None:
    """Raise ``RuntimeError`` with the ``psql`` output when ``result`` has a non-zero exit code.

    Raises:
        RuntimeError: If the exit code is not zero.
    """
    exit_code, output = result
    if exit_code != 0:
        msg = f"{message}: {output.decode(errors='replace').strip()}"
        raise RuntimeError(msg)


def _template_exists(run_sql: SQLRunner, name: str) -> bool:
    """Return whether ``name`` exists and is marked as a template.

    Returns:
        True when the template exists.
    """
    exit_code, output = run_sql(
        "postgres", f"SELECT 1 FROM pg_database WHERE datname = '{name}' AND datistemplate = true;", tuples_only=True
    )
    return exit_code == 0 and _last_output_line(output) == b"1"


def _last_output_line(output: bytes) -> bytes:
    """Return the final stripped non-empty line from ``psql`` output."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else b""


def _terminate_backends(run_sql: SQLRunner, database: str) -> None:
    """Terminate every other session connected to ``database`` and wait for backends to exit."""
    run_sql(
        "postgres",
        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{database}' "
        "AND pid <> pg_backend_pid();",
    )
    count_sql = f"SELECT count(*) FROM pg_stat_activity WHERE datname = '{database}' AND pid <> pg_backend_pid();"
    for attempt in range(20):
        exit_code, output = run_sql("postgres", count_sql, tuples_only=True)
        last = _last_output_line(output)
        if exit_code != 0 or last == b"0" or not last.isdigit():
            break
        if attempt < 19:
            time.sleep(0.05)
