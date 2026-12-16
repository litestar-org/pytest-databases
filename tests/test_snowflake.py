"""Tests for Snowflake-compatible Embucket container service fixtures and HTTP helpers."""

from __future__ import annotations

import gzip
import http.client
import http.server
import json
import os
import socket
import threading
import urllib.parse
from contextlib import contextmanager
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Self
from unittest.mock import MagicMock

import pytest

from pytest_databases.docker import snowflake
from pytest_databases.docker.snowflake import (
    DEFAULT_SNOWFLAKE_IMAGE,
    DEFAULT_SNOWFLAKE_STARTUP_TIMEOUT,
    SNOWFLAKE_HTTP_PORT,
    SnowflakeService,
    check_snowflake_health,
    login_snowflake_emulator,
    provide_snowflake_service,
    query_snowflake_emulator,
    snowflake_database,
    snowflake_env,
    snowflake_mem_limit,
    snowflake_platform,
    snowflake_port,
    snowflake_schema,
    snowflake_service,
    snowflake_startup_timeout,
    snowflake_tmpfs,
    snowflake_wire_compat,
)
from pytest_databases.helpers import container_file_lock as real_container_file_lock
from pytest_databases.helpers import http_request, send_http_request
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from pytest import MonkeyPatch

    from pytest_databases.types import XdistIsolationLevel


class FakeEmbucket:
    """Loopback HTTP server emulating the Embucket Snowflake REST endpoints."""

    def __init__(self, *, valid_tokens: set[str] | None = None, query_success: bool = True) -> None:
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.valid_tokens = valid_tokens
        self.query_success = query_success
        self.logins = 0
        self.rowset_factory: Callable[[dict[str, Any]], list[list[Any]]] = lambda _body: [[1]]
        self.responder: Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]] | None = None
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/health":
                    body = b'{"status":"ok"}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b""
                payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
                headers_lower = {k.lower(): v for k, v in self.headers.items()}
                parent.requests.append((self.path, headers_lower, payload))
                split = urllib.parse.urlsplit(self.path)
                if split.path == "/session/v1/login-request":
                    parent.logins += 1
                    resp_payload: dict[str, Any] = {"success": True, "data": {"token": f"token-{parent.logins}"}}
                    self._send_json(200, resp_payload)
                    return
                auth = headers_lower.get("authorization", "")
                if parent.valid_tokens is not None and not any(f'"{token}"' in auth for token in parent.valid_tokens):
                    self._send_json(401, {"success": False, "code": "390104", "message": "Unauthorized"})
                    return
                if parent.responder is not None:
                    status, custom = parent.responder(split.path, payload)
                    self._send_json(status, custom)
                    return
                if not parent.query_success:
                    self._send_json(200, {"success": False, "code": "002003", "message": "table 'missing' not found"})
                    return
                self._send_json(200, {"success": True, "data": {"rowset": parent.rowset_factory(payload)}})

            def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
                _ = (self.command, code, size)

            def _send_json(self, status: int, body_obj: dict[str, Any]) -> None:
                body = json.dumps(body_obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.port = int(self.server.server_address[1])
        self._saved_proxy_env: dict[str, str | None] = {}

    def __enter__(self) -> Self:
        for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            self._saved_proxy_env[var] = os.environ.get(var)
            os.environ[var] = "http://127.0.0.1:1"
        self.thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        try:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5.0)
        finally:
            for var, prev in self._saved_proxy_env.items():
                if prev is None:
                    os.environ.pop(var, None)
                else:
                    os.environ[var] = prev


def _service(**overrides: Any) -> SnowflakeService:
    values: dict[str, Any] = {
        "container": MagicMock(),
        "host": "127.0.0.1",
        "port": 3000,
        "user": "embucket",
        "password": "embucket",
        "account": "embucket",
        "database": "embucket",
        "schema": "public_1",
        "warehouse": "embucket",
        "role": "sysadmin",
    }
    return SnowflakeService(**(values | overrides))


def test_plugin_imports_without_snowflake_clients(pytester: pytest.Pytester) -> None:
    """Ensure the Snowflake module imports cleanly when snowflake packages are absent."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.snowflake",
        ("snowflake",),
        expected_attrs=("SnowflakeService",),
    )


@pytest.mark.parametrize("healthy", [True, False])
def test_check_snowflake_health_probes_health_endpoint(monkeypatch: MonkeyPatch, healthy: bool) -> None:
    """Readiness is an HTTP 200 from ``/health``."""
    probed: list[str] = []

    def fake_http_get_ok(url: str, *, timeout: float) -> bool:
        probed.append(url)
        return healthy

    monkeypatch.setattr(snowflake, "http_get_ok", fake_http_get_ok)
    assert check_snowflake_health("127.0.0.1", 3000) is healthy
    assert probed == ["http://127.0.0.1:3000/health"]


def test_login_sends_credentials_and_session_context() -> None:
    """Login posts credentials, passes query context, and bypasses ambient proxy environment variables."""
    with FakeEmbucket() as fake:
        token = login_snowflake_emulator(
            "127.0.0.1", fake.port, user="u", password="p", account="a", database="db", schema="s", warehouse="wh"
        )

    assert token == "token-1"
    raw_path, _headers, payload = fake.requests[0]
    url = urllib.parse.urlsplit(raw_path)
    assert url.path == "/session/v1/login-request"
    assert urllib.parse.parse_qs(url.query) == {"databaseName": ["db"], "schemaName": ["s"], "warehouse": ["wh"]}
    data = payload["data"]
    assert (data["LOGIN_NAME"], data["PASSWORD"], data["ACCOUNT_NAME"]) == ("u", "p", "a")


def test_login_reports_rejected_credentials() -> None:
    """A 401 login response raises RuntimeError with the emulator message."""

    class _RejectHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = b'{"success":false,"message":"Invalid auth data","code":"010001"}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            _ = (self.command, code, size)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RejectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(RuntimeError, match="Invalid auth data"):
            login_snowflake_emulator(
                "127.0.0.1", int(server.server_address[1]), user="u", password="wrong", account="a"
            )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_query_sends_token_and_request_id() -> None:
    """Queries carry the session token and the ``requestId`` query parameter Embucket requires."""
    with FakeEmbucket() as fake:
        result = query_snowflake_emulator("127.0.0.1", fake.port, "SELECT 1", token="abc")

    assert result["data"]["rowset"] == [[1]]
    raw_path, headers, payload = fake.requests[0]
    url = urllib.parse.urlsplit(raw_path)
    assert url.path == "/queries/v1/query-request"
    assert list(urllib.parse.parse_qs(url.query)) == ["requestId"]
    assert headers.get("authorization") == 'Snowflake Token="abc"'
    assert payload == {"sqlText": "SELECT 1"}


def test_query_raises_on_failed_statement() -> None:
    """A ``success: false`` response raises RuntimeError with the emulator message."""
    with FakeEmbucket(query_success=False) as fake, pytest.raises(RuntimeError, match="table 'missing' not found"):
        query_snowflake_emulator("127.0.0.1", fake.port, "SELECT * FROM missing", token="abc")


def test_service_query_logs_in_once_and_caches_token() -> None:
    """``SnowflakeService.query`` logs in with its database and schema and reuses the token."""
    with FakeEmbucket() as fake:
        service = _service(port=fake.port)
        service.query("SELECT 1")
        service.query("SELECT 2")

    assert fake.logins == 1
    login_query = urllib.parse.parse_qs(urllib.parse.urlsplit(fake.requests[0][0]).query)
    assert login_query["databaseName"] == ["embucket"]
    assert login_query["schemaName"] == ["public_1"]
    assert all(req[1].get("authorization") == 'Snowflake Token="token-1"' for req in fake.requests[1:])


def test_service_query_logs_in_again_after_rejected_token() -> None:
    """A 401 for the cached token triggers one new login and a retry."""
    with FakeEmbucket(valid_tokens={"token-2"}) as fake:
        service = _service(port=fake.port)
        assert service.query("SELECT 1")["data"]["rowset"] == [[1]]

    assert fake.logins == 2
    assert fake.requests[-1][1].get("authorization") == 'Snowflake Token="token-2"'


def test_snowflake_service_metadata() -> None:
    """Verify SnowflakeService endpoint and connection_kwargs."""
    service = _service(schema="public")
    assert service.endpoint == "http://127.0.0.1:3000"
    assert service.connection_kwargs == {
        "host": "127.0.0.1",
        "port": 3000,
        "protocol": "http",
        "user": "embucket",
        "password": "embucket",
        "account": "embucket",
        "database": "embucket",
        "schema": "public",
        "warehouse": "embucket",
        "role": "sysadmin",
    }


@pytest.mark.parametrize(
    ("schema", "expected_queries"),
    [("public", []), ("public_2", ["CREATE SCHEMA IF NOT EXISTS embucket.public_2"])],
)
def test_provide_snowflake_service_configures_container_and_schema(
    monkeypatch: MonkeyPatch, schema: str, expected_queries: list[str]
) -> None:
    """The container gets the login user, an in-memory database volume, and the HTTP port; worker schemas are created."""
    executed: list[str] = []

    def record_query(_self: SnowflakeService, sql: str) -> dict[str, Any]:
        executed.append(sql)
        return {"success": True}

    monkeypatch.setattr(SnowflakeService, "query", record_query)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    container_service = MagicMock()
    container_service.run.return_value.__enter__.return_value = MagicMock(host="127.0.0.1", port=40000)

    with provide_snowflake_service(
        container_service=container_service,
        snowflake_image=DEFAULT_SNOWFLAKE_IMAGE,
        snowflake_user="alice",
        snowflake_password="secret",
        snowflake_account="embucket",
        snowflake_database="embucket",
        snowflake_schema=schema,
        snowflake_warehouse="embucket",
        snowflake_role="sysadmin",
        xdist_snowflake_isolation_level="database",
    ) as service:
        assert service.schema == schema
        assert service.port != 40000

    kwargs = container_service.run.call_args.kwargs
    assert kwargs["container_port"] == SNOWFLAKE_HTTP_PORT
    assert kwargs["env"] == {
        "BUCKET_PORT": "3000",
        "AUTH_DEMO_USER": "alice",
        "AUTH_DEMO_PASSWORD": "secret",
        "VOLUME_TYPE": "memory",
        "VOLUME_DATABASE": "embucket",
    }
    assert executed == expected_queries


def test_snowflake_wire_proxy_gzip_and_rowset_normalization(monkeypatch: MonkeyPatch) -> None:
    """Loopback proxy decompresses gzip payloads, stringifies rowset cells, and closes socket on teardown."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    with FakeEmbucket() as fake:
        fake.rowset_factory = lambda _body: [[1, 2.5, True, False, None, {"a": 1}, [9]]]
        container_service = MagicMock()
        container_service.run.return_value.__enter__.return_value = MagicMock(host="127.0.0.1", port=fake.port)

        with provide_snowflake_service(
            container_service=container_service,
            snowflake_image=DEFAULT_SNOWFLAKE_IMAGE,
            snowflake_user="embucket",
            snowflake_password="embucket",
            snowflake_account="embucket",
            snowflake_database="embucket",
            snowflake_schema="public",
            snowflake_warehouse="embucket",
            snowflake_role="sysadmin",
            xdist_snowflake_isolation_level="database",
            wire_compat=True,
        ) as service:
            proxy_port = service.port
            assert proxy_port != fake.port
            compressed = gzip.compress(json.dumps({"sqlText": "SELECT 42"}).encode("utf-8"))
            status, _headers, body = send_http_request(
                f"{service.endpoint}/queries/v1/query-request?requestId=1",
                method="POST",
                data=compressed,
                headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
                timeout=5.0,
            )
            assert status == 200
            parsed = json.loads(body.decode("utf-8"))
            assert parsed["data"]["rowset"] == [["1", "2.5", "true", "false", None, '{"a": 1}', "[9]"]]
            assert fake.requests[-1][1].get("content-encoding") is None

        with pytest.raises(OSError), socket.create_connection(("127.0.0.1", proxy_port), timeout=1.0):
            pass


def test_snowflake_wire_proxy_disabled_preserves_raw_rowset(monkeypatch: MonkeyPatch) -> None:
    """``wire_compat=False`` forwards requests straight to the container without stringifying rowset cells."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    with FakeEmbucket() as fake:
        fake.rowset_factory = lambda _body: [[1, 2.5, True, False, None, {"a": 1}, [9]]]
        container_service = MagicMock()
        container_service.run.return_value.__enter__.return_value = MagicMock(host="127.0.0.1", port=fake.port)

        with provide_snowflake_service(
            container_service=container_service,
            snowflake_image=DEFAULT_SNOWFLAKE_IMAGE,
            snowflake_user="embucket",
            snowflake_password="embucket",
            snowflake_account="embucket",
            snowflake_database="embucket",
            snowflake_schema="public",
            snowflake_warehouse="embucket",
            snowflake_role="sysadmin",
            xdist_snowflake_isolation_level="database",
            wire_compat=False,
        ) as service:
            assert service.port == fake.port
            raw = service.query("SELECT 1")
            assert raw["data"]["rowset"] == [[1, 2.5, True, False, None, {"a": 1}, [9]]]


def test_snowflake_wire_proxy_lexical_bindings_and_types(monkeypatch: MonkeyPatch) -> None:
    """Proxy expands only unquoted ``?`` placeholders across lexical boundaries and all Snowflake binding types."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    with FakeEmbucket() as fake:
        container_service = MagicMock()
        container_service.run.return_value.__enter__.return_value = MagicMock(host="127.0.0.1", port=fake.port)
        with provide_snowflake_service(
            container_service=container_service,
            snowflake_image=DEFAULT_SNOWFLAKE_IMAGE,
            snowflake_user="embucket",
            snowflake_password="embucket",
            snowflake_account="embucket",
            snowflake_database="embucket",
            snowflake_schema="public",
            snowflake_warehouse="embucket",
            snowflake_role="sysadmin",
            xdist_snowflake_isolation_level="database",
            wire_compat=True,
        ) as service:
            sql_text = "SELECT '?' AS s, 'a\\'?' AS e, \"c?1\", $$?$$, ? -- ?\n, /* ? */ ?, ?, ?, ?, ?, ?, ?"
            bindings = {
                "1": {"type": "TEXT", "value": "O'Reilly"},
                "2": {"type": "FIXED", "value": "-19"},
                "3": {"type": "REAL", "value": "3.25"},
                "4": {"type": "BOOLEAN", "value": True},
                "5": {"type": "BOOLEAN", "value": "false"},
                "6": {"type": "NULL", "value": None},
                "7": {"type": "BINARY", "value": "deadbeef"},
                "8": {"type": "TEXT", "value": "hi"},
            }
            payload = json.dumps({"sqlText": sql_text, "bindings": bindings}).encode("utf-8")
            status, _body = http_request(
                f"{service.endpoint}/queries/v1/query-request?requestId=2",
                method="POST",
                data=payload,
                headers={"Content-Type": "application/json"},
                timeout=5.0,
            )
            assert status == 200
            _, _hdrs, upstream_payload = fake.requests[-1]
            assert "bindings" not in upstream_payload
            assert upstream_payload["sqlText"] == (
                "SELECT '?' AS s, 'a\\'?' AS e, \"c?1\", $$?$$, 'O''Reilly' -- ?\n"
                ", /* ? */ -19, 3.25, TRUE, FALSE, NULL, X'DEADBEEF', 'hi'"
            )


@pytest.mark.parametrize(
    ("raw_body", "content_encoding"),
    [
        (b"not-gzip", "gzip"),
        (json.dumps({"sqlText": "SELECT ?", "bindings": {"2": {"type": "FIXED", "value": "1"}}}).encode(), None),
        (json.dumps({"sqlText": "SELECT ?", "bindings": {"1": {"type": "FIXED", "value": "1 OR 1=1"}}}).encode(), None),
        (json.dumps({"sqlText": "SELECT ?", "bindings": {"1": {"type": "REAL", "value": "NaN"}}}).encode(), None),
        (json.dumps({"sqlText": "SELECT ?", "bindings": {"1": {"type": "REAL", "value": "Infinity"}}}).encode(), None),
        (json.dumps({"sqlText": "SELECT ?", "bindings": {"1": {"type": "BINARY", "value": "xyz"}}}).encode(), None),
        (json.dumps({"sqlText": "SELECT ?", "bindings": {"1": {"type": "BOOLEAN", "value": "maybe"}}}).encode(), None),
    ],
)
def test_snowflake_wire_proxy_rejects_malformed_requests(
    monkeypatch: MonkeyPatch, raw_body: bytes, content_encoding: str | None
) -> None:
    """Malformed gzip bodies and invalid/injection-like parameter bindings return HTTP 400 without upstream dispatch."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    with FakeEmbucket() as fake:
        container_service = MagicMock()
        container_service.run.return_value.__enter__.return_value = MagicMock(host="127.0.0.1", port=fake.port)
        with provide_snowflake_service(
            container_service=container_service,
            snowflake_image=DEFAULT_SNOWFLAKE_IMAGE,
            snowflake_user="embucket",
            snowflake_password="embucket",
            snowflake_account="embucket",
            snowflake_database="embucket",
            snowflake_schema="public",
            snowflake_warehouse="embucket",
            snowflake_role="sysadmin",
            xdist_snowflake_isolation_level="database",
            wire_compat=True,
        ) as service:
            headers: dict[str, str] = {"Content-Type": "application/json"}
            if content_encoding is not None:
                headers["Content-Encoding"] = content_encoding
            status, _headers, body = send_http_request(
                f"{service.endpoint}/queries/v1/query-request?requestId=3",
                method="POST",
                data=raw_body,
                headers=headers,
                timeout=5.0,
            )
            assert status == 400
            assert json.loads(body.decode("utf-8"))["success"] is False
            assert fake.requests == []


@pytest.mark.parametrize(("env_val", "expected"), [(None, True), ("0", False), ("false", False), ("true", True)])
def test_snowflake_wire_compat_fixture(monkeypatch: MonkeyPatch, env_val: str | None, expected: bool) -> None:
    """Verify ``snowflake_wire_compat`` reads ``SNOWFLAKE_WIRE_COMPAT`` with default True."""
    if env_val is None:
        monkeypatch.delenv("SNOWFLAKE_WIRE_COMPAT", raising=False)
    else:
        monkeypatch.setenv("SNOWFLAKE_WIRE_COMPAT", env_val)
    assert unwrap_fixture(snowflake_wire_compat)() is expected


def test_provide_snowflake_service_rejects_invalid_identifiers() -> None:
    """Database and schema names are validated before the container starts."""
    container_service = MagicMock()
    with (
        pytest.raises(ValueError, match="Invalid Snowflake identifier"),
        provide_snowflake_service(
            container_service=container_service,
            snowflake_image=DEFAULT_SNOWFLAKE_IMAGE,
            snowflake_user="embucket",
            snowflake_password="embucket",
            snowflake_account="embucket",
            snowflake_database="embucket",
            snowflake_schema="bad-schema; DROP",
            snowflake_warehouse="embucket",
            snowflake_role="sysadmin",
            xdist_snowflake_isolation_level="database",
        ),
    ):
        pass
    container_service.run.assert_not_called()


def test_snowflake_contract_fixtures(monkeypatch: MonkeyPatch) -> None:
    """Verify default values of Snowflake image, credentials, schema, wire_compat, and isolation fixtures."""
    for var in (
        "PYTEST_XDIST_WORKER",
        "SNOWFLAKE_IMAGE",
        "SNOWFLAKE_USER",
        "SNOWFLAKE_PASSWORD",
        "SNOWFLAKE_ACCOUNT",
        "SNOWFLAKE_DATABASE",
        "SNOWFLAKE_SCHEMA",
        "SNOWFLAKE_WAREHOUSE",
        "SNOWFLAKE_ROLE",
        "SNOWFLAKE_WIRE_COMPAT",
    ):
        monkeypatch.delenv(var, raising=False)

    isolation_level = unwrap_fixture(snowflake.xdist_snowflake_isolation_level)()
    assert unwrap_fixture(snowflake.snowflake_image)() == DEFAULT_SNOWFLAKE_IMAGE
    assert unwrap_fixture(snowflake.snowflake_user)() == "embucket"
    assert unwrap_fixture(snowflake.snowflake_password)() == "embucket"
    assert unwrap_fixture(snowflake.snowflake_account)() == "embucket"
    assert unwrap_fixture(snowflake.snowflake_database)(isolation_level) == "embucket"
    assert unwrap_fixture(snowflake.snowflake_schema)(isolation_level) == "public"
    assert unwrap_fixture(snowflake.snowflake_warehouse)() == "embucket"
    assert unwrap_fixture(snowflake.snowflake_role)() == "sysadmin"
    assert unwrap_fixture(snowflake_wire_compat)() is True
    assert isolation_level == "database"


@pytest.mark.parametrize(
    ("worker", "isolation_level", "env_db", "env_schema", "expected_db", "expected_schema"),
    [
        (None, "database", None, None, "embucket", "public"),
        (None, "database", "", None, "embucket", "public"),
        (None, "database", "   ", None, "embucket", "public"),
        (None, "database", "custom_db", "analytics", "custom_db", "analytics"),
        ("gw2", "database", None, None, "embucket_2", "public_2"),
        ("gw2", "database", "", None, "embucket_2", "public_2"),
        ("gw2", "database", None, "analytics", "embucket_2", "analytics"),
        ("gw2", "database", "warehouse", None, "warehouse_2", "public_2"),
        ("gw2", "server", None, None, "embucket", "public"),
        ("gw2", "server", "warehouse", "analytics", "warehouse", "analytics"),
    ],
)
def test_snowflake_database_and_schema_fixture_isolation(
    monkeypatch: MonkeyPatch,
    worker: str | None,
    isolation_level: XdistIsolationLevel,
    env_db: str | None,
    env_schema: str | None,
    expected_db: str,
    expected_schema: str,
) -> None:
    """Verify ``snowflake_database`` and ``snowflake_schema`` isolation and explicit env overrides."""
    if worker is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    if env_db is None:
        monkeypatch.delenv("SNOWFLAKE_DATABASE", raising=False)
    else:
        monkeypatch.setenv("SNOWFLAKE_DATABASE", env_db)
    if env_schema is None:
        monkeypatch.delenv("SNOWFLAKE_SCHEMA", raising=False)
    else:
        monkeypatch.setenv("SNOWFLAKE_SCHEMA", env_schema)

    assert unwrap_fixture(snowflake_database)(isolation_level) == expected_db
    assert unwrap_fixture(snowflake_schema)(isolation_level) == expected_schema


def test_snowflake_xdist_server_override_inprocess(pytester: pytest.Pytester, monkeypatch: MonkeyPatch) -> None:
    """Overriding ``xdist_snowflake_isolation_level`` to ``server`` injects into both database and schema fixtures."""
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    monkeypatch.delenv("SNOWFLAKE_DATABASE", raising=False)
    monkeypatch.delenv("SNOWFLAKE_SCHEMA", raising=False)
    pytester.makepyfile("""
    import pytest

    pytest_plugins = ["pytest_databases.docker.snowflake"]

    @pytest.fixture(scope="session")
    def xdist_snowflake_isolation_level():
        return "server"

    def test_server_override(snowflake_database, snowflake_schema):
        assert snowflake_database == "embucket"
        assert snowflake_schema == "public"
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize("schema", ["analytics", "public"])
def test_provide_snowflake_service_xdist_database_bootstrap_uses_lock(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
    schema: str,
) -> None:
    """Under xdist ``database`` mode, bootstrap seeds ``embucket`` and serializes DDL inside ``container_file_lock``."""
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    lock_calls: list[tuple[object, str, Path | str | None]] = []
    lock_states: list[bool] = []
    lock_held = False

    @contextmanager
    def tracked_lock(
        container: object,
        lock_name: str,
        *,
        lock_dir: Path | str | None = None,
        timeout: float = 180.0,
    ) -> Generator[None, None, None]:
        nonlocal lock_held
        lock_calls.append((container, lock_name, lock_dir))
        with real_container_file_lock(container, lock_name, lock_dir=lock_dir, timeout=timeout):
            lock_held = True
            try:
                yield
            finally:
                lock_held = False

    monkeypatch.setattr(snowflake, "container_file_lock", tracked_lock)

    with FakeEmbucket() as fake:
        container_handle = MagicMock(id="cid-bootstrap")
        container_service = MagicMock()
        container_service.temp_dir = tmp_path
        container_service.run.return_value.__enter__.return_value = MagicMock(
            host="127.0.0.1", port=fake.port, container=container_handle
        )

        def record_lock_responder(path: str, _payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            lock_states.append(lock_held)
            return 200, {"success": True, "data": {"rowset": [[1]]}}

        fake.responder = record_lock_responder

        with provide_snowflake_service(
            container_service=container_service,
            snowflake_image=DEFAULT_SNOWFLAKE_IMAGE,
            snowflake_user="embucket",
            snowflake_password="embucket",
            snowflake_account="embucket",
            snowflake_database="embucket_1",
            snowflake_schema=schema,
            snowflake_warehouse="embucket",
            snowflake_role="sysadmin",
            xdist_snowflake_isolation_level="database",
            wire_compat=False,
        ) as service:
            assert service.database == "embucket_1"
            assert service.schema == schema
            assert service._token is None

    run_kwargs = container_service.run.call_args.kwargs
    assert run_kwargs["env"]["VOLUME_DATABASE"] == "embucket"
    assert lock_calls == [(container_handle, "{container_id}_snowflake_bootstrap.lock", tmp_path)]
    assert (tmp_path / "cid-bootstrap_snowflake_bootstrap.lock").exists()

    login_req = fake.requests[0]
    login_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(login_req[0]).query)
    assert login_qs["databaseName"] == ["embucket"]
    assert login_qs["schemaName"] == ["public"]

    sql_statements = [req[2]["sqlText"] for req in fake.requests[1:]]
    assert sql_statements == [
        "CREATE DATABASE IF NOT EXISTS embucket_1 EXTERNAL_VOLUME = 'embucket'",
        f"CREATE SCHEMA IF NOT EXISTS embucket_1.{schema}",
    ]
    assert lock_states == [True, True]


def test_snowflake_service_live(pytester: pytest.Pytester, monkeypatch: MonkeyPatch) -> None:
    """``snowflake_service`` starts Embucket, logs in, and runs SQL in the default database and schema."""
    for var in (
        "PYTEST_XDIST_WORKER",
        "SNOWFLAKE_SCHEMA",
        "SNOWFLAKE_DATABASE",
        "SNOWFLAKE_USER",
        "SNOWFLAKE_PASSWORD",
    ):
        monkeypatch.delenv(var, raising=False)
    pytester.makepyfile("""
    pytest_plugins = ["pytest_databases.docker.snowflake"]

    def test_service(snowflake_service) -> None:
        assert snowflake_service.query("SELECT 1")["data"]["rowset"] == [["1"]]
        context = snowflake_service.query("SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()")
        assert context["data"]["rowset"] == [["embucket", "public"]]
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


@pytest.mark.xdist_group(name="snowflake_nested_xdist")
def test_snowflake_service_live_xdist_database_isolation(pytester: pytest.Pytester, monkeypatch: MonkeyPatch) -> None:
    """Under xdist with ``database`` isolation, workers share one container and query their own database and schema."""
    monkeypatch.delenv("SNOWFLAKE_DATABASE", raising=False)
    monkeypatch.delenv("SNOWFLAKE_SCHEMA", raising=False)
    monkeypatch.setenv("SNOWFLAKE_RECORD_DIR", str(pytester.path))
    pytester.makepyfile("""
    import json
    import os
    from pathlib import Path

    import pytest

    pytest_plugins = ["pytest_databases.docker.snowflake"]

    @pytest.mark.parametrize("case", [0, 1])
    def test_isolation(snowflake_service, case) -> None:
        worker_id = os.environ["PYTEST_XDIST_WORKER"]
        worker_num = int(worker_id.removeprefix("gw"))
        database = f"embucket_{worker_num}"
        schema = f"public_{worker_num}"
        assert snowflake_service.database == database
        assert snowflake_service.schema == schema
        context = snowflake_service.query("SELECT CURRENT_DATABASE(), CURRENT_SCHEMA()")
        assert context["data"]["rowset"] == [[database, schema]]
        snowflake_service.query(f"CREATE TABLE IF NOT EXISTS marker_{case} (worker VARCHAR)")
        snowflake_service.query(f"INSERT INTO marker_{case} VALUES ('{worker_id}')")
        rows = snowflake_service.query(f"SELECT worker FROM {database}.{schema}.marker_{case}")["data"]["rowset"]
        assert rows == [[worker_id]]
        record = {"container_id": snowflake_service.container.id, "database": database, "schema": schema}
        path = Path(os.environ["SNOWFLAKE_RECORD_DIR"]) / f"snowflake-{worker_id}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "--dist=load", "-vv")
    result.assert_outcomes(passed=2)
    records = [json.loads(path.read_text(encoding="utf-8")) for path in pytester.path.glob("snowflake-gw*.json")]
    assert len(records) == 2
    assert {record["database"] for record in records} == {"embucket_0", "embucket_1"}
    assert {record["schema"] for record in records} == {"public_0", "public_1"}
    assert len({record["container_id"] for record in records}) == 1


def test_snowflake_all_fixtures_inprocess(pytester: pytest.Pytester, monkeypatch: MonkeyPatch) -> None:
    """Verify Snowflake config and service fixtures execute in-process with mocked provider."""
    for env_var in (
        "SNOWFLAKE_IMAGE",
        "SNOWFLAKE_USER",
        "SNOWFLAKE_PASSWORD",
        "SNOWFLAKE_ACCOUNT",
        "SNOWFLAKE_DATABASE",
        "SNOWFLAKE_SCHEMA",
        "SNOWFLAKE_WAREHOUSE",
        "SNOWFLAKE_ROLE",
        "SNOWFLAKE_WIRE_COMPAT",
        "SNOWFLAKE_PORT",
        "SNOWFLAKE_STARTUP_TIMEOUT",
        "SNOWFLAKE_MEM_LIMIT",
        "SNOWFLAKE_PLATFORM",
    ):
        monkeypatch.delenv(env_var, raising=False)
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest
    from pytest_databases.docker.snowflake import snowflake_database, snowflake_schema

    pytest_plugins = ["pytest_databases.docker.snowflake"]

    @pytest.fixture(scope="session")
    def container_service() -> MagicMock:
        return MagicMock()

    def test_fixtures(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
        mock_svc = MagicMock()
        captured_kwargs = {}

        @contextmanager
        def fake_svc(*args, **kwargs):
            captured_kwargs.update(kwargs)
            yield mock_svc

        with patch("pytest_databases.docker.snowflake.provide_snowflake_service", side_effect=fake_svc):
            assert request.getfixturevalue("xdist_snowflake_isolation_level") == "database"
            assert request.getfixturevalue("snowflake_image")
            assert request.getfixturevalue("snowflake_user") == "embucket"
            assert request.getfixturevalue("snowflake_password") == "embucket"
            assert request.getfixturevalue("snowflake_account") == "embucket"
            assert request.getfixturevalue("snowflake_database") == "embucket"
            assert request.getfixturevalue("snowflake_schema") == "public"
            assert request.getfixturevalue("snowflake_warehouse") == "embucket"
            assert request.getfixturevalue("snowflake_role") == "sysadmin"
            assert request.getfixturevalue("snowflake_wire_compat") is True
            assert request.getfixturevalue("snowflake_port") is None
            assert request.getfixturevalue("snowflake_startup_timeout") == 90
            assert request.getfixturevalue("snowflake_tmpfs") is None
            assert request.getfixturevalue("snowflake_mem_limit") is None
            assert request.getfixturevalue("snowflake_env") is None
            assert request.getfixturevalue("snowflake_platform") is None
            assert request.getfixturevalue("snowflake_service") is mock_svc
        assert captured_kwargs["host_port"] is None
        assert captured_kwargs["timeout"] == 90
        assert captured_kwargs["tmpfs"] is None
        assert captured_kwargs["mem_limit"] is None
        assert captured_kwargs["env"] is None
        assert captured_kwargs["platform"] is None

        with patch("pytest_databases.docker.snowflake.get_xdist_worker_num", return_value=2):
            db_fn = getattr(snowflake_database, "__wrapped__", snowflake_database)
            schema_fn = getattr(snowflake_schema, "__wrapped__", snowflake_schema)
            assert db_fn("database") == "embucket_2"
            assert schema_fn("database") == "public_2"
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_fn", "expected"),
    [
        pytest.param("SNOWFLAKE_PORT", None, snowflake_port, None, id="port-unset"),
        pytest.param("SNOWFLAKE_PORT", "   ", snowflake_port, None, id="port-blank"),
        pytest.param("SNOWFLAKE_PORT", " 13000 ", snowflake_port, 13000, id="port-set"),
        pytest.param("SNOWFLAKE_PORT", "0", snowflake_port, ValueError, id="port-zero"),
        pytest.param("SNOWFLAKE_PORT", "abc", snowflake_port, ValueError, id="port-nonint"),
        pytest.param(
            "SNOWFLAKE_STARTUP_TIMEOUT",
            None,
            snowflake_startup_timeout,
            DEFAULT_SNOWFLAKE_STARTUP_TIMEOUT,
            id="timeout-unset",
        ),
        pytest.param(
            "SNOWFLAKE_STARTUP_TIMEOUT",
            "  ",
            snowflake_startup_timeout,
            DEFAULT_SNOWFLAKE_STARTUP_TIMEOUT,
            id="timeout-blank",
        ),
        pytest.param("SNOWFLAKE_STARTUP_TIMEOUT", "145", snowflake_startup_timeout, 145, id="timeout-set"),
        pytest.param("SNOWFLAKE_STARTUP_TIMEOUT", "0", snowflake_startup_timeout, ValueError, id="timeout-zero"),
        pytest.param("SNOWFLAKE_STARTUP_TIMEOUT", "-5", snowflake_startup_timeout, ValueError, id="timeout-negative"),
        pytest.param("SNOWFLAKE_STARTUP_TIMEOUT", "nope", snowflake_startup_timeout, ValueError, id="timeout-nonint"),
        pytest.param("SNOWFLAKE_MEM_LIMIT", None, snowflake_mem_limit, None, id="mem-unset"),
        pytest.param("SNOWFLAKE_MEM_LIMIT", "   ", snowflake_mem_limit, None, id="mem-blank"),
        pytest.param("SNOWFLAKE_MEM_LIMIT", " 2g ", snowflake_mem_limit, "2g", id="mem-set"),
        pytest.param("SNOWFLAKE_PLATFORM", None, snowflake_platform, None, id="platform-unset"),
        pytest.param("SNOWFLAKE_PLATFORM", "   ", snowflake_platform, None, id="platform-blank"),
        pytest.param("SNOWFLAKE_PLATFORM", " linux/arm64 ", snowflake_platform, "linux/arm64", id="platform-set"),
    ],
)
def test_snowflake_tuning_fixtures_and_forwarding(
    monkeypatch: MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_fn: Any,
    expected: object,
) -> None:
    """Verify Snowflake tuning fixtures parse env overrides and forward normalized options to ContainerService.run."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    unwrapped = unwrap_fixture(fixture_fn)
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            unwrapped()
        return
    assert unwrapped() == expected
    assert unwrap_fixture(snowflake_tmpfs)() is None
    assert unwrap_fixture(snowflake_env)() is None

    monkeypatch.setattr(snowflake, "get_xdist_worker_num", lambda: None)
    mock_container = MagicMock()
    container_service = MagicMock()
    container_service.run.return_value.__enter__.return_value = MagicMock(
        host="127.0.0.1",
        port=13000,
        container=mock_container,
    )

    service_gen: Any = unwrap_fixture(snowflake_service)(
        container_service,
        DEFAULT_SNOWFLAKE_IMAGE,
        "embucket",
        "embucket",
        "embucket",
        "embucket",
        "public",
        "embucket",
        "sysadmin",
        "database",
        False,
        13000,
        145,
        {"/var/lib/embucket": "size=32m"},
        "2g",
        MappingProxyType({"RUST_LOG": "debug", "VOLUME_TYPE": "custom"}),
        "linux/arm64",
    )
    svc = next(service_gen)
    assert svc.port == 13000
    with pytest.raises(StopIteration):
        next(service_gen)

    run_kwargs = container_service.run.call_args.kwargs
    assert run_kwargs["host_port"] == 13000
    assert run_kwargs["timeout"] == 145
    assert run_kwargs["tmpfs"] == {"/var/lib/embucket": "size=32m"}
    assert run_kwargs["mem_limit"] == "2g"
    assert run_kwargs["platform"] == "linux/arm64"
    assert isinstance(run_kwargs["env"], dict)
    assert run_kwargs["env"]["BUCKET_PORT"] == str(SNOWFLAKE_HTTP_PORT)
    assert run_kwargs["env"]["RUST_LOG"] == "debug"
    assert run_kwargs["env"]["VOLUME_TYPE"] == "custom"


@pytest.mark.parametrize("bad_timeout", [0, -10, True])
def test_provide_snowflake_service_rejects_invalid_timeout(bad_timeout: Any) -> None:
    """Verify provide_snowflake_service rejects non-positive or boolean startup timeouts."""
    container_service = MagicMock()
    with (
        pytest.raises(ValueError, match="timeout must be a positive integer"),
        provide_snowflake_service(
            container_service,
            DEFAULT_SNOWFLAKE_IMAGE,
            "embucket",
            "embucket",
            "embucket",
            "embucket",
            "public",
            "embucket",
            "sysadmin",
            "database",
            timeout=bad_timeout,
        ),
    ):
        pass
    container_service.run.assert_not_called()


def test_snowflake_wire_proxy_patch_and_chunked_request() -> None:
    """Verify _SnowflakeWireHandler forwards PATCH requests and decodes chunked request bodies."""
    seen: list[tuple[str, bytes]] = []

    class _UpstreamHandler(http.server.BaseHTTPRequestHandler):
        def do_PATCH(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            seen.append(("PATCH", self.rfile.read(length)))
            out = b'{"success":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            _ = (code, size)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    up_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    up_thread.start()
    try:
        with snowflake._start_snowflake_wire_proxy("127.0.0.1", int(upstream.server_address[1])) as (host, port):
            conn = http.client.HTTPConnection(host, port, timeout=5.0)
            try:
                conn.putrequest("PATCH", "/session")
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                conn.send(b'b\r\n{"ok":true}\r\n0\r\n\r\n')
                resp = conn.getresponse()
                body = resp.read()
                assert resp.status == 200
                assert json.loads(body) == {"success": True}
            finally:
                conn.close()
            assert seen == [("PATCH", b'{"ok":true}')]
    finally:
        upstream.shutdown()
        upstream.server_close()
        up_thread.join(timeout=5.0)


def test_snowflake_wire_proxy_escapes_backslashes_before_quotes() -> None:
    """Verify TEXT bindings escape backslashes before doubling single quotes."""
    with FakeEmbucket() as fake, snowflake._start_snowflake_wire_proxy("127.0.0.1", fake.port) as (host, port):
        payload = json.dumps({
            "sqlText": "SELECT ?",
            "bindings": {"1": {"type": "TEXT", "value": "C:\\tmp\\O'Brien\\"}},
        }).encode("utf-8")
        status, _body = http_request(
            f"http://{host}:{port}/queries/v1/query-request?requestId=bs",
            method="POST",
            data=payload,
            headers={"Content-Type": "application/json"},
            timeout=5.0,
        )
        assert status == 200
        _, _hdrs, upstream_payload = fake.requests[-1]
        assert upstream_payload["sqlText"] == "SELECT 'C:\\\\tmp\\\\O''Brien\\\\'"


def test_snowflake_wire_proxy_describe_only_short_circuits() -> None:
    """Verify ``describeOnly: True`` returns synthetic metadata with ``arrayBindSupported: False`` without upstream call."""
    with FakeEmbucket() as fake, snowflake._start_snowflake_wire_proxy("127.0.0.1", fake.port) as (host, port):
        payload = json.dumps({
            "sqlText": "INSERT INTO items (id, name) VALUES (?, ?)",
            "describeOnly": True,
        }).encode("utf-8")
        status, body = http_request(
            f"http://{host}:{port}/queries/v1/query-request?requestId=desc",
            method="POST",
            data=payload,
            headers={"Content-Type": "application/json"},
            timeout=5.0,
        )
        assert status == 200
        parsed = json.loads(body.decode("utf-8"))
        assert parsed["success"] is True
        data = parsed["data"]
        assert data["queryId"]
        assert data["sqlState"] == "00000"
        assert data["rowtype"] == []
        assert data["rowset"] == []
        assert data["total"] == 0
        assert data["statementTypeId"] == 0
        assert data["arrayBindSupported"] is False
        assert fake.requests == []


def test_snowflake_wire_proxy_expands_multirow_array_values_bindings() -> None:
    """Verify array-valued ``VALUES`` bindings expand into multi-row SQL literals and reject mismatched lengths."""
    with FakeEmbucket() as fake, snowflake._start_snowflake_wire_proxy("127.0.0.1", fake.port) as (host, port):
        payload = json.dumps({
            "sqlText": "INSERT INTO items (id, label, tag) VALUES (?, ?, ?);",
            "bindings": {
                "1": {"type": "FIXED", "value": ["1", "2"]},
                "2": {"type": "TEXT", "value": ["a\\b", "c'd"]},
                "3": {"type": "TEXT", "value": "shared"},
            },
        }).encode("utf-8")
        status, _body = http_request(
            f"http://{host}:{port}/queries/v1/query-request?requestId=arr1",
            method="POST",
            data=payload,
            headers={"Content-Type": "application/json"},
            timeout=5.0,
        )
        assert status == 200
        _, _hdrs, upstream_payload = fake.requests[-1]
        assert "bindings" not in upstream_payload
        assert upstream_payload["sqlText"] == (
            "INSERT INTO items (id, label, tag) VALUES (1, 'a\\\\b', 'shared'), (2, 'c''d', 'shared');"
        )

        bad_payload = json.dumps({
            "sqlText": "INSERT INTO items (id, label) VALUES (?, ?)",
            "bindings": {
                "1": {"type": "FIXED", "value": ["1", "2"]},
                "2": {"type": "TEXT", "value": ["only-one"]},
            },
        }).encode("utf-8")
        bad_status, bad_body = http_request(
            f"http://{host}:{port}/queries/v1/query-request?requestId=arr2",
            method="POST",
            data=bad_payload,
            headers={"Content-Type": "application/json"},
            timeout=5.0,
        )
        assert bad_status == 400
        assert json.loads(bad_body.decode("utf-8"))["success"] is False


def test_snowflake_wire_proxy_populates_login_response_defaults() -> None:
    """Verify login responses gain default ``masterToken``, validity windows, and ``sessionId`` while keeping explicit values."""
    with FakeEmbucket() as fake, snowflake._start_snowflake_wire_proxy("127.0.0.1", fake.port) as (host, port):
        status, body = http_request(
            f"http://{host}:{port}/session/v1/login-request",
            method="POST",
            data=json.dumps({"data": {"LOGIN_NAME": "u"}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            timeout=5.0,
        )
        assert status == 200
        data = json.loads(body.decode("utf-8"))["data"]
        assert data == {
            "token": "token-1",
            "masterToken": "token-1",
            "masterValidityInSeconds": 3600,
            "validityInSeconds": 3600,
            "sessionId": 1,
        }

        explicit: dict[str, Any] = {
            "success": True,
            "data": {
                "token": "tok",
                "masterToken": "custom-master",
                "masterValidityInSeconds": 7200,
                "validityInSeconds": 1800,
                "sessionId": 42,
            },
        }
        assert snowflake._normalize_snowflake_response(explicit) is False
        assert explicit["data"]["masterToken"] == "custom-master"
        assert explicit["data"]["sessionId"] == 42
