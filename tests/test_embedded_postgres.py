"""Tests for the embedded PostgreSQL service."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import socket
import struct
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import filelock
import pytest

import pytest_databases
from pytest_databases import PostgresBackend, PostgresServiceProtocol
from pytest_databases import types as types_mod
from pytest_databases.docker import postgres as docker_pg_mod
from pytest_databases.docker.postgres import (
    ExternalPostgresService,
    PostgresService,
    PostgresTemplateOptions,
    provide_external_postgres_service,
)
from pytest_databases.embedded import _pgwire
from pytest_databases.embedded import postgres as embedded_mod
from pytest_databases.embedded.postgres import (
    EmbeddedPostgresService,
    PostgresBinaries,
    embedded_postgres_database,
    provide_embedded_postgres_service,
    resolve_postgres_binaries,
    start_cluster,
)
from pytest_databases.embedded.postgres import (
    PostgresServiceProtocol as EmbeddedPostgresProtocolExport,
)
from pytest_databases.helpers import simple_string_hash
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Self

    from pytest_databases.types import PostgresXdistIsolationLevel

try:
    resolve_postgres_binaries()
except RuntimeError:
    BINARIES_AVAILABLE = False
else:
    BINARIES_AVAILABLE = True

requires_binaries = pytest.mark.skipif(not BINARIES_AVAILABLE, reason="PostgreSQL server binaries not found")


def _make_bin_dir(root: Path, names: tuple[str, ...]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name in names:
        binary = root / name
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)
    return root


@pytest.fixture
def isolated_discovery(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Hide PATH, ``PG_BIN_DIR``, system directories, and real packages from binary discovery."""
    modules: dict[str, Any] = {}

    def fake_import(name: str) -> Any:
        if name in modules:
            return modules[name]
        raise ImportError(name)

    monkeypatch.delenv("PG_BIN_DIR", raising=False)
    monkeypatch.setattr(embedded_mod.shutil, "which", lambda _name: None)
    monkeypatch.setattr(embedded_mod.importlib, "import_module", fake_import)
    monkeypatch.setattr(embedded_mod, "_SYSTEM_BIN_GLOBS", ())
    return modules


def test_from_directory_makes_pg_ctl_optional(tmp_path: Path) -> None:
    """Verify ``pg_ctl`` is optional and never replaced by another binary."""
    bin_dir = _make_bin_dir(tmp_path / "bin", ("initdb", "postgres"))

    binaries = PostgresBinaries.from_directory(bin_dir)

    assert binaries == PostgresBinaries(initdb=bin_dir / "initdb", postgres=bin_dir / "postgres", pg_ctl=None)


def test_resolve_postgres_binaries_with_explicit_dir(tmp_path: Path) -> None:
    """Verify an explicit directory is used directly."""
    bin_dir = _make_bin_dir(tmp_path / "bin", ("initdb", "postgres", "pg_ctl"))

    assert resolve_postgres_binaries(bin_dir).pg_ctl == bin_dir / "pg_ctl"


def test_resolve_postgres_binaries_explicit_dir_missing_raises(tmp_path: Path) -> None:
    """Verify an explicit directory without the binaries raises instead of searching elsewhere."""
    (tmp_path / "empty").mkdir()

    with pytest.raises(RuntimeError, match=r"PostgreSQL server binaries .* were not found in"):
        resolve_postgres_binaries(tmp_path / "empty")


@pytest.mark.parametrize(
    "module_name",
    ["pgembed._commands", "pgserver._commands", "pgserver.postgres_server"],
)
def test_resolve_postgres_binaries_from_package_submodule(
    tmp_path: Path, isolated_discovery: dict[str, Any], module_name: str
) -> None:
    """Verify the binary path is read from the package submodule that defines it (pgembed 0.2 layout included)."""
    bin_dir = _make_bin_dir(tmp_path / module_name.replace(".", "_"), ("initdb", "postgres", "pg_ctl"))
    package = module_name.split(".", 1)[0]
    isolated_discovery[package] = SimpleNamespace()
    isolated_discovery[module_name] = SimpleNamespace(POSTGRES_BIN_PATH=bin_dir)

    assert resolve_postgres_binaries().postgres == bin_dir / "postgres"


def test_resolve_postgres_binaries_skips_incomplete_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_discovery: dict[str, Any]
) -> None:
    """Verify a candidate without ``postgres`` is skipped and discovery continues to the next one."""
    incomplete = _make_bin_dir(tmp_path / "incomplete", ("initdb",))
    complete = _make_bin_dir(tmp_path / "complete", ("initdb", "postgres"))
    monkeypatch.setenv("PG_BIN_DIR", str(incomplete))
    isolated_discovery["pgembed"] = SimpleNamespace()
    isolated_discovery["pgembed._commands"] = SimpleNamespace(POSTGRES_BIN_PATH=complete)

    assert resolve_postgres_binaries().initdb == complete / "initdb"


def test_resolve_postgres_binaries_missing_raises(isolated_discovery: dict[str, Any]) -> None:
    """Verify discovery raises a hint about the extra when nothing is found."""
    with pytest.raises(RuntimeError, match=r"embedded-postgres"):
        resolve_postgres_binaries()


def test_resolve_postgres_binaries_falls_back_on_import_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_discovery: dict[str, Any]
) -> None:
    """Verify an import-time ``OSError`` (such as ``platformdirs`` ``PermissionError``) falls back to package spec."""
    pkg_root = tmp_path / "pgembed"
    bin_dir = _make_bin_dir(pkg_root / "pginstall" / "bin", ("initdb", "postgres"))

    def failing_import(name: str) -> Any:
        if name.startswith("pgembed"):
            msg = "runtime directory not writable"
            raise PermissionError(msg)
        raise ImportError(name)

    def fake_find_spec(name: str) -> Any:
        if name == "pgembed":
            return SimpleNamespace(submodule_search_locations=[str(pkg_root)])
        return None

    monkeypatch.setattr(embedded_mod.importlib, "import_module", failing_import)
    monkeypatch.setattr(embedded_mod.importlib.util, "find_spec", fake_find_spec)

    assert resolve_postgres_binaries().postgres == bin_dir / "postgres"


def test_embedded_postgres_service_properties(tmp_path: Path) -> None:
    """Verify ``dsn`` and ``connection_config`` carry no password (trust authentication)."""
    service = EmbeddedPostgresService(
        host="127.0.0.1",
        port=5433,
        user="postgres",
        database="app",
        data_dir=tmp_path,
        binaries=PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres"),
    )

    assert service.dsn == "dbname=app user=postgres host=127.0.0.1 port=5433"
    assert service.connection_config == {"host": "127.0.0.1", "port": 5433, "user": "postgres", "database": "app"}
    assert service.uri == "postgresql://postgres@127.0.0.1:5433/app"
    assert (
        service.url("postgresql+psycopg", query={"application_name": "suite"})
        == "postgresql+psycopg://postgres@127.0.0.1:5433/app?application_name=suite"
    )


def test_embedded_postgres_database_default() -> None:
    """Verify ``embedded_postgres_database`` defaults to ``pytest_databases``."""
    assert unwrap_fixture(embedded_postgres_database)() == "pytest_databases"


def _backend(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("!I", len(payload) + 4) + payload


def _data_row(*values: bytes | None) -> bytes:
    body = struct.pack("!H", len(values))
    for value in values:
        body += struct.pack("!i", -1) if value is None else struct.pack("!i", len(value)) + value
    return _backend(b"D", body)


READY = _backend(b"Z", b"I")
AUTH_OK = _backend(b"R", struct.pack("!I", 0))


@pytest.fixture
def fake_backend() -> Any:
    """Serve one connection that answers the startup with ``startup`` and the query with ``reply``.

    Yields:
        A callable starting the server and returning its port and the received frontend messages.
    """
    servers: list[socket.socket] = []

    def serve(startup: bytes, reply: bytes) -> tuple[int, list[bytes]]:
        server = socket.create_server(("127.0.0.1", 0))
        servers.append(server)
        received: list[bytes] = []

        def run() -> None:
            conn, _ = server.accept()
            with conn:
                (length,) = struct.unpack("!I", conn.recv(4))
                received.append(conn.recv(length - 4))
                conn.sendall(startup)
                if reply:
                    received.append(conn.recv(65536))
                    conn.sendall(reply)

        threading.Thread(target=run, daemon=True).start()
        return server.getsockname()[1], received

    yield serve
    for server in servers:
        server.close()


@pytest.mark.parametrize(
    ("startup", "reply", "expected"),
    [
        pytest.param(
            AUTH_OK + _backend(b"S", b"server_version\x0017\x00") + READY,
            _backend(b"T", b"")
            + _data_row(b"a", None, b"1")
            + _data_row(b"b", b"x", b"2")
            + _backend(b"C", b"SELECT 2\x00")
            + READY,
            (0, b"a||1\nb|x|2"),
            id="rows",
        ),
        pytest.param(
            AUTH_OK + READY,
            _backend(b"C", b"CREATE DATABASE\x00") + READY,
            (0, b"CREATE DATABASE"),
            id="command-tag",
        ),
        pytest.param(
            AUTH_OK + READY,
            _backend(b"E", b"SERROR\x00VERROR\x00C42601\x00Msyntax error\x00\x00") + READY,
            (1, b"ERROR:  syntax error"),
            id="sql-error",
        ),
        pytest.param(
            _backend(b"R", struct.pack("!I", 10) + b"SCRAM-SHA-256\x00\x00"),
            b"",
            (2, b"authentication method 10 is not supported; the cluster must use trust auth"),
            id="password-auth-rejected",
        ),
        pytest.param(
            _backend(b"E", b"SFATAL\x00VFATAL\x00Mthe database system is starting up\x00\x00"),
            b"",
            (2, b"FATAL:  the database system is starting up"),
            id="startup-error",
        ),
    ],
)
def test_run_simple_query(
    fake_backend: Callable[[bytes, bytes], tuple[int, list[bytes]]],
    startup: bytes,
    reply: bytes,
    expected: tuple[int, bytes],
) -> None:
    """Verify the wire client renders rows like ``psql -tA`` and maps errors to psql exit codes."""
    port, received = fake_backend(startup, reply)

    result = _pgwire.run_simple_query("127.0.0.1", port, user="postgres", database="app", sql="SELECT 1", timeout=5)

    assert result == expected
    assert b"user\x00postgres\x00database\x00app\x00" in received[0]
    if reply:
        assert received[1].startswith(b"Q") and b"SELECT 1\x00" in received[1]


def test_run_simple_query_connection_refused() -> None:
    """Verify an unreachable server is reported with exit code 2."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    exit_code, output = _pgwire.run_simple_query("127.0.0.1", port, user="postgres", database="x", sql="SELECT 1")

    assert exit_code == 2
    assert f"127.0.0.1:{port}".encode() in output


def _read_frontend_msg(conn: socket.socket) -> tuple[bytes, bytes]:
    header = conn.recv(5)
    (length,) = struct.unpack("!I", header[1:])
    data = bytearray()
    while len(data) < length - 4:
        chunk = conn.recv(length - 4 - len(data))
        if not chunk:
            break
        data.extend(chunk)
    return header[:1], bytes(data)


def _compute_scram_keys(password: str, salt: bytes, auth_msg: bytes) -> tuple[bytes, bytes]:
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 4096)
    ckey = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    csig = hmac.new(hashlib.sha256(ckey).digest(), auth_msg, hashlib.sha256).digest()
    expected_proof = bytes(a ^ b for a, b in zip(ckey, csig, strict=True))
    srv_sig = hmac.new(hmac.new(salted, b"Server Key", hashlib.sha256).digest(), auth_msg, hashlib.sha256).digest()
    return expected_proof, srv_sig


def _serve_scram_server(conn: socket.socket, password: str, *, tamper_server_sig: bool) -> bool:
    conn.sendall(_backend(b"R", struct.pack("!I", 10) + b"SCRAM-SHA-256\x00\x00"))
    kind, init_payload = _read_frontend_msg(conn)
    assert kind == b"p" and init_payload.startswith(b"SCRAM-SHA-256\x00")
    rest = init_payload[len(b"SCRAM-SHA-256\x00") :]
    (cflen,) = struct.unpack("!I", rest[:4])
    client_first_bare = rest[4 : 4 + cflen].decode("ascii")[3:]
    salt = b"0123456789abcdef"
    server_first = f"r={client_first_bare.split('r=', 1)[1]}srvnonce,s={base64.b64encode(salt).decode('ascii')},i=4096"
    conn.sendall(_backend(b"R", struct.pack("!I", 11) + server_first.encode("ascii")))

    kind2, final_msg = _read_frontend_msg(conn)
    assert kind2 == b"p"
    client_final_no_proof, _, proof_b64 = final_msg.decode("ascii").rpartition(",p=")
    auth_msg = f"{client_first_bare},{server_first},{client_final_no_proof}".encode("ascii")
    expected_proof, srv_sig = _compute_scram_keys(password, salt, auth_msg)
    assert base64.b64decode(proof_b64) == expected_proof
    if tamper_server_sig:
        srv_sig = bytes([srv_sig[0] ^ 0xFF, *srv_sig[1:]])
    conn.sendall(_backend(b"R", struct.pack("!I", 12) + f"v={base64.b64encode(srv_sig).decode('ascii')}".encode()))
    if tamper_server_sig:
        return False
    conn.sendall(AUTH_OK + READY)
    return True


@pytest.mark.parametrize(
    ("auth_mode", "password", "tamper_server_sig", "expected"),
    [
        ("cleartext", "s3cr3t", False, (0, b"ok")),
        ("md5", "s3cr3t", False, (0, b"ok")),
        ("scram", "s3cr3t", False, (0, b"ok")),
        ("scram", "s3cr3t", True, (2, b"SCRAM-SHA-256 server signature verification failed")),
        ("scram_plus_only", "s3cr3t", False, (2, b"SCRAM-SHA-256 not offered by server (offered: SCRAM-SHA-256-PLUS)")),
        ("gss", "s3cr3t", False, (2, b"authentication method 7 is not supported")),
    ],
)
def test_run_simple_query_password_authentication_modes(
    auth_mode: str,
    password: str,
    tamper_server_sig: bool,
    expected: tuple[int, bytes],
) -> None:
    """Verify cleartext, MD5, and RFC 5802 SCRAM-SHA-256 authentication handshakes in _pgwire."""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]

    def _serve_auth() -> None:
        conn, _ = server.accept()
        with conn:
            (slen,) = struct.unpack("!I", conn.recv(4))
            conn.recv(slen - 4)
            if auth_mode == "cleartext":
                conn.sendall(_backend(b"R", struct.pack("!I", 3)))
                kind, pw_payload = _read_frontend_msg(conn)
                assert kind == b"p" and pw_payload == password.encode() + b"\x00"
                conn.sendall(AUTH_OK + READY)
            elif auth_mode == "md5":
                salt = b"abcd"
                conn.sendall(_backend(b"R", struct.pack("!I", 5) + salt))
                kind, pw_payload = _read_frontend_msg(conn)
                inner = hashlib.md5((password + "appuser").encode(), usedforsecurity=False).hexdigest()
                expected_md5 = "md5" + hashlib.md5(inner.encode() + salt, usedforsecurity=False).hexdigest()
                assert kind == b"p" and pw_payload == expected_md5.encode() + b"\x00"
                conn.sendall(AUTH_OK + READY)
            elif auth_mode == "scram":
                if not _serve_scram_server(conn, password, tamper_server_sig=tamper_server_sig):
                    return
            elif auth_mode == "scram_plus_only":
                conn.sendall(_backend(b"R", struct.pack("!I", 10) + b"SCRAM-SHA-256-PLUS\x00\x00"))
                return
            else:
                conn.sendall(_backend(b"R", struct.pack("!I", 7)))
                return

            qkind, _qbody = _read_frontend_msg(conn)
            assert qkind == b"Q"
            conn.sendall(_data_row(b"ok") + _backend(b"C", b"SELECT 1\x00") + READY)
            _read_frontend_msg(conn)

    thread = threading.Thread(target=_serve_auth, daemon=True)
    thread.start()
    try:
        result = _pgwire.run_simple_query(
            "127.0.0.1",
            port,
            user="appuser",
            database="app",
            sql="SELECT 'ok'",
            password=password,
            timeout=5,
        )
    finally:
        thread.join(timeout=2)
        server.close()

    assert result == expected


def test_start_cluster_timeout_reports_last_result_and_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify a readiness timeout names the last query result and includes the server log tail."""
    (tmp_path / "postgresql.log").write_text("LOG:  database system is ready to accept connections\n")
    process = MagicMock()
    process.poll.return_value = None
    monkeypatch.setattr(embedded_mod.subprocess, "Popen", MagicMock(return_value=process))
    monkeypatch.setattr(embedded_mod, "tcp_port_open", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(embedded_mod, "run_simple_query", lambda *_args, **_kwargs: (2, b"FATAL:  role does not exist"))
    binaries = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres")

    with pytest.raises(TimeoutError) as excinfo:
        start_cluster(binaries, tmp_path, port=54321, startup_timeout=0.3)

    message = str(excinfo.value)
    assert "exit 2" in message
    assert "role does not exist" in message
    assert "ready to accept connections" in message
    process.send_signal.assert_called_once()


def test_provide_registers_and_unregisters_its_own_exit_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify each service unregisters exactly the handler it registered, leaving other services protected."""
    registered: list[Any] = []
    unregistered: list[Any] = []
    stopped: list[Any] = []
    monkeypatch.setattr(embedded_mod.atexit, "register", registered.append)
    monkeypatch.setattr(embedded_mod.atexit, "unregister", unregistered.append)
    monkeypatch.setattr(embedded_mod, "init_cluster", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(embedded_mod, "start_cluster", lambda *_args, **_kwargs: (MagicMock(), 55432))
    monkeypatch.setattr(embedded_mod, "stop_cluster", lambda *args, **_kwargs: stopped.append(args[1]))
    binaries = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres")

    with (
        provide_embedded_postgres_service(binaries=binaries, data_dir=tmp_path / "a"),
        provide_embedded_postgres_service(binaries=binaries, data_dir=tmp_path / "b"),
    ):
        assert len(registered) == 2
        assert registered[0] is not registered[1]

    assert unregistered == [registered[1], registered[0]]
    assert stopped == [tmp_path / "b", tmp_path / "a"]


def test_shared_cluster_ignores_state_of_dead_postmaster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify recorded state is discarded when its PID is gone, even if something listens on the port."""
    finished = subprocess.Popen([sys.executable, "-c", ""])
    finished.wait()
    probes: list[int] = []

    def fake_query(host: str, port: int, **_kwargs: Any) -> tuple[int, bytes]:
        probes.append(port)
        return 0, b"1"

    monkeypatch.setattr(embedded_mod, "run_simple_query", fake_query)
    cluster = embedded_mod._SharedCluster(
        tmp_path,
        worker_id="gw0",
        binaries=PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres"),
        user="postgres",
        port=0,
    )
    state_file = tmp_path / "embedded_postgres_cluster.json"
    state_file.write_text(embedded_mod.json.dumps({"host": "127.0.0.1", "port": 5432, "pid": finished.pid}))

    assert cluster._read_live_state() is None
    assert probes == []


def test_plugin_imports_without_pgembed(pytester: pytest.Pytester) -> None:
    """Verify ``pytest_databases.embedded.postgres`` imports cleanly when ``pgembed`` and ``pgserver`` are absent."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.embedded.postgres",
        ("pgembed", "pgserver"),
        expected_attrs=("EmbeddedPostgresService", "provide_embedded_postgres_service", "embedded_postgres_service"),
    )


EMBEDDED_ISOLATION_TESTS = """
import os

import pytest
from pytest_databases.embedded.postgres import EmbeddedPostgresService

pytest_plugins = ["pytest_databases.embedded.postgres"]

@pytest.fixture(scope="session")
def xdist_embedded_postgres_isolation_level():
    return "{isolation}"

@pytest.fixture(scope="session")
def embedded_postgres_template_setup():
    return [
        "CREATE TABLE users (id serial PRIMARY KEY, name text NOT NULL)",
        "INSERT INTO users (name) VALUES ('alice'), ('bob')",
    ]

def run(service, sql):
    exit_code, output = service.exec_sql(sql)
    assert exit_code == 0, output
    return output.decode()

def _check(service: EmbeddedPostgresService) -> None:
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    assert service.database == ("pytest_databases" if worker is None else f"pytest_databases_{{worker[2:]}}")
    assert run(service, "SELECT current_database()") == service.database
    seeded = run(service, "SELECT count(*) FROM pg_tables WHERE tablename = 'users'")
    assert seeded == ("1" if "{isolation}" == "template" else "0")
    if seeded == "1":
        assert run(service, "SELECT count(*) FROM users WHERE name IN ('alice', 'bob')") == "2"
    run(service, "CREATE TABLE IF NOT EXISTS scratch (id int)")

def test_one(embedded_postgres_service: EmbeddedPostgresService) -> None:
    _check(embedded_postgres_service)

def test_two(embedded_postgres_service: EmbeddedPostgresService) -> None:
    _check(embedded_postgres_service)
"""


@requires_binaries
@pytest.mark.parametrize(
    ("isolation", "args"),
    [
        pytest.param("template", ("-n", "2"), id="template-xdist"),
        pytest.param("database", ("-n", "2"), id="database-xdist"),
        pytest.param("template", (), id="template-no-xdist"),
    ],
)
def test_embedded_postgres_service_live(pytester: pytest.Pytester, isolation: str, args: tuple[str, ...]) -> None:
    """Verify a real embedded cluster isolates databases per worker and is stopped and removed afterwards."""
    pytester.makepyfile(EMBEDDED_ISOLATION_TESTS.format(isolation=isolation))

    result = pytester.runpytest_subprocess("-p", "pytest_databases.embedded.postgres", *args)

    result.assert_outcomes(passed=2)
    leftovers = [*pytester.path.rglob("embedded_postgres_cluster.json"), *pytester.path.rglob("embedded_postgres_data")]
    assert leftovers == []


def test_embedded_postgres_cluster_lifecycle_and_helpers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify init_cluster, start_cluster, stop_cluster, and helper error branches."""

    bins = PostgresBinaries(
        initdb=tmp_path / "initdb",
        postgres=tmp_path / "postgres",
        pg_ctl=tmp_path / "pg_ctl",
    )
    data_dir = tmp_path / "data"

    monkeypatch.setattr(
        "pytest_databases.embedded.postgres.subprocess.run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stderr=b"", stdout=""),
    )
    embedded_mod.init_cluster(bins, data_dir)
    assert "fsync = off" in (data_dir / "postgresql.conf").read_text(encoding="utf-8")

    (data_dir / "PG_VERSION").write_text("17", encoding="utf-8")
    embedded_mod.init_cluster(bins, data_dir)

    fail_dir = tmp_path / "fail_data"
    monkeypatch.setattr(
        "pytest_databases.embedded.postgres.subprocess.run",
        lambda *_a, **_kw: SimpleNamespace(returncode=1, stderr=b"initdb boom"),
    )
    with pytest.raises(RuntimeError, match="initdb boom"):
        embedded_mod.init_cluster(bins, fail_dir)

    monkeypatch.setattr("pytest_databases.embedded.postgres.time.sleep", lambda _: None)
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    fake_proc.pid = 12345
    monkeypatch.setattr("pytest_databases.embedded.postgres.subprocess.Popen", lambda *_a, **_kw: fake_proc)
    monkeypatch.setattr("pytest_databases.embedded.postgres.tcp_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr("pytest_databases.embedded.postgres.run_simple_query", lambda *_a, **_kw: (0, b"1"))
    proc, port = start_cluster(bins, data_dir, port=0)
    assert proc is fake_proc
    assert port > 0

    exited_proc = MagicMock()
    exited_proc.poll.return_value = 1
    exited_proc.returncode = 1
    monkeypatch.setattr("pytest_databases.embedded.postgres.subprocess.Popen", lambda *_a, **_kw: exited_proc)
    with pytest.raises(RuntimeError, match="exited with code 1"):
        start_cluster(bins, data_dir, port=0)

    (data_dir / "postmaster.pid").write_text("99999\n", encoding="utf-8")
    monkeypatch.setattr(
        "pytest_databases.embedded.postgres.subprocess.run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr("pytest_databases.embedded.postgres.os.kill", lambda *_a, **_kw: None)
    times = iter([0.0, 0.1, 20.0])
    monkeypatch.setattr("pytest_databases.embedded.postgres.time.monotonic", lambda: next(times, 20.0))
    embedded_mod.stop_cluster(bins, data_dir, process=None, timeout=1.0)
    embedded_mod.stop_cluster(bins, data_dir, process=fake_proc, timeout=1.0)

    stub_proc = MagicMock()
    stub_proc.poll.return_value = None
    stub_proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="pg", timeout=1.0), 0]
    embedded_mod._terminate(stub_proc, timeout=1.0)
    stub_proc.kill.assert_called_once()

    assert embedded_mod._log_tail(tmp_path / "missing.log") == "<no server log>"
    assert embedded_mod._postmaster_pid(tmp_path / "missing_dir") is None


def test_embedded_postgres_shared_cluster_and_prepare_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _SharedCluster live state / cleanup and _prepare_database / _create_database branches."""

    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres", pg_ctl=None)
    monkeypatch.setattr("pytest_databases.embedded.postgres.init_cluster", lambda *_a, **_kw: None)
    fake_proc = MagicMock(pid=4321)
    fake_proc.poll.return_value = 0
    monkeypatch.setattr("pytest_databases.embedded.postgres.start_cluster", lambda *_a, **_kw: (fake_proc, 55432))
    monkeypatch.setattr("pytest_databases.embedded.postgres.stop_cluster", lambda *_a, **_kw: None)
    monkeypatch.setattr("pytest_databases.embedded.postgres.os.kill", lambda *_a, **_kw: None)
    monkeypatch.setattr("pytest_databases.embedded.postgres.run_simple_query", lambda *_a, **_kw: (0, b"1"))

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    with embedded_mod._SharedCluster(shared_dir, worker_id="gw0", binaries=bins, user="postgres", port=0) as svc1:
        assert svc1.port == 55432
        with embedded_mod._SharedCluster(shared_dir, worker_id="gw1", binaries=bins, user="postgres", port=0) as svc2:
            assert svc2.port == 55432

    assert svc1._run_sql("postgres", "SELECT 1") == (0, b"1")
    monkeypatch.setattr(svc1, "ensure_template", lambda *_a, **_kw: "tmpl_1")
    monkeypatch.setattr(svc1, "create_worker_database_from_template", lambda *_a, **_kw: None)
    monkeypatch.setattr(svc1, "drop_database_force", lambda *_a, **_kw: None)

    prepared_tmpl = embedded_mod._prepare_database(
        svc1,
        db_name="w_db",
        isolation="template",
        template_name="tmpl",
        template_setup=None,
        fingerprint_sources=(),
        lock_dir=None,
    )
    assert prepared_tmpl.database == "w_db"

    prepared_db = embedded_mod._prepare_database(
        svc1,
        db_name="w_db2",
        isolation="database",
        template_name="tmpl",
        template_setup=None,
        fingerprint_sources=(),
        lock_dir=None,
    )
    assert prepared_db.database == "w_db2"

    monkeypatch.setattr(svc1, "exec_sql", lambda *_a, **_kw: (1, b"create failed"))
    with pytest.raises(RuntimeError, match="create failed"):
        embedded_mod._create_database(svc1, "bad_db")

    monkeypatch.setattr("pytest_databases.embedded.postgres._create_database", lambda *_a, **_kw: None)
    with provide_embedded_postgres_service(binaries=bins, database="custom_db", cleanup_mode="delete") as provided:
        assert provided.database == "custom_db"

    cluster_err = embedded_mod._SharedCluster(shared_dir, worker_id="gw9", binaries=bins, user="postgres", port=0)
    monkeypatch.setattr(cluster_err, "_provision", MagicMock(side_effect=RuntimeError("boom")))
    with pytest.raises(RuntimeError, match="boom"), cluster_err:
        pass

    cluster_err._state_file.write_text('{"pid": "bad"}', encoding="utf-8")
    assert cluster_err._read_live_state() is None
    cluster_err._state_file.write_text("not-json", encoding="utf-8")
    cluster_err._stop_recorded_cluster()

    assert embedded_mod._version_key(tmp_path / "16" / "bin") != embedded_mod._version_key(tmp_path / "17" / "bin")
    monkeypatch.setattr("pytest_databases.embedded.postgres.shutil.which", lambda _: "/usr/bin/pg_config")
    monkeypatch.setattr(
        "pytest_databases.embedded.postgres.subprocess.run",
        MagicMock(side_effect=OSError("exec err")),
    )
    assert embedded_mod._pg_config_bin_dirs() == []
    assert isinstance(embedded_mod._candidate_bin_dirs(), list)

    monkeypatch.setattr("pytest_databases.embedded.postgres.get_xdist_worker_id", lambda: "gw2")
    monkeypatch.setattr("pytest_databases.embedded.postgres.get_xdist_worker_num", lambda: 2)
    monkeypatch.setattr("pytest_databases.embedded.postgres.resolve_postgres_binaries", lambda _: bins)

    @contextmanager
    def fake_shared_cluster(*_a: Any, **_kw: Any) -> Any:
        yield MagicMock()

    monkeypatch.setattr("pytest_databases.embedded.postgres._SharedCluster", fake_shared_cluster)
    monkeypatch.setattr("pytest_databases.embedded.postgres._prepare_database", lambda admin, **_kw: admin)
    fake_tpf = MagicMock()
    fake_tpf.getbasetemp.return_value = tmp_path / "basetemp"
    gen = unwrap_fixture(embedded_mod.embedded_postgres_service)(
        fake_tpf,
        "postgres",
        "pytest_databases",
        0,
        None,
        "template",
        None,
        None,
        (),
        None,
        30.0,
        None,
        None,
        None,
        None,
    )
    assert next(gen) is not None
    with pytest.raises(StopIteration):
        next(gen)


def test_embedded_postgres_all_fixtures_inprocess(pytester: pytest.Pytester) -> None:
    """Verify all embedded_postgres fixtures execute in-process with mocked cluster helpers."""
    pytester.makepyfile("""
    from contextlib import contextmanager
    from pathlib import Path
    from unittest.mock import MagicMock
    import pytest
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.embedded.postgres import EmbeddedPostgresService, PostgresBinaries

    pytest_plugins = ["pytest_databases.embedded.postgres"]

    captured_kwargs = []

    @pytest.fixture(autouse=True, scope="session")
    def mock_embedded(tmp_path_factory):
        d = tmp_path_factory.mktemp("pg")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres", pg_ctl=None)
        orig_res = ep_mod.resolve_postgres_binaries
        orig_prov = ep_mod.provide_embedded_postgres_service
        orig_prep = ep_mod._prepare_database
        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins

        @contextmanager
        def _fake_provide(**kwargs):
            captured_kwargs.append(kwargs)
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55432,
                user="postgres",
                database="postgres",
                data_dir=d,
                binaries=bins,
            )

        ep_mod.provide_embedded_postgres_service = _fake_provide
        ep_mod._prepare_database = lambda admin, **kw: admin
        yield
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod.provide_embedded_postgres_service = orig_prov
        ep_mod._prepare_database = orig_prep

    def test_fixtures(
        embedded_postgres_user,
        embedded_postgres_database,
        embedded_postgres_port,
        embedded_postgres_bin_dir,
        xdist_embedded_postgres_isolation_level,
        embedded_postgres_template_name,
        embedded_postgres_template_setup,
        embedded_postgres_template_fingerprint_sources,
        embedded_postgres_template_lock_dir,
        embedded_postgres_startup_timeout,
        embedded_postgres_conf,
        embedded_postgres_locale,
        embedded_postgres_service,
    ):
        assert embedded_postgres_user == "postgres"
        assert embedded_postgres_database == "pytest_databases"
        assert embedded_postgres_port == 0
        assert embedded_postgres_bin_dir is None
        assert xdist_embedded_postgres_isolation_level == "template"
        assert embedded_postgres_template_name is None
        assert embedded_postgres_template_setup is None
        assert embedded_postgres_template_fingerprint_sources == ()
        assert embedded_postgres_template_lock_dir is None
        assert embedded_postgres_startup_timeout == 30.0
        assert embedded_postgres_conf is None
        assert embedded_postgres_locale is None
        assert embedded_postgres_service.port == 55432
        assert captured_kwargs[0]["timeout"] == 30.0
        assert captured_kwargs[0]["locale"] is None
        assert captured_kwargs[0]["postgresql_conf"] is None
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def _accept_postgres_protocol(service: PostgresServiceProtocol) -> tuple[str, dict[str, Any]]:
    """Verify static structural protocol conformance across PostgreSQL service types."""
    return service.dsn, service.connection_config


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param("docker", id="docker"),
        pytest.param("external", id="external"),
        pytest.param("embedded", id="embedded"),
    ],
)
def test_postgres_service_protocol_runtime_and_static_conformance(
    tmp_path: Path,
    kind: str,
) -> None:
    """Verify Docker, external, and embedded PostgreSQL services satisfy PostgresServiceProtocol."""
    backend_hint: PostgresBackend = "embedded"
    assert backend_hint == "embedded"
    assert EmbeddedPostgresProtocolExport is PostgresServiceProtocol
    assert "PostgresBackend" in pytest_databases.__all__
    assert "PostgresServiceProtocol" in pytest_databases.__all__
    assert "PostgresBackend" in types_mod.__all__
    assert "PostgresServiceProtocol" in types_mod.__all__
    assert "PostgresServiceProtocol" in embedded_mod.__all__
    assert "PostgresServiceProtocol" in docker_pg_mod.__all__

    service: PostgresServiceProtocol
    if kind == "docker":
        service = PostgresService(
            host="127.0.0.1",
            port=5432,
            container=MagicMock(),
            database="db1",
            user="postgres",
            password="secret",
        )
    elif kind == "external":
        service = ExternalPostgresService(
            host="127.0.0.1",
            port=5432,
            database="db1",
            user="postgres",
            password="secret",
        )
    else:
        service = EmbeddedPostgresService(
            host="127.0.0.1",
            port=55432,
            user="postgres",
            database="db1",
            data_dir=tmp_path,
            binaries=PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres"),
            password="secret",
        )
    assert isinstance(service, PostgresServiceProtocol)
    assert not isinstance(object(), PostgresServiceProtocol)
    dsn, config = _accept_postgres_protocol(service)
    assert "db1" in dsn
    assert config["database"] == "db1"


@pytest.mark.parametrize(
    ("password", "expected_dsn_fragment", "has_config_password"),
    [
        pytest.param("", None, False, id="empty"),
        pytest.param("plain123", "password=plain123", True, id="plain"),
        pytest.param("sp ace'\\=x", "password='sp ace\\'\\\\=x'", True, id="quoted"),
    ],
)
def test_embedded_service_password_dsn_config_and_exec_sql(
    tmp_path: Path,
    password: str,
    expected_dsn_fragment: str | None,
    has_config_password: bool,
) -> None:
    """Verify EmbeddedPostgresService.password updates dsn, connection_config, and cleartext exec_sql auth."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres")
    service = EmbeddedPostgresService(
        host="127.0.0.1",
        port=5432,
        user="postgres",
        database="appdb",
        data_dir=tmp_path,
        binaries=bins,
        password=password,
    )
    assert service.password == password
    if has_config_password:
        assert expected_dsn_fragment is not None
        assert expected_dsn_fragment in service.dsn
        assert service.connection_config["password"] == password
    else:
        assert "password=" not in service.dsn
        assert "password" not in service.connection_config

    server = socket.create_server(("127.0.0.1", 0))
    server_port = server.getsockname()[1]

    def _serve_cleartext() -> None:
        conn, _ = server.accept()
        with conn:
            (slen,) = struct.unpack("!I", conn.recv(4))
            conn.recv(slen - 4)
            conn.sendall(_backend(b"R", struct.pack("!I", 3)))
            kind, length_bytes = conn.recv(1), conn.recv(4)
            (plen,) = struct.unpack("!I", length_bytes)
            pw_payload = conn.recv(plen - 4)
            assert kind == b"p" and pw_payload == b"plain123\x00"
            conn.sendall(AUTH_OK + READY)
            qkind, qlen_bytes = conn.recv(1), conn.recv(4)
            (qlen,) = struct.unpack("!I", qlen_bytes)
            conn.recv(qlen - 4)
            assert qkind == b"Q"
            conn.sendall(_data_row(b"1") + _backend(b"C", b"SELECT 1\x00") + READY)
            conn.recv(5)

    thread = threading.Thread(target=_serve_cleartext, daemon=True)
    thread.start()
    try:
        auth_service = EmbeddedPostgresService(
            host="127.0.0.1",
            port=server_port,
            user="postgres",
            database="appdb",
            data_dir=tmp_path,
            binaries=bins,
            password="plain123",
        )
        result = auth_service.exec_sql("SELECT 1", tuples_only=True, timeout=5.0)
    finally:
        thread.join(timeout=2)
        server.close()

    assert result == (0, b"1")


@pytest.mark.parametrize(
    ("isolation", "expect_template_call"),
    [
        pytest.param("template", True, id="template-isolation"),
        pytest.param("database", False, id="database-isolation"),
    ],
)
def test_provide_embedded_and_prepare_database_init_sql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolation: str,
    expect_template_call: bool,
) -> None:
    """Verify standalone provide_embedded_postgres_service and _prepare_database handle password and init_sql."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres", pg_ctl=None)
    stopped: list[Path] = []
    executed: list[tuple[str, str]] = []
    fail_init = False

    def _fake_query(
        _host: str,
        _port: int,
        *,
        user: str,
        database: str,
        sql: str,
        password: str = "",
        timeout: float = 30.0,
    ) -> tuple[int, bytes]:
        del user, password, timeout
        executed.append((database, sql))
        if fail_init and "CREATE TABLE items" in sql:
            return 1, b"ERROR: syntax error"
        return 0, b"1" if sql == "SELECT 1" else b""

    monkeypatch.setattr(embedded_mod, "init_cluster", lambda *_a, **_kw: None)
    monkeypatch.setattr(embedded_mod, "start_cluster", lambda *_a, **_kw: (MagicMock(pid=1), 55432))
    monkeypatch.setattr(embedded_mod, "stop_cluster", lambda *_a, **_kw: stopped.append(_a[1]))
    monkeypatch.setattr(embedded_mod, "run_simple_query", _fake_query)

    with provide_embedded_postgres_service(
        binaries=bins,
        data_dir=tmp_path / "standalone",
        password="pw",
        database="appdb",
        init_sql="CREATE TABLE items (id int);",
    ) as service:
        assert service.password == "pw"
        assert ("appdb", "CREATE TABLE items (id int);") in executed
    assert len(stopped) == 1

    fail_init = True
    with (
        pytest.raises(RuntimeError, match="Embedded PostgreSQL init_sql failed on 'appdb'"),
        provide_embedded_postgres_service(
            binaries=bins,
            data_dir=tmp_path / "failing",
            database="appdb",
            init_sql="CREATE TABLE items (id int);",
        ),
    ):
        pass
    assert len(stopped) == 2

    fail_init = False
    executed.clear()
    admin = EmbeddedPostgresService(
        host="127.0.0.1",
        port=55432,
        user="postgres",
        database="postgres",
        data_dir=tmp_path,
        binaries=bins,
    )
    ensure_calls: list[dict[str, Any]] = []

    def _record_ensure_template(name: str = "tpl", **kwargs: Any) -> str:
        ensure_calls.append({"name": name, **kwargs})
        return "tpl_1"

    monkeypatch.setattr(admin, "ensure_template", _record_ensure_template)
    monkeypatch.setattr(admin, "create_worker_database_from_template", lambda *_a, **_kw: "w_db")
    monkeypatch.setattr(admin, "drop_database_force", lambda *_a, **_kw: None)

    prepared = embedded_mod._prepare_database(
        admin,
        db_name="w_db",
        isolation=isolation,  # type: ignore[arg-type]
        template_name="tpl",
        template_setup=None,
        fingerprint_sources=(),
        lock_dir=None,
        init_sql="CREATE EXTENSION cube;",
    )
    assert prepared.database == "w_db"
    if expect_template_call:
        assert len(ensure_calls) == 1
        assert ensure_calls[0]["init_sql"] == "CREATE EXTENSION cube;"
    else:
        assert ensure_calls == []
        assert ("w_db", "CREATE EXTENSION cube;") in executed


@pytest.mark.parametrize(
    ("plugins", "cli_args", "env_backend", "expected_backend", "use_env_worker"),
    [
        pytest.param(
            ["pytest_databases.embedded.postgres"],
            ["--postgres-backend=embedded"],
            None,
            "embedded",
            False,
            id="embedded-plugin-cli-embedded",
        ),
        pytest.param(
            ["pytest_databases.embedded.postgres"],
            [],
            "embedded",
            "embedded",
            False,
            id="embedded-plugin-env-embedded",
        ),
        pytest.param(
            ["pytest_databases.embedded.postgres"],
            ["--postgres-backend=docker"],
            None,
            "docker",
            True,
            id="embedded-plugin-fallback-docker-gw2",
        ),
        pytest.param(
            ["pytest_databases.embedded.postgres", "pytest_databases.docker.postgres"],
            ["--postgres-backend=embedded"],
            None,
            "embedded",
            False,
            id="both-plugins-embedded-wins",
        ),
    ],
)
def test_postgres_any_service_embedded_plugin_and_fallback(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    plugins: list[str],
    cli_args: list[str],
    env_backend: str | None,
    expected_backend: str,
    use_env_worker: bool,
) -> None:
    """Verify postgres_any_service selects backend without cross-runtime evaluation and preserves base database."""
    if env_backend is not None:
        monkeypatch.setenv("PYTEST_DATABASES_POSTGRES_BACKEND", env_backend)
    else:
        monkeypatch.delenv("PYTEST_DATABASES_POSTGRES_BACKEND", raising=False)
    if use_env_worker:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
        monkeypatch.setenv("POSTGRES_DATABASE", "appdb")
    else:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)

    pytester.makepyfile(f"""
    from contextlib import contextmanager
    from pathlib import Path
    from unittest.mock import MagicMock
    import pytest
    from pytest_databases import PostgresServiceProtocol
    import pytest_databases.docker.postgres as dp_mod
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.embedded.postgres import EmbeddedPostgresService, PostgresBinaries
    from pytest_databases.docker.postgres import PostgresService

    pytest_plugins = {plugins!r}

    captured_calls = []

    @pytest.fixture(autouse=True, scope="session")
    def patch_providers(tmp_path_factory):
        d = tmp_path_factory.mktemp("emb")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres")
        orig_emb = ep_mod.provide_embedded_postgres_service
        orig_res = ep_mod.resolve_postgres_binaries
        orig_prep = ep_mod._prepare_database
        orig_doc = dp_mod.provide_postgres_service

        @contextmanager
        def fake_emb(**kwargs):
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55432,
                user="postgres",
                database=kwargs.get("database", "pytest_databases"),
                data_dir=d,
                binaries=bins,
            )

        @contextmanager
        def fake_doc(*args, **kwargs):
            captured_calls.append(kwargs)
            yield PostgresService(
                host="127.0.0.1",
                port=5432,
                container=MagicMock(),
                database=kwargs.get("database", "pytest_databases"),
                user=kwargs.get("user", "postgres"),
                password=kwargs.get("password", "super-secret"),
            )

        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins
        ep_mod.provide_embedded_postgres_service = fake_emb
        ep_mod._prepare_database = lambda admin, **kw: admin
        dp_mod.provide_postgres_service = fake_doc
        yield
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod.provide_embedded_postgres_service = orig_emb
        ep_mod._prepare_database = orig_prep
        dp_mod.provide_postgres_service = orig_doc

    @pytest.fixture(scope="session")
    def docker_service():
        if {expected_backend!r} == "embedded":
            pytest.fail("docker_service must not be evaluated when --postgres-backend=embedded")
        return MagicMock()

    def test_any(postgres_any_service):
        assert isinstance(postgres_any_service, PostgresServiceProtocol)
        if {expected_backend!r} == "embedded":
            assert isinstance(postgres_any_service, EmbeddedPostgresService)
        else:
            assert isinstance(postgres_any_service, PostgresService)
            if {use_env_worker!r}:
                assert captured_calls[-1]["database"] == "appdb"
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", *cli_args)
    result.assert_outcomes(passed=1)


def test_postgres_any_service_forwards_cross_backend_template_fixtures(pytester: pytest.Pytester) -> None:
    """Verify postgres_any_service forwards postgres_template_* to embedded fallback and vice versa."""
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock
    import pytest
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.embedded.postgres import EmbeddedPostgresService, PostgresBinaries

    pytest_plugins = ["pytest_databases.docker.postgres"]

    captured_prep = []

    @pytest.fixture(scope="session")
    def postgres_database() -> str:
        return "cross_db"

    @pytest.fixture(scope="session")
    def postgres_template_name() -> str:
        return "cross_tpl"

    @pytest.fixture(scope="session")
    def postgres_template_setup() -> list[str]:
        return ["CREATE TABLE cross_items (id int)"]

    @pytest.fixture(scope="session")
    def postgres_template_fingerprint_sources() -> tuple[str, ...]:
        return ("v1",)

    @pytest.fixture(autouse=True, scope="session")
    def mock_emb(tmp_path_factory):
        d = tmp_path_factory.mktemp("emb_cross")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres")
        orig_res = ep_mod.resolve_postgres_binaries
        orig_prov = ep_mod.provide_embedded_postgres_service
        orig_prep = ep_mod._prepare_database

        @contextmanager
        def fake_prov(**kwargs):
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55433,
                user=kwargs["user"],
                database=kwargs["database"],
                data_dir=d,
                binaries=bins,
            )

        def fake_prep(admin, **kwargs):
            captured_prep.append(kwargs)
            return admin

        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins
        ep_mod.provide_embedded_postgres_service = fake_prov
        ep_mod._prepare_database = fake_prep
        yield
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod.provide_embedded_postgres_service = orig_prov
        ep_mod._prepare_database = orig_prep

    def test_cross(postgres_any_service):
        assert isinstance(postgres_any_service, EmbeddedPostgresService)
        assert len(captured_prep) == 1
        assert captured_prep[0]["db_name"] == "cross_db"
        assert captured_prep[0]["template_name"] == "cross_tpl"
        assert captured_prep[0]["template_setup"] == ["CREATE TABLE cross_items (id int)"]
        assert captured_prep[0]["fingerprint_sources"] == ("v1",)
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "--postgres-backend=embedded")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("options_expr", "override_name_fixture", "expected_name", "expected_setup", "expected_sources"),
    [
        pytest.param(
            'PostgresTemplateOptions(name="direct_tpl", setup=["CREATE TABLE t (id int)"], fingerprint_sources=("v2",))',
            False,
            "direct_tpl",
            ["CREATE TABLE t (id int)"],
            ("v2",),
            id="direct-options-override",
        ),
        pytest.param(
            "None",
            True,
            "fallback_tpl",
            None,
            (),
            id="non-protocol-none",
        ),
        pytest.param(
            'SimpleNamespace(name="ignored")',
            True,
            "fallback_tpl",
            None,
            (),
            id="non-protocol-partial",
        ),
    ],
)
def test_postgres_any_service_honors_direct_postgres_template_options_override(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    options_expr: str,
    override_name_fixture: bool,
    expected_name: str,
    expected_setup: list[str] | None,
    expected_sources: tuple[str, ...],
) -> None:
    """Verify direct postgres_template_options overrides and non-protocol fallbacks under --postgres-backend=embedded."""
    monkeypatch.delenv("PYTEST_DATABASES_POSTGRES_BACKEND", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    extra_name_fixture = (
        '@pytest.fixture(scope="session")\n    def postgres_template_name() -> str:\n        return "fallback_tpl"\n'
        if override_name_fixture
        else ""
    )
    pytester.makepyfile(f"""
    from contextlib import contextmanager
    from types import SimpleNamespace
    import pytest
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.docker.postgres import PostgresTemplateOptions
    from pytest_databases.embedded.postgres import EmbeddedPostgresService, PostgresBinaries

    pytest_plugins = ["pytest_databases.docker.postgres"]

    captured_prep = []

    @pytest.fixture(scope="session")
    def postgres_template_options():
        return {options_expr}

    {extra_name_fixture}

    @pytest.fixture(autouse=True, scope="session")
    def mock_emb(tmp_path_factory):
        d = tmp_path_factory.mktemp("emb_direct")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres")
        orig_res = ep_mod.resolve_postgres_binaries
        orig_prov = ep_mod.provide_embedded_postgres_service
        orig_prep = ep_mod._prepare_database

        @contextmanager
        def fake_prov(**kwargs):
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55434,
                user=kwargs["user"],
                database=kwargs["database"],
                data_dir=d,
                binaries=bins,
            )

        def fake_prep(admin, **kwargs):
            captured_prep.append(kwargs)
            return admin

        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins
        ep_mod.provide_embedded_postgres_service = fake_prov
        ep_mod._prepare_database = fake_prep
        yield
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod.provide_embedded_postgres_service = orig_prov
        ep_mod._prepare_database = orig_prep

    def test_direct_override(postgres_any_service):
        assert isinstance(postgres_any_service, EmbeddedPostgresService)
        assert len(captured_prep) == 1
        assert captured_prep[0]["template_name"] == {expected_name!r}
        assert captured_prep[0]["template_setup"] == {expected_setup!r}
        assert captured_prep[0]["fingerprint_sources"] == {expected_sources!r}
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "--postgres-backend=embedded")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("plugins", "use_fixture"),
    [
        pytest.param(
            ["pytest_databases.embedded.postgres", "pytest_databases.docker.postgres"],
            True,
            id="postgres-any-service",
        ),
        pytest.param(
            ["pytest_databases.docker.postgres"],
            False,
            id="session-helper",
        ),
    ],
)
def test_postgres_any_service_embedded_fallback_is_lazy(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    plugins: list[str],
    use_fixture: bool,
) -> None:
    """Verify secondary postgres_* fixtures are never evaluated when primary embedded_* fixtures are registered."""
    monkeypatch.delenv("PYTEST_DATABASES_POSTGRES_BACKEND", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    pytester.makepyfile(f"""
    from contextlib import contextmanager
    import pytest
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.embedded.postgres import (
        EmbeddedPostgresService,
        PostgresBinaries,
        provide_default_embedded_postgres_session,
    )

    pytest_plugins = {plugins!r}

    captured_prep = []
    captured_users = []

    @pytest.fixture(scope="session")
    def embedded_postgres_user() -> str:
        return "emb_user"

    @pytest.fixture(scope="session")
    def embedded_postgres_database() -> str:
        return "emb_db"

    @pytest.fixture(scope="session")
    def embedded_postgres_template_name() -> str:
        return "emb_tpl"

    @pytest.fixture(scope="session")
    def embedded_postgres_template_setup() -> list[str]:
        return ["SELECT 1"]

    @pytest.fixture(scope="session")
    def embedded_postgres_template_fingerprint_sources() -> tuple[str, ...]:
        return ("emb_v1",)

    @pytest.fixture(scope="session")
    def embedded_postgres_template_lock_dir() -> None:
        return None

    @pytest.fixture(scope="session")
    def postgres_user() -> str:
        pytest.fail("postgres_user must not be evaluated when embedded_postgres_user is registered")

    @pytest.fixture(scope="session")
    def postgres_database() -> str:
        pytest.fail("postgres_database must not be evaluated when embedded_postgres_database is registered")

    @pytest.fixture(scope="session")
    def postgres_template_options():
        pytest.fail("postgres_template_options must not be evaluated when all embedded template fixtures exist")

    @pytest.fixture(scope="session")
    def postgres_template_setup():
        pytest.fail("postgres_template_setup must not be evaluated when embedded_postgres_template_setup exists")

    @pytest.fixture(scope="session")
    def docker_service():
        pytest.fail("docker_service must not be evaluated when --postgres-backend=embedded")

    @pytest.fixture(autouse=True, scope="session")
    def mock_emb(tmp_path_factory):
        d = tmp_path_factory.mktemp("emb_lazy")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres")
        orig_res = ep_mod.resolve_postgres_binaries
        orig_prov = ep_mod.provide_embedded_postgres_service
        orig_prep = ep_mod._prepare_database

        @contextmanager
        def fake_prov(**kwargs):
            captured_users.append(kwargs["user"])
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55435,
                user=kwargs["user"],
                database=kwargs["database"],
                data_dir=d,
                binaries=bins,
            )

        def fake_prep(admin, **kwargs):
            captured_prep.append(kwargs)
            return admin

        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins
        ep_mod.provide_embedded_postgres_service = fake_prov
        ep_mod._prepare_database = fake_prep
        yield
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod.provide_embedded_postgres_service = orig_prov
        ep_mod._prepare_database = orig_prep

    def test_lazy(request, tmp_path_factory):
        if {use_fixture!r}:
            svc = request.getfixturevalue("postgres_any_service")
            assert isinstance(svc, EmbeddedPostgresService)
        else:
            with provide_default_embedded_postgres_session(request, tmp_path_factory) as svc:
                assert isinstance(svc, EmbeddedPostgresService)
        assert captured_users == ["emb_user"]
        assert len(captured_prep) == 1
        assert captured_prep[0]["db_name"] == "emb_db"
        assert captured_prep[0]["template_name"] == "emb_tpl"
        assert captured_prep[0]["template_setup"] == ["SELECT 1"]
        assert captured_prep[0]["fingerprint_sources"] == ("emb_v1",)
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "--postgres-backend=embedded")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("plugins", "use_embedded_overrides", "expected_name", "expected_setup", "expected_lock_timeout"),
    [
        pytest.param(
            ["pytest_databases.embedded.postgres"],
            True,
            "emb_to_doc_tpl",
            ["CREATE TABLE forwarded (id int)"],
            180.0,
            id="embedded-template-fixtures-forwarded",
        ),
        pytest.param(
            ["pytest_databases.docker.postgres"],
            False,
            "lock_tpl",
            ["SELECT 1"],
            45.0,
            id="docker-template-options-preserves-lock-timeout",
        ),
    ],
)
def test_postgres_any_service_docker_fallback_forwards_embedded_template_fixtures(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    plugins: list[str],
    use_embedded_overrides: bool,
    expected_name: str,
    expected_setup: list[str],
    expected_lock_timeout: float,
) -> None:
    """Verify Docker fallback forwards embedded_postgres_template_* fixtures and preserves lock_timeout."""
    monkeypatch.delenv("PYTEST_DATABASES_POSTGRES_BACKEND", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    override_block = (
        """
    @pytest.fixture(scope="session")
    def embedded_postgres_template_name() -> str:
        return "emb_to_doc_tpl"

    @pytest.fixture(scope="session")
    def embedded_postgres_template_setup() -> list[str]:
        return ["CREATE TABLE forwarded (id int)"]
        """
        if use_embedded_overrides
        else """
    @pytest.fixture(scope="session")
    def postgres_template_options() -> PostgresTemplateOptions:
        return PostgresTemplateOptions(name="lock_tpl", setup=["SELECT 1"], lock_timeout=45.0)
        """
    )
    pytester.makepyfile(f"""
    from contextlib import contextmanager
    from unittest.mock import MagicMock
    import pytest
    import pytest_databases.docker.postgres as dp_mod
    from pytest_databases.docker.postgres import PostgresService, PostgresTemplateOptions

    pytest_plugins = {plugins!r}

    captured_kwargs = []

    {override_block}

    @pytest.fixture(scope="session")
    def docker_service():
        return MagicMock()

    @pytest.fixture(autouse=True, scope="session")
    def mock_doc():
        orig_doc = dp_mod.provide_postgres_service

        @contextmanager
        def fake_doc(*args, **kwargs):
            captured_kwargs.append(kwargs)
            yield PostgresService(
                host="127.0.0.1",
                port=5432,
                container=MagicMock(),
                database=kwargs.get("database", "pytest_databases"),
                user=kwargs.get("user", "postgres"),
                password=kwargs.get("password", "super-secret"),
            )

        dp_mod.provide_postgres_service = fake_doc
        yield
        dp_mod.provide_postgres_service = orig_doc

    def test_docker_template(postgres_any_service):
        assert isinstance(postgres_any_service, PostgresService)
        assert len(captured_kwargs) == 1
        tpl = captured_kwargs[0]["template"]
        assert isinstance(tpl, PostgresTemplateOptions)
        assert tpl.name == {expected_name!r}
        assert tpl.setup == {expected_setup!r}
        assert tpl.lock_timeout == {expected_lock_timeout!r}
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "--postgres-backend=docker")
    result.assert_outcomes(passed=1)


@requires_binaries
def test_postgres_any_service_live_embedded_without_docker(pytester: pytest.Pytester) -> None:
    """Verify --postgres-backend=embedded starts real embedded Postgres even with only docker.postgres loaded."""
    pytester.makepyfile("""
    import pytest

    pytest_plugins = ["pytest_databases.docker.postgres"]

    @pytest.fixture(scope="session")
    def docker_service():
        pytest.fail("docker_service must not be evaluated when --postgres-backend=embedded")

    def test_live_any(postgres_any_service):
        assert postgres_any_service.exec_sql("SELECT 1") == (0, b"1")
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "--postgres-backend=embedded")
    result.assert_outcomes(passed=1)


def _bootstrap_scram_cluster(binaries: PostgresBinaries, data_dir: Path) -> tuple[Any, int]:
    """Initialize and launch a temporary local PostgreSQL cluster configured with SCRAM-SHA-256."""
    embedded_mod.init_cluster(binaries, data_dir, user="postgres")
    proc, port = embedded_mod.start_cluster(binaries, data_dir, host="127.0.0.1", port=0, startup_timeout=30.0)
    boot = ExternalPostgresService(host="127.0.0.1", port=port, database="postgres", user="postgres")
    code, out = boot.exec_sql(
        "SET password_encryption = 'scram-sha-256'; CREATE ROLE ext_admin WITH SUPERUSER LOGIN PASSWORD 'S3cret!Pass';"
    )
    if code != 0:
        embedded_mod.stop_cluster(binaries, data_dir, proc)
        raise AssertionError(out.decode(errors="replace"))
    (data_dir / "pg_hba.conf").write_text("host all all 127.0.0.1/32 scram-sha-256\n", encoding="utf-8")
    reload_code, reload_out = boot.exec_sql("SELECT pg_reload_conf();")
    if reload_code != 0 and b"authentication" not in reload_out.lower():
        embedded_mod.stop_cluster(binaries, data_dir, proc)
        raise AssertionError(reload_out.decode(errors="replace"))
    return proc, port


@requires_binaries
@pytest.mark.parametrize("isolate_mode", ["database", "template"])
def test_provide_external_postgres_service_live_scram_and_template(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolate_mode: PostgresXdistIsolationLevel,
) -> None:
    """Verify ExternalPostgresService authenticates via real SCRAM-SHA-256 and provisions isolated databases."""
    binaries = resolve_postgres_binaries()
    data_dir = tmp_path / "pgdata"
    proc, port = _bootstrap_scram_cluster(binaries, data_dir)
    try:
        bad_code, _bad_out = ExternalPostgresService(
            host="127.0.0.1",
            port=port,
            database="postgres",
            user="ext_admin",
            password="wrong-password",
        ).exec_sql("SELECT 1")
        assert bad_code != 0

        monkeypatch.setattr(docker_pg_mod, "get_xdist_worker_num", lambda: 1)
        tpl = PostgresTemplateOptions(
            name="ext_tpl",
            setup="CREATE TABLE seeded (v int); INSERT INTO seeded VALUES (42);",
            lock_dir=tmp_path,
        )
        init_file = tmp_path / "init.sql"
        init_file.write_text("CREATE TABLE boot_marker (label text); INSERT INTO boot_marker VALUES ('ok');")

        with provide_external_postgres_service(
            "127.0.0.1",
            port,
            user="ext_admin",
            password="S3cret!Pass",
            database="ext_suite",
            xdist_postgres_isolate=isolate_mode,
            template=tpl if isolate_mode == "template" else None,
            init_sql=init_file,
            lock_dir=tmp_path,
            timeout=15.0,
        ) as ext_svc:
            assert ext_svc.database == "ext_suite_1"
            assert "password=S3cret!Pass" in ext_svc.dsn
            assert ext_svc.connection_config["password"] == "S3cret!Pass"
            q_code, q_out = ext_svc.exec_sql("SELECT label FROM boot_marker")
            assert (q_code, q_out.strip()) == (0, b"ok")
            if isolate_mode == "template":
                t_code, t_out = ext_svc.exec_sql("SELECT v FROM seeded")
                assert (t_code, t_out.strip()) == (0, b"42")
    finally:
        embedded_mod.stop_cluster(binaries, data_dir, proc)


@pytest.mark.parametrize(
    ("locale", "outcomes", "expected_flags", "expected_error", "expect_clean"),
    [
        pytest.param(
            None,
            [(0, b"")],
            ["--locale=C.UTF-8"],
            None,
            False,
            id="default-c-utf8-succeeds",
        ),
        pytest.param(
            None,
            [(1, b'initdb: error: invalid locale name "C.UTF-8"'), (0, b"")],
            ["--locale=C.UTF-8", "--locale=en_US.UTF-8"],
            None,
            True,
            id="fallback-to-en-us-utf8",
        ),
        pytest.param(
            None,
            [
                (1, b'initdb: error: invalid locale name "C.UTF-8"'),
                (1, b"initdb: error: lc_collate mismatch"),
                (0, b""),
            ],
            ["--locale=C.UTF-8", "--locale=en_US.UTF-8", "--no-locale"],
            None,
            True,
            id="fallback-to-no-locale",
        ),
        pytest.param(
            None,
            [(1, b"initdb boom")],
            ["--locale=C.UTF-8"],
            (RuntimeError, "initdb boom"),
            False,
            id="non-locale-error-fails-fast",
        ),
        pytest.param(
            "fr_FR.UTF-8",
            [(0, b"")],
            ["--locale=fr_FR.UTF-8"],
            None,
            False,
            id="explicit-locale-succeeds",
        ),
        pytest.param(
            "fr_FR.UTF-8",
            [(1, b'initdb: error: invalid locale name "fr_FR.UTF-8"')],
            ["--locale=fr_FR.UTF-8"],
            (RuntimeError, 'invalid locale name "fr_FR.UTF-8"'),
            False,
            id="explicit-locale-no-fallback",
        ),
        pytest.param(
            "   ",
            [],
            [],
            (ValueError, "locale must be a non-empty string"),
            False,
            id="blank-locale-raises-value-error",
        ),
    ],
)
def test_init_cluster_locale_fallback_and_explicit_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    locale: str | None,
    outcomes: list[tuple[int, bytes]],
    expected_flags: list[str],
    expected_error: tuple[type[Exception], str] | None,
    expect_clean: bool,
) -> None:
    """Verify init_cluster UTF-8 locale fallback, partial cleanup, fast non-locale failures, and explicit overrides."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres")
    data_dir = tmp_path / "cluster"
    recorded_flags: list[str] = []
    outcome_iter = iter(outcomes)

    def _fake_run(cmd: list[str], **_kwargs: Any) -> SimpleNamespace:
        recorded_flags.append(cmd[-1])
        code, stderr = next(outcome_iter)
        if code != 0:
            (data_dir / "partial_dir").mkdir(parents=True, exist_ok=True)
            (data_dir / "partial_dir" / "leftover.txt").write_text("stale", encoding="utf-8")
        return SimpleNamespace(returncode=code, stderr=stderr, stdout=b"")

    monkeypatch.setattr(embedded_mod.subprocess, "run", _fake_run)

    if expected_error is not None:
        exc_type, match = expected_error
        with pytest.raises(exc_type, match=match):
            embedded_mod.init_cluster(bins, data_dir, locale=locale)
        assert recorded_flags == expected_flags
        if exc_type is RuntimeError:
            assert (data_dir / "partial_dir").exists() is (not expect_clean)
        return

    embedded_mod.init_cluster(bins, data_dir, locale=locale)
    assert recorded_flags == expected_flags
    assert "fsync = off" in (data_dir / "postgresql.conf").read_text(encoding="utf-8")
    assert not (data_dir / "partial_dir").exists()


@pytest.mark.parametrize("stale_mode", ["unlocked_stale_file", "sigkill_subprocess"])
def test_shared_cluster_lease_reaps_crashed_worker_and_preserves_live_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stale_mode: str,
) -> None:
    """Verify _SharedCluster OS-level leases keep live clusters running and reap crashed worker leases."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres", pg_ctl=None)
    stop_calls: list[Path] = []
    fake_proc = MagicMock(pid=os.getpid())
    fake_proc.poll.return_value = 0

    monkeypatch.setattr(embedded_mod, "init_cluster", lambda *_a, **_kw: None)
    monkeypatch.setattr(embedded_mod, "start_cluster", lambda *_a, **_kw: (fake_proc, 55432))
    monkeypatch.setattr(embedded_mod, "stop_cluster", lambda _b, data_dir, _p: stop_calls.append(data_dir))
    monkeypatch.setattr(embedded_mod, "run_simple_query", lambda *_a, **_kw: (0, b"1"))

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()

    if stale_mode == "unlocked_stale_file":
        stale_lease = shared_dir / "embedded_postgres_worker_gw_dead.active"
        stale_lease.write_text("", encoding="utf-8")

        c0 = embedded_mod._SharedCluster(shared_dir, worker_id="gw0", binaries=bins, user="postgres", port=0)
        c0_dup = embedded_mod._SharedCluster(shared_dir, worker_id="gw0", binaries=bins, user="postgres", port=0)
        c1 = embedded_mod._SharedCluster(shared_dir, worker_id="gw1", binaries=bins, user="postgres", port=0)

        with c0:
            with c0_dup:
                assert c0._lease_file is not None
                assert c0_dup._lease_file is not None
                assert c0._lease_file != c0_dup._lease_file
                with c1:
                    assert len(list(shared_dir.glob("embedded_postgres_worker_gw0_*.active"))) == 2
                assert stop_calls == []
                assert not stale_lease.exists()
            assert stop_calls == []
            assert (shared_dir / "embedded_postgres_cluster.json").exists()

        assert len(stop_calls) == 1
        assert not (shared_dir / "embedded_postgres_cluster.json").exists()
        assert list(shared_dir.glob("embedded_postgres_worker_*.active")) == []
        return

    proc_lease = shared_dir / "embedded_postgres_worker_gw_proc.active"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sys, time, filelock; "
                "lock = filelock.FileLock(sys.argv[1]); "
                "lock.acquire(); "
                "print('LOCKED', flush=True); "
                "time.sleep(60)"
            ),
            str(proc_lease),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "LOCKED"

        c0 = embedded_mod._SharedCluster(shared_dir, worker_id="gw0", binaries=bins, user="postgres", port=0)
        with c0:
            pass
        assert stop_calls == []
        assert proc_lease.exists()
        assert (shared_dir / "embedded_postgres_cluster.json").exists()
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)

    c1 = embedded_mod._SharedCluster(shared_dir, worker_id="gw1", binaries=bins, user="postgres", port=0)
    with c1:
        pass
    assert len(stop_calls) == 1
    assert not proc_lease.exists()
    assert not (shared_dir / "embedded_postgres_cluster.json").exists()
    assert list(shared_dir.glob("embedded_postgres_worker_*.active")) == []


@pytest.mark.parametrize(
    ("failures", "expected_sleeps", "should_raise"),
    [
        pytest.param(
            [RuntimeError("source database is being accessed by other users")],
            [0.2],
            False,
            id="transient-accessed-by-other-users-retries",
        ),
        pytest.param(
            [
                RuntimeError("tuple concurrently updated"),
                RuntimeError("source database is being accessed by other users"),
            ],
            [0.2, 0.4],
            False,
            id="transient-multiple-retries",
        ),
        pytest.param(
            [RuntimeError("permission denied to create database")],
            [],
            True,
            id="non-contention-error-fails-immediately",
        ),
        pytest.param(
            [RuntimeError("source database is being accessed by other users")] * 5,
            [0.2, 0.4, 0.6, 0.8],
            True,
            id="exhausted-contention-retries-raises",
        ),
    ],
)
def test_prepare_database_retries_transient_template_contention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failures: list[RuntimeError],
    expected_sleeps: list[float],
    should_raise: bool,
) -> None:
    """Verify _prepare_database retries transient template contention and shares the teardown ops lock path."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres", pg_ctl=None)
    admin = EmbeddedPostgresService(
        host="127.0.0.1",
        port=55432,
        user="postgres",
        database="postgres",
        data_dir=tmp_path / "data",
        binaries=bins,
    )
    sleeps: list[float] = []
    clone_attempts = 0
    failure_iter = iter(failures)

    monkeypatch.setattr(embedded_mod.time, "sleep", sleeps.append)
    monkeypatch.setattr(admin, "ensure_template", lambda *_a, **_kw: "tmpl_1")

    def _fake_clone(_template: str, db_name: str) -> str:
        nonlocal clone_attempts
        clone_attempts += 1
        err = next(failure_iter, None)
        if err is not None:
            raise err
        return db_name

    monkeypatch.setattr(admin, "create_worker_database_from_template", _fake_clone)

    lock_dir = tmp_path / "locks"
    if should_raise:
        with pytest.raises(RuntimeError):
            embedded_mod._prepare_database(
                admin,
                db_name="w_db",
                isolation="template",
                template_name="tmpl",
                template_setup=None,
                fingerprint_sources=(),
                lock_dir=lock_dir,
            )
        assert [round(val, 2) for val in sleeps] == expected_sleeps
        assert clone_attempts == len(failures)
        return

    prepared = embedded_mod._prepare_database(
        admin,
        db_name="w_db",
        isolation="template",
        template_name="tmpl",
        template_setup=None,
        fingerprint_sources=(),
        lock_dir=lock_dir,
    )
    assert prepared.database == "w_db"
    assert [round(val, 2) for val in sleeps] == expected_sleeps

    expected_ops_lock_name = f"pytest-databases-emb-tpl-ops-{simple_string_hash('embpg:127.0.0.1_55432')}.lock"
    assert (lock_dir / expected_ops_lock_name).exists()

    shared_root = tmp_path / "xdist_root"
    basetemp = shared_root / "gw2"
    basetemp.mkdir(parents=True)
    fake_tpf = MagicMock()
    fake_tpf.getbasetemp.return_value = basetemp

    acquired_locks: list[str] = []
    orig_ops_lock = embedded_mod._template_ops_lock

    def _spy_ops_lock(target_dir: Path | str | None, *, scope: str, timeout: float = 180.0) -> filelock.BaseFileLock:
        lock = orig_ops_lock(target_dir, scope=scope, timeout=timeout)
        acquired_locks.append(lock.lock_file)
        return lock

    drop_calls: list[str] = []
    monkeypatch.setattr(embedded_mod, "_template_ops_lock", _spy_ops_lock)
    monkeypatch.setattr(embedded_mod, "get_xdist_worker_id", lambda: "gw2")
    monkeypatch.setattr(embedded_mod, "get_xdist_worker_num", lambda: 2)
    monkeypatch.setattr(admin, "drop_database_force", drop_calls.append)

    @contextmanager
    def _fake_shared(*_a: Any, **_kw: Any) -> Any:
        yield admin

    monkeypatch.setattr(embedded_mod, "_SharedCluster", _fake_shared)

    failure_iter = iter(failures[:1])
    with embedded_mod._yield_session_embedded_service(
        fake_tpf,
        binaries=bins,
        user="postgres",
        database="pytest_databases",
        port=0,
        isolation="template",
        template_name="tmpl",
        template_setup=None,
        fingerprint_sources=(),
        lock_dir=None,
    ) as svc:
        assert svc.database == "pytest_databases_2"

    expected_shared_lock_path = str(shared_root / expected_ops_lock_name)
    assert acquired_locks == [expected_shared_lock_path, expected_shared_lock_path]
    assert drop_calls == ["pytest_databases_2"]


def test_init_cluster_postgresql_conf_defaults_and_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify init_cluster writes defaults, merges overrides without duplicates, and formats special values."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres")
    monkeypatch.setattr(
        embedded_mod.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stderr=b"", stdout=b""),
    )

    default_dir = tmp_path / "default_cluster"
    embedded_mod.init_cluster(bins, default_dir)
    default_conf = (default_dir / "postgresql.conf").read_text(encoding="utf-8")
    assert default_conf == (
        "\nfsync = off\nsynchronous_commit = off\nfull_page_writes = off\nshared_buffers = 32MB\n"
        "max_connections = 100\n"
    )

    override_dir = tmp_path / "override_cluster"
    embedded_mod.init_cluster(
        bins,
        override_dir,
        postgresql_conf={
            "shared_buffers": "64MB",
            "work_mem": "16MB",
            "log_line_prefix": "%m 'test' ",
        },
    )
    override_conf = (override_dir / "postgresql.conf").read_text(encoding="utf-8")
    assert override_conf.count("shared_buffers =") == 1
    assert "shared_buffers = 64MB\n" in override_conf
    assert "shared_buffers = 32MB" not in override_conf
    assert "work_mem = 16MB\n" in override_conf
    assert "log_line_prefix = '%m ''test'' '\n" in override_conf


@pytest.mark.parametrize(
    ("key", "value", "expected_line"),
    [
        pytest.param("listen_addresses", "127.0.0.1", "listen_addresses = '127.0.0.1'", id="ip-address"),
        pytest.param("timezone", "UTC+0", "timezone = 'UTC+0'", id="plus-sign"),
        pytest.param("lc_messages", "en-US", "lc_messages = 'en-US'", id="hyphen"),
        pytest.param(
            "archive_command", r"C:\pg\o'data", r"archive_command = 'C:\\pg\\o''data'", id="backslash-and-quote"
        ),
        pytest.param("custom.setting", "a, b", "custom.setting = 'a, b'", id="dotted-key-and-comma"),
        pytest.param("application_name", "", "application_name = ''", id="empty-value"),
        pytest.param("work_mem", "16MB", "work_mem = 16MB", id="plain-size"),
    ],
)
def test_init_cluster_postgresql_conf_quoting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    value: str,
    expected_line: str,
) -> None:
    """Verify init_cluster quotes special postgresql.conf values safely while leaving plain values unquoted."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres")
    monkeypatch.setattr(
        embedded_mod.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stderr=b"", stdout=b""),
    )
    data_dir = tmp_path / "cluster"

    embedded_mod.init_cluster(bins, data_dir, postgresql_conf={key: value})

    conf_lines = (data_dir / "postgresql.conf").read_text(encoding="utf-8").splitlines()
    assert expected_line in conf_lines


@pytest.mark.parametrize(
    ("bad_conf", "expected_match"),
    [
        pytest.param({"bad key": "1"}, "Invalid postgresql.conf parameter name", id="space-in-key"),
        pytest.param({"bad;key": "1"}, "Invalid postgresql.conf parameter name", id="semicolon-in-key"),
        pytest.param({"": "1"}, "Invalid postgresql.conf parameter name", id="empty-key"),
        pytest.param({"work_mem": "16MB\nfsync = on"}, "must not contain newlines", id="newline-in-value"),
        pytest.param({"work_mem": "16MB\r"}, "must not contain newlines", id="cr-in-value"),
    ],
)
def test_init_cluster_postgresql_conf_validation_fails_fast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_conf: dict[str, str],
    expected_match: str,
) -> None:
    """Verify invalid postgresql.conf keys or newline values raise before creating data_dir or calling initdb."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres")
    run_calls: list[list[str]] = []
    monkeypatch.setattr(embedded_mod.subprocess, "run", lambda cmd, **_kw: run_calls.append(cmd))
    data_dir = tmp_path / "missing_cluster"

    with pytest.raises(ValueError, match=expected_match):
        embedded_mod.init_cluster(bins, data_dir, postgresql_conf=bad_conf)

    assert run_calls == []
    assert not data_dir.exists()


@pytest.mark.parametrize(
    ("env_value", "expected_timeout", "should_raise"),
    [
        pytest.param(None, 30.0, False, id="unset"),
        pytest.param("", 30.0, False, id="empty"),
        pytest.param("   ", 30.0, False, id="whitespace"),
        pytest.param("45.5", 45.5, False, id="valid-float"),
        pytest.param("0", None, True, id="zero"),
        pytest.param("-5", None, True, id="negative"),
        pytest.param("nan", None, True, id="nan"),
        pytest.param("inf", None, True, id="inf"),
        pytest.param("not-a-number", None, True, id="non-numeric"),
    ],
)
def test_embedded_postgres_startup_timeout_env_parsing(
    monkeypatch: pytest.MonkeyPatch,
    env_value: str | None,
    expected_timeout: float | None,
    should_raise: bool,
) -> None:
    """Verify embedded_postgres_startup_timeout parses and validates EMBEDDED_POSTGRES_STARTUP_TIMEOUT."""
    if env_value is None:
        monkeypatch.delenv("EMBEDDED_POSTGRES_STARTUP_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("EMBEDDED_POSTGRES_STARTUP_TIMEOUT", env_value)

    if should_raise:
        with pytest.raises(ValueError, match="positive finite number"):
            unwrap_fixture(embedded_mod.embedded_postgres_startup_timeout)()
        return

    assert unwrap_fixture(embedded_mod.embedded_postgres_startup_timeout)() == expected_timeout


@pytest.mark.parametrize("invalid_timeout", [True, False, 0, -1.0, float("nan"), float("inf")])
def test_validate_startup_timeout_rejects_invalid_values(invalid_timeout: Any) -> None:
    """Verify _validate_startup_timeout rejects booleans, non-positive values, and non-finite floats."""
    with pytest.raises(ValueError, match="positive finite number"):
        embedded_mod._validate_startup_timeout(invalid_timeout)


@pytest.mark.parametrize(
    ("env_value", "expected_locale"),
    [
        pytest.param(None, None, id="unset"),
        pytest.param("", None, id="empty"),
        pytest.param("   ", None, id="whitespace"),
        pytest.param("en_US.UTF-8", "en_US.UTF-8", id="explicit"),
    ],
)
def test_embedded_postgres_locale_and_conf_defaults(
    monkeypatch: pytest.MonkeyPatch,
    env_value: str | None,
    expected_locale: str | None,
) -> None:
    """Verify embedded_postgres_locale env parsing, embedded_postgres_conf default, and __all__ exports."""
    if env_value is None:
        monkeypatch.delenv("EMBEDDED_POSTGRES_LOCALE", raising=False)
    else:
        monkeypatch.setenv("EMBEDDED_POSTGRES_LOCALE", env_value)

    assert unwrap_fixture(embedded_mod.embedded_postgres_locale)() == expected_locale
    assert unwrap_fixture(embedded_mod.embedded_postgres_conf)() is None
    assert pytest.approx(30.0) == embedded_mod.DEFAULT_EMBEDDED_POSTGRES_STARTUP_TIMEOUT
    assert dict(embedded_mod.DEFAULT_EMBEDDED_POSTGRES_CONF)["shared_buffers"] == "32MB"
    assert {
        "DEFAULT_EMBEDDED_POSTGRES_CONF",
        "DEFAULT_EMBEDDED_POSTGRES_STARTUP_TIMEOUT",
        "embedded_postgres_conf",
        "embedded_postgres_locale",
        "embedded_postgres_startup_timeout",
    }.issubset(embedded_mod.__all__)


@pytest.mark.parametrize("mode", [pytest.param("private", id="private"), pytest.param("shared", id="shared")])
def test_embedded_postgres_tuning_forwarding_private_and_shared(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Verify startup_timeout, locale, and postgresql_conf forward through private and _SharedCluster paths."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres", pg_ctl=None)
    init_calls: list[dict[str, Any]] = []
    start_calls: list[dict[str, Any]] = []
    fake_proc = MagicMock(pid=4321)
    fake_proc.poll.return_value = 0

    def _fake_init(_bins: Any, _data_dir: Path, **kwargs: Any) -> None:
        init_calls.append(kwargs)

    def _fake_start(_bins: Any, _data_dir: Path, **kwargs: Any) -> tuple[Any, int]:
        start_calls.append(kwargs)
        return fake_proc, 55432

    monkeypatch.setattr(embedded_mod, "init_cluster", _fake_init)
    monkeypatch.setattr(embedded_mod, "start_cluster", _fake_start)
    monkeypatch.setattr(embedded_mod, "stop_cluster", lambda *_a, **_kw: None)
    monkeypatch.setattr(embedded_mod.os, "kill", lambda *_a, **_kw: None)
    monkeypatch.setattr(embedded_mod, "run_simple_query", lambda *_a, **_kw: (0, b"1"))
    monkeypatch.setattr(embedded_mod, "_prepare_database", lambda admin, **_kw: admin)

    if mode == "private":
        monkeypatch.setattr(embedded_mod, "get_xdist_worker_id", lambda: None)
        monkeypatch.setattr(embedded_mod, "get_xdist_worker_num", lambda: None)
    else:
        monkeypatch.setattr(embedded_mod, "get_xdist_worker_id", lambda: "gw0")
        monkeypatch.setattr(embedded_mod, "get_xdist_worker_num", lambda: 0)

    basetemp = tmp_path / "xdist_root" / "gw0"
    basetemp.mkdir(parents=True)
    fake_tpf = MagicMock()
    fake_tpf.getbasetemp.return_value = basetemp

    with embedded_mod._yield_session_embedded_service(
        fake_tpf,
        binaries=bins,
        user="postgres",
        database="pytest_databases",
        port=0,
        isolation="template",
        template_name="tmpl",
        template_setup=None,
        fingerprint_sources=(),
        lock_dir=None,
        startup_timeout=42.5,
        locale="C.UTF-8",
        postgresql_conf={"work_mem": "16MB"},
    ):
        pass

    assert init_calls == [
        {
            "user": "postgres",
            "locale": "C.UTF-8",
            "postgresql_conf": {"work_mem": "16MB"},
            "initdb_args": None,
        }
    ]
    assert start_calls[0]["startup_timeout"] == pytest.approx(42.5)


@pytest.mark.parametrize(
    ("override_embedded_conf", "expected_conf"),
    [
        pytest.param(False, {"work_mem": "16MB"}, id="fallback-to-postgres-gucs"),
        pytest.param(True, {"work_mem": "64MB"}, id="embedded-conf-takes-precedence"),
    ],
)
def test_postgres_any_service_forwards_postgres_gucs_to_embedded_conf(
    pytester: pytest.Pytester,
    override_embedded_conf: bool,
    expected_conf: dict[str, str],
) -> None:
    """Verify postgres_any_service --postgres-backend=embedded falls back embedded_postgres_conf to postgres_gucs."""
    embedded_override = (
        '@pytest.fixture(scope="session")\n    def embedded_postgres_conf():\n        return {"work_mem": "64MB"}\n'
        if override_embedded_conf
        else ""
    )
    pytester.makepyfile(f"""
    from contextlib import contextmanager
    import pytest
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.embedded.postgres import EmbeddedPostgresService, PostgresBinaries

    pytest_plugins = ["pytest_databases.docker.postgres"]

    captured = []

    @pytest.fixture(scope="session")
    def postgres_gucs():
        return {{"work_mem": "16MB"}}

    {embedded_override}

    @pytest.fixture(autouse=True, scope="session")
    def mock_emb(tmp_path_factory):
        d = tmp_path_factory.mktemp("emb_gucs")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres")
        orig_res = ep_mod.resolve_postgres_binaries
        orig_prov = ep_mod.provide_embedded_postgres_service
        orig_prep = ep_mod._prepare_database

        @contextmanager
        def fake_prov(**kwargs):
            captured.append(kwargs)
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55433,
                user=kwargs["user"],
                database=kwargs["database"],
                data_dir=d,
                binaries=bins,
            )

        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins
        ep_mod.provide_embedded_postgres_service = fake_prov
        ep_mod._prepare_database = lambda admin, **kw: admin
        yield
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod.provide_embedded_postgres_service = orig_prov
        ep_mod._prepare_database = orig_prep

    def test_gucs_forwarding(postgres_any_service):
        assert isinstance(postgres_any_service, EmbeddedPostgresService)
        assert len(captured) == 1
        assert captured[0]["postgresql_conf"] == {expected_conf!r}
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "--postgres-backend=embedded")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("fail_before_lease", "expected_lock_timeouts"),
    [
        pytest.param(True, [180.0], id="timeout-before-lease-skips-release-lock"),
        pytest.param(False, [180.0, 60.0], id="failure-after-lease-acquires-release-lock"),
    ],
)
def test_shared_cluster_release_skips_lock_file_when_unacquired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_before_lease: bool,
    expected_lock_timeouts: list[float],
) -> None:
    """Verify _SharedCluster._release skips acquiring _lock_file when neither lease nor process was acquired."""
    bins = PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres", pg_ctl=None)
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    cluster = embedded_mod._SharedCluster(shared_dir, worker_id="gw0", binaries=bins, user="postgres", port=0)

    real_file_lock = filelock.FileLock
    cluster_lock_timeouts: list[float] = []

    class _TrackingClusterLock:
        def __init__(self, path: str, timeout: float = -1) -> None:
            self._inner = real_file_lock(path, timeout=timeout)
            if Path(path) == cluster._lock_file:
                cluster_lock_timeouts.append(timeout)
            self._fail_acquire = (
                fail_before_lease and Path(path) == cluster._lock_file and timeout == pytest.approx(180.0)
            )

        def __enter__(self) -> Self:
            if self._fail_acquire:
                raise filelock.Timeout(str(cluster._lock_file))
            self._inner.acquire()
            return self

        def __exit__(self, *_exc: object) -> None:
            if self._inner.is_locked:
                self._inner.release()

        def acquire(self, *args: Any, **kwargs: Any) -> Any:
            return self._inner.acquire(*args, **kwargs)

        def release(self) -> None:
            self._inner.release()

        @property
        def is_locked(self) -> bool:
            return self._inner.is_locked

    monkeypatch.setattr(embedded_mod.filelock, "FileLock", _TrackingClusterLock)
    monkeypatch.setattr(cluster, "_provision", MagicMock(side_effect=RuntimeError("provision boom")))

    expected_exc = filelock.Timeout if fail_before_lease else RuntimeError
    with pytest.raises(expected_exc), cluster:
        pass

    assert cluster._released is True
    assert cluster_lock_timeouts == expected_lock_timeouts


@pytest.mark.parametrize(
    ("override_postgres", "override_embedded", "expected_user", "expected_database", "expected_isolation"),
    [
        pytest.param(False, False, "postgres", "pytest_databases", "template", id="builtin-defaults"),
        pytest.param(True, False, "pg_user", "pg_db", "server", id="external-postgres-overrides-win"),
        pytest.param(True, True, "emb_user", "emb_db", "database", id="external-embedded-overrides-win"),
    ],
)
def test_embedded_session_external_postgres_overrides_win_over_defaults(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    override_postgres: bool,
    override_embedded: bool,
    expected_user: str,
    expected_database: str,
    expected_isolation: str,
) -> None:
    """Verify external postgres_* overrides win over built-in embedded_* defaults unless embedded_* is overridden."""
    monkeypatch.delenv("PYTEST_DATABASES_POSTGRES_BACKEND", raising=False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    pg_overrides = (
        """
    @pytest.fixture(scope="session")
    def postgres_user() -> str:
        return "pg_user"

    @pytest.fixture(scope="session")
    def postgres_database() -> str:
        return "pg_db"

    @pytest.fixture(scope="session")
    def xdist_postgres_isolation_level() -> str:
        return "server"
        """
        if override_postgres
        else ""
    )
    emb_overrides = (
        """
    @pytest.fixture(scope="session")
    def embedded_postgres_user() -> str:
        return "emb_user"

    @pytest.fixture(scope="session")
    def embedded_postgres_database() -> str:
        return "emb_db"

    @pytest.fixture(scope="session")
    def xdist_embedded_postgres_isolation_level() -> str:
        return "database"
        """
        if override_embedded
        else ""
    )
    pytester.makeconftest("""
    from pytest_databases.embedded.postgres import (
        embedded_postgres_database,
        embedded_postgres_user,
        xdist_embedded_postgres_isolation_level,
    )
    """)
    pytester.makepyfile(f"""
    from contextlib import contextmanager
    import pytest
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.embedded.postgres import (
        EmbeddedPostgresService,
        PostgresBinaries,
    )

    pytest_plugins = ["pytest_databases.docker.postgres"]

    captured = []

    {pg_overrides}
    {emb_overrides}

    @pytest.fixture(autouse=True, scope="session")
    def mock_emb(tmp_path_factory):
        d = tmp_path_factory.mktemp("emb_override_win")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres")
        orig_res = ep_mod.resolve_postgres_binaries
        orig_yield = ep_mod._yield_session_embedded_service

        @contextmanager
        def fake_yield(_tpf, **kwargs):
            captured.append(kwargs)
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55436,
                user=kwargs["user"],
                database=kwargs["database"],
                data_dir=d,
                binaries=bins,
            )

        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins
        ep_mod._yield_session_embedded_service = fake_yield
        yield
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod._yield_session_embedded_service = orig_yield

    def test_overrides(postgres_any_service):
        assert isinstance(postgres_any_service, EmbeddedPostgresService)
        assert len(captured) == 1
        assert captured[0]["user"] == {expected_user!r}
        assert captured[0]["database"] == {expected_database!r}
        assert captured[0]["isolation"] == {expected_isolation!r}
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "--postgres-backend=embedded")
    result.assert_outcomes(passed=1)


def test_embedded_postgres_init_sql_and_initdb_args(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pytester: pytest.Pytester,
) -> None:
    """Verify ``embedded_postgres_init_sql`` and ``embedded_postgres_initdb_args`` defaults, forwarding, and validation."""
    assert unwrap_fixture(embedded_mod.embedded_postgres_init_sql)() is None
    assert unwrap_fixture(embedded_mod.embedded_postgres_initdb_args)() is None

    binaries = embedded_mod.PostgresBinaries(initdb=tmp_path / "initdb", postgres=tmp_path / "postgres")
    with pytest.raises(TypeError, match="initdb_args must be a sequence"):
        embedded_mod.init_cluster(binaries, tmp_path / "bad_cluster", initdb_args="--data-checksums")  # type: ignore[arg-type]

    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        captured_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(embedded_mod.subprocess, "run", fake_run)
    data_dir = tmp_path / "ok_cluster"
    embedded_mod.init_cluster(binaries, data_dir, locale="C.UTF-8", initdb_args=["--data-checksums"])
    assert captured_cmds == [
        [
            str(binaries.initdb),
            "-D",
            str(data_dir),
            "-U",
            "postgres",
            "--auth=trust",
            "--no-sync",
            "--encoding=UTF8",
            "--locale=C.UTF-8",
            "--data-checksums",
        ]
    ]

    pytester.makepyfile("""
    from contextlib import contextmanager
    import pytest
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.embedded.postgres import EmbeddedPostgresService, PostgresBinaries

    pytest_plugins = ["pytest_databases.docker.postgres"]
    captured = []

    @pytest.fixture(scope="session")
    def postgres_init_sql():
        return ["CREATE TABLE via_pg (id int);"]

    @pytest.fixture(scope="session")
    def embedded_postgres_initdb_args():
        return ["--data-checksums"]

    @pytest.fixture(autouse=True, scope="session")
    def mock_emb(tmp_path_factory):
        d = tmp_path_factory.mktemp("emb_init_args")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres")
        orig_res = ep_mod.resolve_postgres_binaries
        orig_yield = ep_mod._yield_session_embedded_service

        @contextmanager
        def fake_yield(_tpf, **kwargs):
            captured.append(kwargs)
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55437,
                user=kwargs["user"],
                database=kwargs["database"],
                data_dir=d,
                binaries=bins,
            )

        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins
        ep_mod._yield_session_embedded_service = fake_yield
        yield
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod._yield_session_embedded_service = orig_yield

    def test_forwarded(postgres_any_service):
        assert len(captured) == 1
        assert captured[0]["init_sql"] == ["CREATE TABLE via_pg (id int);"]
        assert captured[0]["initdb_args"] == ["--data-checksums"]
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "--postgres-backend=embedded")
    result.assert_outcomes(passed=1)
