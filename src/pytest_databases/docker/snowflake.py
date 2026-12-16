"""Snowflake-compatible Embucket container service fixtures and stdlib HTTP helpers.

Embucket always requires authentication: clients log in through ``POST /session/v1/login-request`` and send the
returned session token as ``Authorization: Snowflake Token="<token>"`` on ``/queries/v1/query-request``.
"""

from __future__ import annotations

import decimal
import gzip
import http.client
import http.server
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from pytest_databases import helpers
from pytest_databases.helpers import (
    TRUE_VALUES,
    container_file_lock,
    env_port,
    env_positive_int,
    env_str,
    get_xdist_worker_num,
    http_get_ok,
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
    "DEFAULT_SNOWFLAKE_IMAGE",
    "DEFAULT_SNOWFLAKE_STARTUP_TIMEOUT",
    "SNOWFLAKE_HTTP_PORT",
    "SnowflakeService",
    "check_snowflake_health",
    "login_snowflake_emulator",
    "provide_snowflake_service",
    "query_snowflake_emulator",
    "snowflake_account",
    "snowflake_database",
    "snowflake_env",
    "snowflake_image",
    "snowflake_mem_limit",
    "snowflake_password",
    "snowflake_platform",
    "snowflake_port",
    "snowflake_role",
    "snowflake_schema",
    "snowflake_service",
    "snowflake_startup_timeout",
    "snowflake_tmpfs",
    "snowflake_user",
    "snowflake_warehouse",
    "snowflake_wire_compat",
    "xdist_snowflake_isolation_level",
)

DEFAULT_SNOWFLAKE_IMAGE = "embucket/embucket:0.2.2"
DEFAULT_SNOWFLAKE_STARTUP_TIMEOUT = 90
SNOWFLAKE_HTTP_PORT = 3000
_SNOWFLAKE_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_SNOWFLAKE_HEX_PATTERN = re.compile(r"^[0-9A-Fa-f]*$")
_HOP_BY_HOP_REQUEST_HEADERS = frozenset({
    "host",
    "content-length",
    "content-encoding",
    "connection",
    "transfer-encoding",
    "accept-encoding",
})
_HOP_BY_HOP_RESPONSE_HEADERS = frozenset({"transfer-encoding", "content-encoding", "content-length", "connection"})
_CLIENT_APP_ID = "pytest-databases"
_DEFAULT_SEED_DATABASE = "embucket"


class _InvalidSnowflakeRequestError(ValueError):
    """Raised when a Snowflake REST v1 payload carries malformed gzip data or invalid bindings."""


@dataclass
class SnowflakeService(ServiceContainer):
    """Connection metadata and stdlib HTTP query helper for an Embucket Snowflake emulator.

    ``query()`` logs in on first use with the service credentials, database, schema, and warehouse, caches the session
    token, and logs in again once when the emulator rejects the token.
    """

    user: str
    password: str
    account: str
    database: str
    schema: str
    warehouse: str
    role: str
    _token: str | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def endpoint(self) -> str:
        """The HTTP base endpoint URL for the Snowflake emulator."""
        return f"http://{self.host}:{self.port}"

    @property
    def connection_kwargs(self) -> dict[str, str | int]:
        """Dictionary of connection parameters compatible with ``snowflake.connector.connect``."""
        return {
            "host": self.host,
            "port": self.port,
            "protocol": "http",
            "user": self.user,
            "password": self.password,
            "account": self.account,
            "database": self.database,
            "schema": self.schema,
            "warehouse": self.warehouse,
            "role": self.role,
        }

    def login(self) -> str:
        """Log in to the emulator, cache the session token, and return it.

        The session's current database and schema are ``database`` and ``schema``.
        """
        self._token = login_snowflake_emulator(
            self.host,
            self.port,
            user=self.user,
            password=self.password,
            account=self.account,
            database=self.database,
            schema=self.schema,
            warehouse=self.warehouse,
        )
        return self._token

    def query(self, sql: str) -> dict[str, Any]:
        """Execute a SQL statement in this service's database and schema without a host driver.

        Returns:
            The JSON response of a successful statement; ``response["data"]["rowset"]`` holds the rows.
        """
        token = self._token or self.login()
        try:
            return query_snowflake_emulator(self.host, self.port, sql, token=token)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            exc.close()
        return query_snowflake_emulator(self.host, self.port, sql, token=self.login())


def check_snowflake_health(host: str, port: int, *, timeout: float = 2.0) -> bool:
    """Return whether the Embucket ``/health`` endpoint answers HTTP 200.

    Args:
        host: Mapped container host address.
        port: Mapped container HTTP port.
        timeout: Socket timeout in seconds.

    Returns:
        ``True`` if the emulator responds with HTTP 200, otherwise ``False``.
    """
    return http_get_ok(f"http://{host}:{port}/health", timeout=timeout)


def login_snowflake_emulator(
    host: str,
    port: int,
    *,
    user: str,
    password: str,
    account: str,
    database: str | None = None,
    schema: str | None = None,
    warehouse: str | None = None,
    timeout: float = 5.0,
) -> str:
    """Log in to an Embucket Snowflake emulator and return the session token.

    Args:
        host: Mapped container host address.
        port: Mapped container HTTP port.
        user: Login name.
        password: Password.
        account: Account name.
        database: Current database of the new session.
        schema: Current schema of the new session.
        warehouse: Warehouse of the new session.
        timeout: HTTP request timeout in seconds.

    Returns:
        The session token to send as ``Authorization: Snowflake Token="<token>"``.

    Raises:
        RuntimeError: If the emulator rejects the credentials.
    """
    params = {
        key: value
        for key, value in (("databaseName", database), ("schemaName", schema), ("warehouse", warehouse))
        if value is not None
    }
    query_string = f"?{urllib.parse.urlencode(params)}" if params else ""
    body = {
        "data": {
            "CLIENT_APP_ID": _CLIENT_APP_ID,
            "CLIENT_APP_VERSION": "1.0",
            "ACCOUNT_NAME": account,
            "LOGIN_NAME": user,
            "PASSWORD": password,
            "CLIENT_ENVIRONMENT": {},
            "SESSION_PARAMETERS": {},
        }
    }
    url = f"http://{host}:{port}/session/v1/login-request{query_string}"
    try:
        response = _post_json(url, body, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise
        with exc:
            detail = exc.read().decode("utf-8", errors="replace")
        msg = f"Embucket login for user {user!r} failed: HTTP 401 {detail}"
        raise RuntimeError(msg) from None
    token = (response.get("data") or {}).get("token") if response.get("success") else None
    if not token:
        msg = f"Embucket login for user {user!r} failed: {response.get('message')}"
        raise RuntimeError(msg)
    return str(token)


def query_snowflake_emulator(
    host: str,
    port: int,
    sql: str,
    *,
    token: str,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Execute a SQL statement against the Embucket Snowflake REST endpoint ``/queries/v1/query-request``.

    Args:
        host: Mapped container host address.
        port: Mapped container HTTP port.
        sql: SQL statement to execute.
        token: Session token from ``login_snowflake_emulator``.
        timeout: HTTP request timeout in seconds.

    Returns:
        The JSON response payload; ``response["data"]["rowset"]`` holds the rows.

    Raises:
        RuntimeError: If the emulator reports that the statement failed.
        urllib.error.HTTPError: If the emulator rejects the request, for example with 401 for an expired token.
    """
    query_string = urllib.parse.urlencode({"requestId": str(uuid.uuid4())})
    response = _post_json(
        f"http://{host}:{port}/queries/v1/query-request?{query_string}",
        {"sqlText": sql},
        timeout=timeout,
        headers={"Authorization": f'Snowflake Token="{token}"'},
    )
    if not response.get("success"):
        msg = f"Embucket query failed ({response.get('code')}): {response.get('message')}: {sql}"
        raise RuntimeError(msg)
    return response


@contextmanager
def provide_snowflake_service(
    container_service: ContainerService,
    snowflake_image: str,
    snowflake_user: str,
    snowflake_password: str,
    snowflake_account: str,
    snowflake_database: str,
    snowflake_schema: str,
    snowflake_warehouse: str,
    snowflake_role: str,
    xdist_snowflake_isolation_level: XdistIsolationLevel,
    *,
    wire_compat: bool = True,
    host_port: int | None = None,
    timeout: int = DEFAULT_SNOWFLAKE_STARTUP_TIMEOUT,
    tmpfs: dict[str, str] | None = None,
    mem_limit: str | None = None,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Generator[SnowflakeService, None, None]:
    """Start and yield a ready Embucket Snowflake-compatible service container.

    The container seeds an in-memory volume with ``snowflake_database`` and its ``public`` schema, and its login user
    is ``snowflake_user`` / ``snowflake_password``. A schema other than ``public`` is created before the service is
    yielded. When ``wire_compat`` is ``True``, the container is fronted by an ephemeral stdlib loopback proxy that
    translates gzip request bodies, ``?`` SQL bindings, and stringified ``rowset`` cells.

    Args:
        container_service: Container lifecycle manager.
        snowflake_image: Container image tag.
        snowflake_user: Login user name.
        snowflake_password: Login password.
        snowflake_account: Account identifier.
        snowflake_database: Initial database name.
        snowflake_schema: Initial schema name.
        snowflake_warehouse: Warehouse name.
        snowflake_role: Role name.
        xdist_snowflake_isolation_level: ``pytest-xdist`` isolation level.
        wire_compat: Whether to front Embucket with the REST v1 loopback compatibility proxy.
        host_port: Optional pinned host TCP port for Embucket HTTP port 3000.
        timeout: Maximum seconds to wait for container readiness.
        tmpfs: Optional container tmpfs mount mapping.
        mem_limit: Optional container memory limit string.
        env: Optional extra environment variables merged over Embucket's configuration variables.
        platform: Optional container platform override.

    Yields:
        A configured SnowflakeService instance.

    Raises:
        ValueError: If ``timeout`` is not a positive integer.
    """
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        msg = f"timeout must be a positive integer, got {timeout!r}."
        raise ValueError(msg)

    db_ident = _validate_snowflake_identifier(snowflake_database)
    schema_ident = _validate_snowflake_identifier(snowflake_schema)
    worker_num = get_xdist_worker_num()
    name = "snowflake"
    transient = False
    if worker_num is not None and xdist_snowflake_isolation_level == "server":
        name = f"{name}_{worker_num}"
        transient = True

    shared_xdist_db = worker_num is not None and xdist_snowflake_isolation_level == "database"
    seed_database = _DEFAULT_SEED_DATABASE if shared_xdist_db else snowflake_database
    container_env: dict[str, str] = {
        "BUCKET_PORT": str(SNOWFLAKE_HTTP_PORT),
        "AUTH_DEMO_USER": snowflake_user,
        "AUTH_DEMO_PASSWORD": snowflake_password,
        "VOLUME_TYPE": "memory",
        "VOLUME_DATABASE": seed_database,
    }
    if env:
        container_env.update(env)
    volume_ident = _validate_snowflake_identifier(container_env.get("VOLUME_IDENT", _DEFAULT_SEED_DATABASE))

    with container_service.run(
        image=snowflake_image,
        name=name,
        container_port=SNOWFLAKE_HTTP_PORT,
        env=container_env,
        check=_is_snowflake_ready,
        timeout=timeout,
        pause=0.5,
        transient=transient,
        host_port=host_port,
        tmpfs=tmpfs,
        mem_limit=mem_limit,
        platform=platform,
    ) as container:
        endpoint_cm = (
            _start_snowflake_wire_proxy(container.host, container.port)
            if wire_compat
            else nullcontext((container.host, container.port))
        )
        with endpoint_cm as (service_host, service_port):
            service = SnowflakeService(
                container=container.container,
                host=service_host,
                port=service_port,
                user=snowflake_user,
                password=snowflake_password,
                account=snowflake_account,
                database=snowflake_database,
                schema=snowflake_schema,
                warehouse=snowflake_warehouse,
                role=snowflake_role,
            )
            if shared_xdist_db or schema_ident.lower() != "public":
                raw_temp_dir = getattr(container_service, "temp_dir", None)
                lock_dir = raw_temp_dir if isinstance(raw_temp_dir, (Path, str)) else None
                with container_file_lock(
                    container.container,
                    "{container_id}_snowflake_bootstrap.lock",
                    lock_dir=lock_dir,
                ):
                    if shared_xdist_db:
                        bootstrap_token = login_snowflake_emulator(
                            service_host,
                            service_port,
                            user=snowflake_user,
                            password=snowflake_password,
                            account=snowflake_account,
                            database=container_env.get("VOLUME_DATABASE", seed_database),
                            schema="public",
                            warehouse=snowflake_warehouse,
                        )
                        query_snowflake_emulator(
                            service_host,
                            service_port,
                            f"CREATE DATABASE IF NOT EXISTS {db_ident} EXTERNAL_VOLUME = '{volume_ident}'",
                            token=bootstrap_token,
                        )
                        query_snowflake_emulator(
                            service_host,
                            service_port,
                            f"CREATE SCHEMA IF NOT EXISTS {db_ident}.{schema_ident}",
                            token=bootstrap_token,
                        )
                    else:
                        service.query(f"CREATE SCHEMA IF NOT EXISTS {db_ident}.{schema_ident}")
            yield service


@pytest.fixture(scope="session")
def snowflake_wire_compat() -> bool:
    """Return whether ``snowflake_service`` enables the Snowflake REST v1 wire-compatibility proxy."""
    raw = os.getenv("SNOWFLAKE_WIRE_COMPAT")
    if raw is None:
        return True
    return raw.strip().lower() in TRUE_VALUES


@pytest.fixture(scope="session")
def xdist_snowflake_isolation_level() -> XdistIsolationLevel:
    """Provide the pytest-xdist isolation level for the Snowflake emulator."""
    return "database"


@pytest.fixture(scope="session")
def snowflake_image() -> str:
    """Provide the Embucket Snowflake emulator container image."""
    return os.getenv("SNOWFLAKE_IMAGE", DEFAULT_SNOWFLAKE_IMAGE)


@pytest.fixture(scope="session")
def snowflake_user() -> str:
    """Provide the Snowflake login name; the container is started with it as its login user."""
    return os.getenv("SNOWFLAKE_USER", "embucket")


@pytest.fixture(scope="session")
def snowflake_password() -> str:
    """Provide the Snowflake login password; the container is started with it as its login password."""
    return os.getenv("SNOWFLAKE_PASSWORD", "embucket")


@pytest.fixture(scope="session")
def snowflake_account() -> str:
    """Provide the Snowflake test account identifier."""
    return os.getenv("SNOWFLAKE_ACCOUNT", "embucket")


@pytest.fixture(scope="session")
def snowflake_database(xdist_snowflake_isolation_level: XdistIsolationLevel) -> str:
    """Provide the Snowflake database name; ``<db>_<worker>`` under xdist ``database`` isolation."""
    base_db = helpers.env_str("SNOWFLAKE_DATABASE", "embucket") or "embucket"
    worker_num = get_xdist_worker_num()
    if worker_num is not None and xdist_snowflake_isolation_level == "database":
        return f"{base_db}_{worker_num}"
    return base_db


@pytest.fixture(scope="session")
def snowflake_schema(xdist_snowflake_isolation_level: XdistIsolationLevel) -> str:
    """Provide the Snowflake schema; honors ``SNOWFLAKE_SCHEMA``, else ``public_<worker>`` under xdist ``database`` isolation."""
    if env_schema := os.getenv("SNOWFLAKE_SCHEMA"):
        return env_schema
    worker_num = get_xdist_worker_num()
    if worker_num is not None and xdist_snowflake_isolation_level == "database":
        return f"public_{worker_num}"
    return "public"


@pytest.fixture(scope="session")
def snowflake_warehouse() -> str:
    """Provide the default Snowflake warehouse name."""
    return os.getenv("SNOWFLAKE_WAREHOUSE", "embucket")


@pytest.fixture(scope="session")
def snowflake_role() -> str:
    """Provide the default Snowflake role name."""
    return os.getenv("SNOWFLAKE_ROLE", "sysadmin")


@pytest.fixture(scope="session")
def snowflake_port() -> int | None:
    """Return an optional pinned host TCP port for Snowflake (``SNOWFLAKE_PORT``)."""
    return env_port("SNOWFLAKE_PORT")


@pytest.fixture(scope="session")
def snowflake_startup_timeout() -> int:
    """Return the Snowflake emulator startup timeout in seconds (``SNOWFLAKE_STARTUP_TIMEOUT``)."""
    return env_positive_int("SNOWFLAKE_STARTUP_TIMEOUT", DEFAULT_SNOWFLAKE_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def snowflake_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for Snowflake containers."""
    return None


@pytest.fixture(scope="session")
def snowflake_mem_limit() -> str | None:
    """Return an optional memory limit override for Snowflake containers (``SNOWFLAKE_MEM_LIMIT``)."""
    return env_str("SNOWFLAKE_MEM_LIMIT")


@pytest.fixture(scope="session")
def snowflake_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables merged into the Snowflake container."""
    return None


@pytest.fixture(scope="session")
def snowflake_platform() -> str | None:
    """Return an optional container platform override for Snowflake (``SNOWFLAKE_PLATFORM``)."""
    return env_str("SNOWFLAKE_PLATFORM")


@pytest.fixture(scope="session")
def snowflake_service(
    container_service: ContainerService,
    snowflake_image: str,
    snowflake_user: str,
    snowflake_password: str,
    snowflake_account: str,
    snowflake_database: str,
    snowflake_schema: str,
    snowflake_warehouse: str,
    snowflake_role: str,
    xdist_snowflake_isolation_level: XdistIsolationLevel,
    snowflake_wire_compat: bool,
    snowflake_port: int | None,
    snowflake_startup_timeout: int,
    snowflake_tmpfs: dict[str, str] | None,
    snowflake_mem_limit: str | None,
    snowflake_env: Mapping[str, str] | None,
    snowflake_platform: str | None,
) -> Generator[SnowflakeService, None, None]:
    """Start and yield a ready Embucket Snowflake-compatible service container.

    Yields:
        A configured SnowflakeService instance.
    """
    with provide_snowflake_service(
        container_service=container_service,
        snowflake_image=snowflake_image,
        snowflake_user=snowflake_user,
        snowflake_password=snowflake_password,
        snowflake_account=snowflake_account,
        snowflake_database=snowflake_database,
        snowflake_schema=snowflake_schema,
        snowflake_warehouse=snowflake_warehouse,
        snowflake_role=snowflake_role,
        xdist_snowflake_isolation_level=xdist_snowflake_isolation_level,
        wire_compat=snowflake_wire_compat,
        host_port=snowflake_port,
        timeout=snowflake_startup_timeout,
        tmpfs=snowflake_tmpfs,
        mem_limit=snowflake_mem_limit,
        env=snowflake_env,
        platform=snowflake_platform,
    ) as service:
        yield service


class _SnowflakeWireHTTPServer(http.server.ThreadingHTTPServer):
    """Daemon multi-threaded loopback server forwarding requests to an Embucket container."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        super().__init__(("127.0.0.1", 0), _SnowflakeWireHandler)


class _SnowflakeWireHandler(http.server.BaseHTTPRequestHandler):
    """HTTP request handler translating Snowflake REST v1 requests and responses."""

    def do_GET(self) -> None:
        """Forward a GET request."""
        self._forward_request()

    def do_POST(self) -> None:
        """Forward a POST request, rewriting gzipped SQL queries and response rowsets."""
        self._forward_request()

    def do_PUT(self) -> None:
        """Forward a PUT request."""
        self._forward_request()

    def do_PATCH(self) -> None:
        """Forward a PATCH request."""
        self._forward_request()

    def do_DELETE(self) -> None:
        """Forward a DELETE request."""
        self._forward_request()

    def do_HEAD(self) -> None:
        """Forward a HEAD request."""
        self._forward_request()

    def do_OPTIONS(self) -> None:
        """Forward an OPTIONS request."""
        self._forward_request()

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Suppress HTTP access logging during test runs."""
        _ = (self.command, code, size)

    @staticmethod
    def _scan_quoted_or_comment_token(sql: str, index: int) -> tuple[str, int] | None:
        """Consume one quoted literal, dollar-quoted block, or comment starting at ``index``."""
        length = len(sql)
        char = sql[index]
        if char == "'":
            cursor = index + 1
            while cursor < length:
                if sql[cursor] == "\\" and cursor + 1 < length:
                    cursor += 2
                elif sql[cursor] == "'":
                    if cursor + 1 < length and sql[cursor + 1] == "'":
                        cursor += 2
                    else:
                        cursor += 1
                        break
                else:
                    cursor += 1
            return sql[index:cursor], cursor
        if char == '"':
            cursor = index + 1
            while cursor < length:
                if sql[cursor] == '"':
                    if cursor + 1 < length and sql[cursor + 1] == '"':
                        cursor += 2
                    else:
                        cursor += 1
                        break
                else:
                    cursor += 1
            return sql[index:cursor], cursor
        if sql.startswith("$$", index):
            closing = sql.find("$$", index + 2)
            cursor = length if closing == -1 else closing + 2
            return sql[index:cursor], cursor
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            cursor = length if newline == -1 else newline + 1
            return sql[index:cursor], cursor
        if sql.startswith("/*", index):
            closing = sql.find("*/", index + 2)
            cursor = length if closing == -1 else closing + 2
            return sql[index:cursor], cursor
        return None

    @staticmethod
    def _render_snowflake_numeric_binding(raw_value: object, binding_type: str) -> str:
        """Validate and format a ``FIXED`` or ``REAL`` Snowflake parameter binding."""
        if isinstance(raw_value, bool):
            msg = f"Invalid {binding_type} binding value: booleans are not numeric"
            raise _InvalidSnowflakeRequestError(msg)
        if isinstance(raw_value, int):
            return str(raw_value)
        if isinstance(raw_value, float):
            if not math.isfinite(raw_value):
                msg = f"Non-finite {binding_type} binding value: {raw_value!r}"
                raise _InvalidSnowflakeRequestError(msg)
            return repr(raw_value)
        if isinstance(raw_value, str):
            stripped = raw_value.strip()
            if not stripped:
                msg = f"Empty {binding_type} binding value"
                raise _InvalidSnowflakeRequestError(msg)
            try:
                dec = decimal.Decimal(stripped)
            except decimal.InvalidOperation as exc:
                msg = f"Invalid {binding_type} binding value {raw_value!r}: {exc}"
                raise _InvalidSnowflakeRequestError(msg) from exc
            if not dec.is_finite():
                msg = f"Non-finite {binding_type} binding value: {raw_value!r}"
                raise _InvalidSnowflakeRequestError(msg)
            return format(dec, "f")
        msg = f"Unsupported {binding_type} binding value type: {type(raw_value).__name__}"
        raise _InvalidSnowflakeRequestError(msg)

    @staticmethod
    def _render_snowflake_binding(entry: object) -> str:
        """Validate and render a single Snowflake REST v1 binding dictionary entry into a SQL literal."""
        if not isinstance(entry, dict):
            msg = f"Expected binding entry object, got {type(entry).__name__}"
            raise _InvalidSnowflakeRequestError(msg)
        binding_type = str(entry.get("type", "TEXT")).upper()
        raw_value = entry.get("value")
        if raw_value is None or binding_type == "NULL":
            return "NULL"
        if binding_type == "BOOLEAN":
            if isinstance(raw_value, bool):
                return "TRUE" if raw_value else "FALSE"
            normalized = str(raw_value).strip().lower()
            if normalized in {"true", "1"}:
                return "TRUE"
            if normalized in {"false", "0"}:
                return "FALSE"
            msg = f"Invalid BOOLEAN binding value: {raw_value!r}"
            raise _InvalidSnowflakeRequestError(msg)
        if binding_type in {"FIXED", "REAL"}:
            return _SnowflakeWireHandler._render_snowflake_numeric_binding(raw_value, binding_type)
        if binding_type == "BINARY":
            if not isinstance(raw_value, str) or len(raw_value) % 2 != 0 or not _SNOWFLAKE_HEX_PATTERN.match(raw_value):
                msg = f"Invalid BINARY hex binding value: {raw_value!r}"
                raise _InvalidSnowflakeRequestError(msg)
            return f"X'{raw_value.upper()}'"
        escaped = str(raw_value).replace("\\", "\\\\").replace("'", "''")
        return f"'{escaped}'"

    @staticmethod
    def _substitute_snowflake_bindings(sql: str, bindings: Mapping[str, object]) -> str:
        """Replace unquoted ``?`` parameter placeholders in ``sql`` with validated literals from ``bindings``."""
        parts: list[str] = []
        index = 0
        length = len(sql)
        bind_index = 0
        while index < length:
            token = _SnowflakeWireHandler._scan_quoted_or_comment_token(sql, index)
            if token is not None:
                segment, next_index = token
                parts.append(segment)
                index = next_index
                continue
            char = sql[index]
            if char == "?":
                bind_index += 1
                key = str(bind_index)
                if key not in bindings:
                    msg = f"Missing Snowflake parameter binding for placeholder index {key}"
                    raise _InvalidSnowflakeRequestError(msg)
                parts.append(_SnowflakeWireHandler._render_snowflake_binding(bindings[key]))
                index += 1
                continue
            parts.append(char)
            index += 1
        return "".join(parts)

    @staticmethod
    def _expand_snowflake_bindings(sql: str, bindings: Mapping[str, object]) -> str:
        """Substitute scalar or multi-row array-valued ``VALUES`` Snowflake REST v1 bindings into ``sql``."""
        array_lengths = [
            len(entry["value"])
            for entry in bindings.values()
            if isinstance(entry, dict) and isinstance(entry.get("value"), list)
        ]
        if array_lengths:
            if len(set(array_lengths)) > 1:
                msg = f"Mismatched Snowflake array binding lengths: {array_lengths}"
                raise _InvalidSnowflakeRequestError(msg)
            row_count = array_lengths[0]
            if row_count == 0:
                msg = "Empty Snowflake array binding list"
                raise _InvalidSnowflakeRequestError(msg)
            values_parts = re.split(r"\bVALUES\s*", sql, maxsplit=1, flags=re.IGNORECASE)
            if len(values_parts) == 2:
                row_template = values_parts[1].rstrip()
                trailing_semicolon = ";" if row_template.endswith(";") else ""
                if trailing_semicolon:
                    row_template = row_template[:-1].rstrip()
                rows: list[str] = []
                for row_index in range(row_count):
                    row_bindings: dict[str, object] = {}
                    for key, entry in bindings.items():
                        if isinstance(entry, dict) and isinstance(entry.get("value"), list):
                            row_bindings[key] = {**entry, "value": entry["value"][row_index]}
                        else:
                            row_bindings[key] = entry
                    rows.append(_SnowflakeWireHandler._substitute_snowflake_bindings(row_template, row_bindings))
                return f"{values_parts[0]}VALUES {', '.join(rows)}{trailing_semicolon}"
        return _SnowflakeWireHandler._substitute_snowflake_bindings(sql, bindings)

    @staticmethod
    def _stringify_rowset_cell(cell: object) -> str | None:
        """Normalize a single Embucket ``rowset`` cell value to match Snowflake REST v1 string encoding."""
        if cell is None:
            return None
        if isinstance(cell, bool):
            return "true" if cell else "false"
        if isinstance(cell, (dict, list)):
            return json.dumps(cell)
        return str(cell)

    def _send_json_error(self, status: int, code: str, message: str) -> None:
        body = json.dumps({"success": False, "code": code, "message": message}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_describe_only_response(self) -> None:
        body = json.dumps({
            "success": True,
            "data": {
                "queryId": str(uuid.uuid4()),
                "sqlState": "00000",
                "rowtype": [],
                "rowset": [],
                "total": 0,
                "statementTypeId": 0,
                "arrayBindSupported": False,
            },
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _prepare_upstream_body(self) -> tuple[bytes, bool]:
        try:
            raw_body = read_http_handler_body(self.headers, self.rfile)
        except ValueError as exc:
            msg = f"Invalid HTTP request body: {exc}"
            raise _InvalidSnowflakeRequestError(msg) from exc
        content_encoding = self.headers.get("Content-Encoding", "")
        if "gzip" in content_encoding.lower():
            try:
                raw_body = gzip.decompress(raw_body)
            except (OSError, EOFError) as exc:
                msg = f"Invalid gzip request body: {exc}"
                raise _InvalidSnowflakeRequestError(msg) from exc
        if self.command != "POST" or urllib.parse.urlsplit(self.path).path != "/queries/v1/query-request":
            return raw_body, False
        if not raw_body.strip():
            return raw_body, False
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            msg = f"Invalid JSON request payload: {exc}"
            raise _InvalidSnowflakeRequestError(msg) from exc
        if not isinstance(payload, dict):
            return raw_body, False
        if "bindings" in payload:
            bindings = payload.pop("bindings")
            if bindings is not None:
                if not isinstance(bindings, dict):
                    msg = "Snowflake request 'bindings' must be a JSON object"
                    raise _InvalidSnowflakeRequestError(msg)
                if bindings and isinstance(payload.get("sqlText"), str):
                    payload["sqlText"] = self._expand_snowflake_bindings(payload["sqlText"], bindings)
            if payload.get("describeOnly"):
                return b"", True
            return json.dumps(payload).encode("utf-8"), False
        if payload.get("describeOnly"):
            return b"", True
        return raw_body, False

    def _forward_request(self) -> None:
        server = self.server
        if not isinstance(server, _SnowflakeWireHTTPServer):
            msg = f"Unexpected server type: {type(server).__name__}"
            raise TypeError(msg)
        try:
            outgoing_body, describe_only = self._prepare_upstream_body()
        except _InvalidSnowflakeRequestError as exc:
            self._send_json_error(400, "000400", str(exc))
            return
        if describe_only:
            self._send_describe_only_response()
            return
        outgoing_headers = {
            key: value for key, value in self.headers.items() if key.lower() not in _HOP_BY_HOP_REQUEST_HEADERS
        }
        if outgoing_body or self.command in {"POST", "PUT", "PATCH"}:
            outgoing_headers["Content-Length"] = str(len(outgoing_body))
        upstream_url = f"http://{server.upstream_host}:{server.upstream_port}{self.path}"
        request_data = outgoing_body if outgoing_body or self.command in {"POST", "PUT", "PATCH"} else None
        upstream_req = urllib.request.Request(
            upstream_url,
            data=request_data,
            headers=outgoing_headers,
            method=self.command,
        )
        try:
            status, resp_headers, resp_body = send_http_request(upstream_req, timeout=30.0)
        except (OSError, http.client.HTTPException) as exc:
            self._send_json_error(502, "000502", str(exc))
            return
        if resp_body:
            try:
                parsed = json.loads(resp_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                parsed = None
            if isinstance(parsed, dict) and _normalize_snowflake_response(parsed):
                resp_body = json.dumps(parsed).encode("utf-8")
        self.send_response(status)
        for key, value in resp_headers.items():
            if key.lower() not in _HOP_BY_HOP_RESPONSE_HEADERS:
                self.send_header(key, value)
        self.send_header("Content-Length", str(len(resp_body)))
        self.end_headers()
        if self.command != "HEAD" and resp_body:
            self.wfile.write(resp_body)


def _post_json(
    url: str, payload: dict[str, Any], *, timeout: float, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    """POST a JSON document and return the decoded JSON object response."""
    status, body = http_request(
        url,
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json", **(headers or {})},
        timeout=timeout,
    )
    raise_for_http_status(url, status, body)
    parsed = json.loads(body) if body.strip() else {}
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def _is_snowflake_ready(service: ServiceContainer) -> bool:
    """Return ``True`` when the Embucket ``/health`` endpoint answers HTTP 200."""
    return check_snowflake_health(service.host, service.port)


def _validate_snowflake_identifier(identifier: str) -> str:
    """Validate a Snowflake database or schema identifier."""
    if not _SNOWFLAKE_IDENTIFIER_PATTERN.match(identifier):
        msg = f"Invalid Snowflake identifier: {identifier!r}"
        raise ValueError(msg)
    return identifier


def _normalize_snowflake_response(payload: dict[str, Any]) -> bool:
    """Normalize Embucket login defaults and ``rowset`` arrays in ``payload`` in-place, returning True when mutated."""
    mutated = False
    nested = payload.get("data")
    if isinstance(nested, dict) and isinstance(nested.get("token"), str):
        login_defaults: dict[str, object] = {
            "masterToken": nested["token"],
            "masterValidityInSeconds": 3600,
            "validityInSeconds": 3600,
            "sessionId": 1,
        }
        for key, default_value in login_defaults.items():
            if key not in nested:
                nested.setdefault(key, default_value)
                mutated = True
    targets: list[dict[str, Any]] = [payload]
    if isinstance(nested, dict):
        targets.append(nested)
    for target in targets:
        rowset = target.get("rowset")
        if isinstance(rowset, list):
            target["rowset"] = [
                [_SnowflakeWireHandler._stringify_rowset_cell(cell) for cell in row] if isinstance(row, list) else row
                for row in rowset
            ]
            mutated = True
    return mutated


@contextmanager
def _start_snowflake_wire_proxy(upstream_host: str, upstream_port: int) -> Generator[tuple[str, int], None, None]:
    """Start the ephemeral loopback REST v1 wire-compatibility proxy for Embucket.

    Yields:
        Tuple of ``(host, port)`` for the bound loopback proxy socket.
    """
    with start_loopback_http_proxy(_SnowflakeWireHTTPServer(upstream_host, upstream_port)) as endpoint:
        yield endpoint
