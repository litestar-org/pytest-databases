"""Tests for the clientless PgBouncer container provider."""

from __future__ import annotations

import socket
import struct
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from docker.errors import APIError

from pytest_databases.docker import pgbouncer as pgbouncer_mod
from pytest_databases.docker.pgbouncer import (
    DEFAULT_PGBOUNCER_IMAGE,
    PgBouncerService,
    is_pgbouncer_ready,
    provide_pgbouncer_service,
)
from pytest_databases.docker.postgres import PostgresService
from tests.conftest import assert_plugin_imports_without, unwrap_fixture


def test_plugin_imports_without_pgbouncer(pytester: pytest.Pytester) -> None:
    """Verify ``pytest_databases.docker.pgbouncer`` imports cleanly without PostgreSQL drivers."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.pgbouncer",
        ("psycopg", "asyncpg"),
        expected_attrs=("PgBouncerService", "provide_pgbouncer_service", "pgbouncer_service"),
    )


def _serve_single_ssl_reply(reply: bytes) -> tuple[socket.socket, int, list[bytes], threading.Thread]:
    """Start a loopback TCP listener answering one PostgreSQL ``SSLRequest`` probe."""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    received: list[bytes] = []

    def _run() -> None:
        conn, _ = server.accept()
        with conn:
            received.append(conn.recv(8))
            if reply:
                conn.sendall(reply)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return server, port, received, thread


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        pytest.param(b"N", True, id="ssl-rejected"),
        pytest.param(b"S", True, id="ssl-accepted"),
        pytest.param(b"E", False, id="unexpected-byte"),
        pytest.param(b"", False, id="eof"),
    ],
)
def test_is_pgbouncer_ready_wire_probe(
    monkeypatch: pytest.MonkeyPatch,
    reply: bytes,
    expected: bool,
) -> None:
    """Verify ``is_pgbouncer_ready`` sends the 8-byte SSLRequest and checks for ``b'N'`` or ``b'S'``."""
    monkeypatch.setattr(pgbouncer_mod, "tcp_port_open", lambda *_a, **_kw: True)
    server, port, received, thread = _serve_single_ssl_reply(reply)
    try:
        assert is_pgbouncer_ready("127.0.0.1", port, timeout=2.0) is expected
    finally:
        thread.join(timeout=2.0)
        server.close()
    assert received == [struct.pack("!II", 8, 80877103)]


def test_is_pgbouncer_ready_closed_port() -> None:
    """Verify ``is_pgbouncer_ready`` returns False when the TCP port is not listening."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = int(sock.getsockname()[1])
    assert is_pgbouncer_ready("127.0.0.1", closed_port, timeout=0.5) is False


def test_pgbouncer_service_connection_properties() -> None:
    """Verify ``PgBouncerService`` exposes ``dsn``, ``uri``, ``url``, and ``connection_config``."""
    upstream = PostgresService(
        container=MagicMock(),
        host="127.0.0.1",
        port=5432,
        database="appdb",
        user="postgres",
        password="secret",
    )
    service = PgBouncerService(
        container=MagicMock(),
        host="127.0.0.1",
        port=16432,
        pool_mode="transaction",
        user="postgres",
        password="secret",
        database="appdb",
        upstream=upstream,
    )
    assert service.dsn == "dbname=appdb user=postgres host=127.0.0.1 port=16432 password=secret"
    assert service.uri == "postgresql://postgres:secret@127.0.0.1:16432/appdb"
    assert (
        service.url("postgresql+asyncpg", query={"ssl": "disable"})
        == "postgresql+asyncpg://postgres:secret@127.0.0.1:16432/appdb?ssl=disable"
    )
    assert service.connection_config == {
        "host": "127.0.0.1",
        "port": 16432,
        "user": "postgres",
        "database": "appdb",
        "password": "secret",
    }
    assert service.upstream is upstream


def test_provide_pgbouncer_service_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_pgbouncer_service`` wires session network DNS alias, env, readiness check, and validation."""
    upstream_container = MagicMock()
    upstream = PostgresService(
        container=upstream_container,
        host="127.0.0.1",
        port=15432,
        database="appdb",
        user="pguser",
        password="pgpassword",
    )

    fake_container = MagicMock()
    fake_service = SimpleNamespace(container=fake_container, host="127.0.0.1", port=26432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.ensure_network.return_value = "pytest_databases_pgbouncer-statement_abc"
    docker_service.client.networks.get.return_value.connect.side_effect = APIError(
        "already connected",
        response=MagicMock(status_code=403),
    )
    docker_service.run.return_value = run_ctx

    probed: list[tuple[str, int]] = []

    def _fake_ready(host: str, port: int) -> bool:
        probed.append((host, port))
        return True

    monkeypatch.setattr(pgbouncer_mod, "is_pgbouncer_ready", _fake_ready)

    with provide_pgbouncer_service(
        docker_service,
        upstream,
        pool_mode="statement",
        host_port=26432,
        env={"MAX_CLIENT_CONN": "128"},
    ) as svc:
        assert svc.host == "127.0.0.1"
        assert svc.port == 26432
        assert svc.pool_mode == "statement"
        assert svc.user == "pguser"
        assert svc.password == "pgpassword"
        assert svc.database == "appdb"
        assert svc.upstream is upstream
        check = docker_service.run.call_args.kwargs["check"]
        assert check(fake_service) is True

    assert probed == [("127.0.0.1", 26432)]
    docker_service.ensure_network.assert_called_once_with("pgbouncer-statement")
    docker_service.client.networks.get.return_value.connect.assert_called_once_with(
        upstream_container,
        aliases=["pgbouncer-upstream-statement"],
    )
    run_kwargs = docker_service.run.call_args.kwargs
    assert run_kwargs["image"] == DEFAULT_PGBOUNCER_IMAGE
    assert run_kwargs["container_port"] == 5432
    assert run_kwargs["name"] == "pgbouncer-statement"
    assert run_kwargs["host_port"] == 26432
    assert run_kwargs["network"] == "pytest_databases_pgbouncer-statement_abc"
    assert run_kwargs["env"]["DB_HOST"] == "pgbouncer-upstream-statement"
    assert run_kwargs["env"]["DB_PORT"] == "5432"
    assert run_kwargs["env"]["POOL_MODE"] == "statement"
    assert run_kwargs["env"]["MAX_CLIENT_CONN"] == "128"

    with (
        pytest.raises(ValueError, match="Invalid PgBouncer pool_mode"),
        provide_pgbouncer_service(docker_service, upstream, pool_mode="invalid"),
    ):
        pass


def test_provide_pgbouncer_service_internal_ip_fallback() -> None:
    """Verify ``provide_pgbouncer_service`` falls back to ``internal_ip`` when ``ensure_network`` is unavailable."""
    upstream_container = MagicMock()
    upstream_container.attrs = {"NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.2"}}}}
    upstream = PostgresService(
        container=upstream_container,
        host="127.0.0.1",
        port=15432,
        database="appdb",
        user="pguser",
        password="pgpassword",
    )
    fake_service = SimpleNamespace(container=MagicMock(), host="127.0.0.1", port=26432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    stub_docker = SimpleNamespace(run=MagicMock(return_value=run_ctx))

    with provide_pgbouncer_service(stub_docker, upstream, pool_mode="transaction"):  # type: ignore[arg-type]
        pass

    run_kwargs = stub_docker.run.call_args.kwargs
    assert run_kwargs["network"] is None
    assert run_kwargs["env"]["DB_HOST"] == "172.17.0.2"


def test_service_fixture(pytester: pytest.Pytester) -> None:
    """Verify ``pgbouncer_service`` fronts ``postgres_service`` and answers queries over TCP."""
    pytester.makepyfile("""
    from pytest_databases.docker.pgbouncer import PgBouncerService, is_pgbouncer_ready
    from pytest_databases.embedded._pgwire import run_simple_query

    pytest_plugins = [
        "pytest_databases.docker.postgres",
        "pytest_databases.docker.pgbouncer",
    ]

    def test_pgbouncer_live(pgbouncer_service: PgBouncerService) -> None:
        assert is_pgbouncer_ready(pgbouncer_service.host, pgbouncer_service.port, timeout=2.0) is True
        exit_code, output = run_simple_query(
            pgbouncer_service.host,
            pgbouncer_service.port,
            user=pgbouncer_service.user,
            password=pgbouncer_service.password,
            database=pgbouncer_service.database,
            sql="SELECT 1",
        )
        assert exit_code == 0
        assert output == b"1"
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_pgbouncer_fixture_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify PgBouncer configuration fixtures read defaults and environment variables."""
    monkeypatch.delenv("PGBOUNCER_IMAGE", raising=False)
    monkeypatch.delenv("PGBOUNCER_POOL_MODE", raising=False)
    monkeypatch.delenv("PGBOUNCER_PORT", raising=False)

    assert DEFAULT_PGBOUNCER_IMAGE == "edoburu/pgbouncer:v1.26.1-p1"
    assert unwrap_fixture(pgbouncer_mod.pgbouncer_image)() == "edoburu/pgbouncer:v1.26.1-p1"
    assert unwrap_fixture(pgbouncer_mod.pgbouncer_pool_mode)() == "transaction"
    assert unwrap_fixture(pgbouncer_mod.pgbouncer_port)() is None

    monkeypatch.setenv("PGBOUNCER_IMAGE", "custom/pgbouncer:1.25")
    monkeypatch.setenv("PGBOUNCER_POOL_MODE", "session")
    monkeypatch.setenv("PGBOUNCER_PORT", "16432")
    assert unwrap_fixture(pgbouncer_mod.pgbouncer_image)() == "custom/pgbouncer:1.25"
    assert unwrap_fixture(pgbouncer_mod.pgbouncer_pool_mode)() == "session"
    assert unwrap_fixture(pgbouncer_mod.pgbouncer_port)() == 16432
