"""Unit tests for container runtime resolution and discovery."""

from __future__ import annotations

import contextlib
import dataclasses
import http.server
import json
import ssl
import tempfile
import urllib.error
import urllib.request
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import filelock
import pytest
from docker.errors import DockerException

import pytest_databases.helpers as helpers_mod
from pytest_databases.helpers import (
    PostgresConnectionSupport,
    PostgresTemplateSupport,
    S3ServiceSupport,
    build_service_url,
    container_file_lock,
    ensure_template,
    env_command,
    env_port,
    env_positive_int,
    env_str,
    exec_output_to_bytes,
    first_registered_fixture,
    get_cpu_architecture,
    has_external_fixture_override,
    http_get_ok,
    http_request,
    normalize_command,
    raise_for_http_status,
    run_container_init_once,
    run_container_init_scripts,
    send_http_request,
    start_loopback_http_proxy,
    tcp_port_open,
    unverified_ssl_context,
)
from pytest_databases.runtime import (
    ContainerRuntimeConfig,
    RuntimeCandidate,
    RuntimeResolutionError,
    RuntimeType,
    _default_probe,
    _podman_connection_uris,
    classify_runtime,
    default_host_from_base_url,
    discover_runtime_candidates,
    parse_runtime_type,
    resolve_container_runtime,
)

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("auto", RuntimeType.AUTO),
        (" Docker ", RuntimeType.DOCKER),
        ("PODMAN", RuntimeType.PODMAN),
    ],
)
def test_parse_runtime_type(value: str, expected: RuntimeType) -> None:
    """Ensure runtime string is normalized to the corresponding enum value."""
    assert parse_runtime_type(value) is expected


def test_parse_runtime_type_rejects_unknown_value() -> None:
    """Ensure invalid runtime names raise ValueError."""
    with pytest.raises(ValueError, match="auto, docker, or podman"):
        parse_runtime_type("containerd")


@pytest.mark.parametrize(
    ("info", "version", "expected"),
    [
        pytest.param(
            {"Name": "fedora", "OperatingSystem": "fedora"},
            {
                "Components": [{"Name": "Podman Engine"}, {"Name": "Conmon"}],
                "Platform": {"Name": "linux/amd64/fedora-40"},
            },
            RuntimeType.PODMAN,
            id="podman-components",
        ),
        pytest.param(
            {"Name": "worker", "OperatingSystem": "Ubuntu 24.04"},
            {
                "Components": [{"Name": "Engine"}, {"Name": "containerd"}, {"Name": "runc"}],
                "Platform": {"Name": "Docker Engine - Community"},
            },
            RuntimeType.DOCKER,
            id="docker-components",
        ),
        pytest.param(
            {"Name": "podman-ci", "Labels": ["podman=true"], "RegistryConfig": {"Mirrors": ["https://libpod.example"]}},
            {"Components": [{"Name": "Engine"}], "Platform": {"Name": "Docker Engine - Community"}},
            RuntimeType.DOCKER,
            id="docker-host-named-podman",
        ),
        pytest.param(
            {"Name": "laptop", "OperatingSystem": "Docker Desktop"},
            {"Platform": {"Name": ""}},
            RuntimeType.DOCKER,
            id="docker-desktop-without-components",
        ),
        pytest.param(
            {"Name": "machine", "OperatingSystem": "podman-machine"},
            {},
            RuntimeType.PODMAN,
            id="podman-operating-system-without-components",
        ),
    ],
)
def test_classify_runtime(
    info: dict[str, object],
    version: dict[str, object],
    expected: RuntimeType,
) -> None:
    """Verify classification uses version components and ignores free-form host fields."""
    assert classify_runtime(info, version) is expected


def test_classify_runtime_rejects_unknown_compatibility_api() -> None:
    """Ensure unclassifiable server payloads raise RuntimeResolutionError."""
    with pytest.raises(RuntimeResolutionError, match="identify"):
        classify_runtime({"Name": "unknown"}, {"Platform": {"Name": "OCI Engine"}})


def test_environment_host_is_authoritative(tmp_path: Path) -> None:
    """Ensure explicit DOCKER_HOST environment variable takes precedence."""
    candidates = discover_runtime_candidates(
        environment={"DOCKER_HOST": "unix:///custom/podman.sock"},
        home=tmp_path,
        uid=1000,
    )
    assert candidates == [
        RuntimeCandidate(
            endpoint="unix:///custom/podman.sock",
            source="DOCKER_HOST",
            expected_kind=None,
            environment=(("DOCKER_HOST", "unix:///custom/podman.sock"),),
        )
    ]


def test_discovery_deduplicates_standard_sockets(tmp_path: Path) -> None:
    """Ensure candidate discovery deduplicates standard socket paths."""
    runtime_dir = tmp_path / "runtime"
    candidates = discover_runtime_candidates(
        environment={"XDG_RUNTIME_DIR": str(runtime_dir)},
        home=tmp_path,
        uid=1000,
        docker_context=None,
    )
    assert len({candidate.endpoint for candidate in candidates}) == len(candidates)
    assert candidates[0].expected_kind is RuntimeType.DOCKER
    assert any(candidate.expected_kind is RuntimeType.PODMAN for candidate in candidates)


def test_auto_prefers_reachable_docker_over_podman() -> None:
    """Ensure auto selection prioritizes Docker when both runtimes are reachable."""
    docker = RuntimeCandidate("unix:///docker.sock", "docker", RuntimeType.DOCKER)
    podman = RuntimeCandidate("unix:///podman.sock", "podman", RuntimeType.PODMAN)

    resolved = resolve_container_runtime(
        RuntimeType.AUTO,
        candidates=[podman, docker],
        probe=lambda candidate: candidate.expected_kind,
    )
    assert resolved == ContainerRuntimeConfig(RuntimeType.DOCKER, docker.endpoint, docker.source)


def test_explicit_runtime_never_falls_back_to_other_engine() -> None:
    """Ensure requested Podman runtime does not fall back to an active Docker endpoint."""
    candidate = RuntimeCandidate("unix:///docker.sock", "DOCKER_HOST", None)

    with pytest.raises(RuntimeResolutionError, match=r"requested podman.*reported docker"):
        resolve_container_runtime(
            RuntimeType.PODMAN,
            candidates=[candidate],
            probe=lambda _: RuntimeType.DOCKER,
        )


def test_resolution_sanitizes_endpoint_credentials() -> None:
    """Ensure credentials embedded in URLs are sanitized in error diagnostics."""
    candidate = RuntimeCandidate("tcp://user:secret@example.test:2376", "CONTAINER_HOST", None)

    with pytest.raises(RuntimeResolutionError) as exc_info:
        resolve_container_runtime(RuntimeType.DOCKER, candidates=[candidate], probe=lambda _: None)

    assert "secret" not in str(exc_info.value)
    assert "***@example.test" in str(exc_info.value)


@pytest.mark.parametrize(
    ("base_url", "expected_host"),
    [
        ("", "127.0.0.1"),
        ("unix:///var/run/docker.sock", "127.0.0.1"),
        ("unix:///run/user/1000/podman/podman.sock", "127.0.0.1"),
        ("npipe:////./pipe/docker_engine", "127.0.0.1"),
        ("tcp://192.168.1.150:2375", "192.168.1.150"),
        ("http://remote.local:2375", "remote.local"),
        ("https://remote.internal:2376", "remote.internal"),
        ("ssh://user@jump.internal:22", "jump.internal"),
    ],
)
def test_default_host_from_base_url(base_url: str, expected_host: str) -> None:
    """Verify host extraction across local and remote endpoint transports."""
    assert default_host_from_base_url(base_url) == expected_host


def test_container_host_environment_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify CONTAINER_HOST populates DOCKER_HOST in client environment."""
    candidates = discover_runtime_candidates(environment={"CONTAINER_HOST": "unix:///run/podman.sock"})
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.expected_kind is RuntimeType.PODMAN
    env_dict = dict(candidate.environment or ())
    assert env_dict.get("DOCKER_HOST") == "unix:///run/podman.sock"

    mock_client = MagicMock()
    mock_from_env = MagicMock(return_value=mock_client)
    monkeypatch.setattr("pytest_databases.runtime.DockerClient.from_env", mock_from_env)

    config = ContainerRuntimeConfig(
        kind=RuntimeType.PODMAN,
        endpoint="unix:///run/podman.sock",
        source="CONTAINER_HOST",
        environment=candidate.environment,
    )
    client = config.create_client()
    assert client is mock_client
    call_env = mock_from_env.call_args[1]["environment"]
    assert call_env.get("DOCKER_HOST") == "unix:///run/podman.sock"


def test_resolve_from_env_var() -> None:
    """Verify runtime preference is read from PYTEST_DATABASES_CONTAINER_RUNTIME."""
    podman = RuntimeCandidate("unix:///podman.sock", "podman", RuntimeType.PODMAN)
    resolved = resolve_container_runtime(
        None,
        candidates=[podman],
        probe=lambda candidate: candidate.expected_kind,
        environment={"PYTEST_DATABASES_CONTAINER_RUNTIME": "podman"},
    )
    assert resolved.kind is RuntimeType.PODMAN


def test_container_runtime_config_create_client_with_context() -> None:
    """Verify client construction with Docker context."""
    config = ContainerRuntimeConfig(
        kind=RuntimeType.DOCKER,
        endpoint="unix:///custom.sock",
        source="test",
        context_name="invalid-context-name",
    )
    with pytest.raises(RuntimeResolutionError, match="unavailable"):
        config.create_client()


def test_container_runtime_config_create_client_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify client construction directly from base_url."""
    mock_client = MagicMock()
    mock_docker_cls = MagicMock(return_value=mock_client)
    monkeypatch.setattr("pytest_databases.runtime.DockerClient", mock_docker_cls)

    config = ContainerRuntimeConfig(
        kind=RuntimeType.DOCKER,
        endpoint="unix:///run/docker.sock",
        source="default Docker socket",
    )
    client = config.create_client()
    assert client is mock_client
    mock_docker_cls.assert_called_once_with(base_url="unix:///run/docker.sock", timeout=60)


def test_runtime_context_and_podman_connections_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify Docker context branches, podman connection JSON parsing, and _default_probe success."""
    mock_context = MagicMock(Host="tcp://10.0.0.5:2376", TLSConfig=None, Name="remote")
    monkeypatch.setattr("pytest_databases.runtime.ContextAPI.get_context", lambda _name: mock_context)
    mock_client = MagicMock()
    mock_client.info.return_value = {"OperatingSystem": "Docker Desktop"}
    mock_client.version.return_value = {"Components": [{"Name": "Engine"}]}
    monkeypatch.setattr("pytest_databases.runtime.DockerClient", MagicMock(return_value=mock_client))

    ctx_config = ContainerRuntimeConfig(
        kind=RuntimeType.DOCKER,
        endpoint="tcp://10.0.0.5:2376",
        source="ctx",
        context_name="remote",
    )
    assert ctx_config.create_client() is mock_client

    env_config = ContainerRuntimeConfig(
        kind=RuntimeType.DOCKER,
        endpoint="tcp://10.0.0.6:2375",
        source="env",
        environment=(("DOCKER_TLS_VERIFY", "0"),),
    )
    mock_from_env = MagicMock(return_value=mock_client)
    monkeypatch.setattr("pytest_databases.runtime.DockerClient.from_env", mock_from_env)
    assert env_config.create_client() is mock_client
    assert mock_from_env.call_args.kwargs["environment"]["DOCKER_HOST"] == "tcp://10.0.0.6:2375"

    def _raise_docker_exc() -> None:
        msg = "no context"
        raise DockerException(msg)

    monkeypatch.setattr("pytest_databases.runtime.ContextAPI.get_current_context", _raise_docker_exc)
    conn_dir = tmp_path / ".config" / "containers"
    conn_dir.mkdir(parents=True)
    conn_file = conn_dir / "podman-connections.json"
    conn_file.write_text(
        json.dumps({
            "connections": [
                {"uri": "ssh://root@localhost/run/podman/podman.sock"},
                {"nested": {"URI": "unix:///tmp/podman2.sock"}},
            ]
        })
    )
    bad_file = tmp_path / "bad.json"
    bad_file.write_text("{not-json")
    assert _podman_connection_uris(bad_file) == []
    assert _podman_connection_uris(tmp_path / "missing.json") == []

    candidates = discover_runtime_candidates(environment={}, home=tmp_path, uid=1000)
    endpoints = [c.endpoint for c in candidates]
    assert "ssh://root@localhost/run/podman/podman.sock" in endpoints
    assert "unix:///tmp/podman2.sock" in endpoints

    empty_ctx = MagicMock(Host=None, Name="empty")
    candidates_empty_ctx = discover_runtime_candidates(
        environment={},
        docker_context=empty_ctx,
        home=tmp_path,
        uid=1000,
    )
    assert any(c.source == "default Docker socket" for c in candidates_empty_ctx)

    docker_cand = RuntimeCandidate("unix:///var/run/docker.sock", "docker", RuntimeType.DOCKER)
    podman_cand = RuntimeCandidate("unix:///run/podman.sock", "podman", RuntimeType.PODMAN)
    resolved = resolve_container_runtime(
        RuntimeType.PODMAN,
        candidates=[docker_cand, podman_cand],
        probe=lambda c: c.expected_kind,
    )
    assert resolved.kind is RuntimeType.PODMAN

    assert _default_probe(docker_cand) is RuntimeType.DOCKER
    mock_client.close.assert_called()


@pytest.mark.parametrize(
    ("machine", "expected_arch"),
    [
        ("x86_64", "x86_64"),
        ("AMD64", "x86_64"),
        ("aarch64", "arm"),
        ("arm64", "arm"),
        ("riscv64", "unknown"),
    ],
)
def test_helpers_cpu_arch_and_exec_output_and_tcp_probe(
    monkeypatch: pytest.MonkeyPatch,
    machine: str,
    expected_arch: str,
) -> None:
    """Verify get_cpu_architecture, exec_output_to_bytes, and tcp_port_open helper branches."""
    monkeypatch.setattr("pytest_databases.helpers.platform.machine", lambda: machine)
    assert get_cpu_architecture() == expected_arch
    assert exec_output_to_bytes("hello") == b"hello"
    assert exec_output_to_bytes(iter([b"abc", b"def"])) == b"abcdef"

    monkeypatch.setattr("pytest_databases.helpers.socket.create_connection", lambda *_a, **_kw: MagicMock())
    assert tcp_port_open("127.0.0.1", 5432) is True

    def _fail_conn(*_a: object, **_kw: object) -> None:
        msg = "refused"
        raise OSError(msg)

    monkeypatch.setattr("pytest_databases.helpers.socket.create_connection", _fail_conn)
    assert tcp_port_open("127.0.0.1", 5432) is False
    assert exec_output_to_bytes(None) == b""


def test_runtime_edge_cases_credentials_context_xdg_and_probe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify @-in-password sanitization, None context name, empty XDG_RUNTIME_DIR, and ValueError probe skip."""
    candidate = RuntimeCandidate("tcp://user:p@ss@word@example.test:2376", "CONTAINER_HOST", None)
    with pytest.raises(RuntimeResolutionError) as exc_info:
        resolve_container_runtime(RuntimeType.DOCKER, candidates=[candidate], probe=lambda _: None)
    err = str(exc_info.value)
    assert "p@ss" not in err
    assert "word" not in err
    assert "***@example.test:2376" in err

    unnamed_ctx = MagicMock(Host="unix:///unnamed.sock", Name=None)
    ctx_candidates = discover_runtime_candidates(
        environment={"XDG_RUNTIME_DIR": ""},
        docker_context=unnamed_ctx,
        home=tmp_path,
        uid=1234,
    )
    assert ctx_candidates[0].context_name is None
    assert ctx_candidates[0].source == "Docker context"
    assert any(c.endpoint == "unix:///run/user/1234/podman/podman.sock" for c in ctx_candidates)

    def _raise_value_error(_self: ContainerRuntimeConfig) -> None:
        msg = "invalid port"
        raise ValueError(msg)

    monkeypatch.setattr(ContainerRuntimeConfig, "create_client", _raise_value_error)
    malformed = RuntimeCandidate("ssh://bad:notaport/podman.sock", "Podman connection", RuntimeType.PODMAN)
    assert _default_probe(malformed) is None


def test_helpers_url_ssl_env_port_and_template_staging_fixes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify build_service_url, PostgresTemplateSupport URLs, env_port trimming, SSL cache, and template staging."""
    assert unverified_ssl_context() is unverified_ssl_context()
    assert unverified_ssl_context().check_hostname is False
    assert unverified_ssl_context().verify_mode == ssl.CERT_NONE

    monkeypatch.setenv("TEST_EMPTY_PORT", "   ")
    assert env_port("TEST_EMPTY_PORT") is None
    monkeypatch.setenv("TEST_TRIM_PORT", " 5432 ")
    assert env_port("TEST_TRIM_PORT") == 5432

    assert (
        build_service_url(
            "postgresql",
            "::1",
            5432,
            user="u/1",
            password="p@ss:word",
            path="my db",
            query={"sslmode": "require", "application_name": "test app"},
        )
        == "postgresql://u%2F1:p%40ss%3Aword@[::1]:5432/my%20db?sslmode=require&application_name=test%20app"
    )
    assert build_service_url("postgresql", "[::1]", 5432, user="postgres", password="", path="app") == (
        "postgresql://postgres@[::1]:5432/app"
    )
    assert build_service_url("redis", "127.0.0.1", 6379, password="s@f", path="/0") == "redis://:s%40f@127.0.0.1:6379/0"
    assert build_service_url("http", "127.0.0.1", None, path="/health") == "http://127.0.0.1/health"

    @dataclasses.dataclass
    class _StubPg(PostgresTemplateSupport):
        host: str
        port: int
        user: str
        password: str
        database: str

    stub = _StubPg(host="127.0.0.1", port=5432, user="pg", password="", database="mydb")
    assert stub.dsn == "dbname=mydb user=pg host=127.0.0.1 port=5432"
    assert stub.connection_config == {"host": "127.0.0.1", "port": 5432, "user": "pg", "database": "mydb"}
    assert stub.uri == "postgresql://pg@127.0.0.1:5432/mydb"
    assert stub.url("postgresql+asyncpg", query={"ssl": "disable"}) == (
        "postgresql+asyncpg://pg@127.0.0.1:5432/mydb?ssl=disable"
    )

    recorded: list[tuple[str, str]] = []
    long_name = "a" * 60

    def _run_sql(database: str, sql: str, *, tuples_only: bool = False) -> tuple[int, bytes]:
        del tuples_only
        recorded.append((database, sql))
        if sql.startswith("SELECT 1 FROM pg_database"):
            return 0, b""
        if "RENAME TO" in sql:
            return 1, b"rename failed"
        return 0, b""

    with pytest.raises(RuntimeError, match="Failed to rename"):
        ensure_template(_run_sql, template_name=long_name, lock_dir=tmp_path)

    create_stmts = [sql for _, sql in recorded if sql.startswith("CREATE DATABASE")]
    assert len(create_stmts) == 1
    staging_db = create_stmts[0].split('"')[1]
    assert len(staging_db) <= 63
    assert staging_db.endswith("_staging")
    reset_stmts = [sql for _, sql in recorded if sql == f'ALTER DATABASE "{staging_db}" WITH is_template = false;']
    assert len(reset_stmts) == 2


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://example.com/resource",
        "file:///etc/passwd",
        "not-a-url",
        "",
    ],
)
def test_http_get_ok_accepts_ssl_context_and_send_http_request_rejects_bad_schemes(
    monkeypatch: pytest.MonkeyPatch,
    bad_url: str,
) -> None:
    """Verify lazy unverified SSL context, ssl_context forwarding in http_get_ok, and bad URL scheme rejection."""
    monkeypatch.setattr(helpers_mod, "_UNVERIFIED_SSL_CONTEXT", None)
    monkeypatch.setattr(helpers_mod, "_DIRECT_UNVERIFIED_OPENER", None)

    ctx = unverified_ssl_context()
    assert ctx is unverified_ssl_context()
    assert ctx.check_hostname is False
    assert ctx.verify_mode == ssl.CERT_NONE
    assert helpers_mod._UNVERIFIED_SSL_CONTEXT is ctx

    seen_calls: list[tuple[str, float, ssl.SSLContext | None]] = []

    def _fake_http_request(
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: object = None,
        timeout: float = 10.0,
        ssl_context: ssl.SSLContext | None = None,
    ) -> tuple[int, bytes]:
        del method, data, headers
        seen_calls.append((url, timeout, ssl_context))
        return (200, b"ok") if url.endswith("/ok") else (503, b"busy")

    monkeypatch.setattr(helpers_mod, "http_request", _fake_http_request)
    assert http_get_ok("https://127.0.0.1:8443/ok", timeout=3.5, ssl_context=ctx) is True
    assert http_get_ok("https://127.0.0.1:8443/fail", timeout=1.5, ssl_context=ctx) is False
    assert seen_calls == [
        ("https://127.0.0.1:8443/ok", 3.5, ctx),
        ("https://127.0.0.1:8443/fail", 1.5, ctx),
    ]

    def _raise_oserror(*_args: object, **_kwargs: object) -> tuple[int, bytes]:
        msg = "connection refused"
        raise OSError(msg)

    monkeypatch.setattr(helpers_mod, "http_request", _raise_oserror)
    assert http_get_ok("https://127.0.0.1:8443/down", ssl_context=ctx) is False

    fake_response = MagicMock()
    fake_response.status = 200
    fake_response.headers = {"X-Probe": "ok"}
    fake_response.read.return_value = b"pong"
    fake_response.__enter__.return_value = fake_response
    fake_response.__exit__.return_value = False
    fake_opener = MagicMock()
    fake_opener.open.return_value = fake_response
    monkeypatch.setattr(helpers_mod.urllib.request, "build_opener", MagicMock(return_value=fake_opener))

    status, resp_headers, body = send_http_request("https://127.0.0.1:8443/ok", ssl_context=ctx)
    assert (status, resp_headers, body) == (200, {"X-Probe": "ok"}, b"pong")
    assert helpers_mod._DIRECT_UNVERIFIED_OPENER is fake_opener

    with pytest.raises(ValueError, match="Only http:// and https://"):
        send_http_request(bad_url)
    if "://" in bad_url:
        req = urllib.request.Request("http://example.com")
        req.full_url = bad_url
        with pytest.raises(ValueError, match="Only http:// and https://"):
            send_http_request(req)


@pytest.mark.parametrize("secure", [False, True])
def test_s3_service_support_properties_and_ensure_bucket(
    monkeypatch: pytest.MonkeyPatch,
    secure: bool,
) -> None:
    """Verify S3ServiceSupport mixin properties, bucket creation delegation, and PostgresConnectionSupport export."""
    assert "S3ServiceSupport" in helpers_mod.__all__
    assert "PostgresConnectionSupport" in helpers_mod.__all__

    @dataclasses.dataclass
    class _StubS3(S3ServiceSupport):
        endpoint: str
        access_key: str
        secret_key: str
        secure: bool

    svc = _StubS3("127.0.0.1:9000", "test-access-key", "test-token-placeholder", secure)
    expected_scheme = "https" if secure else "http"
    expected_url = f"{expected_scheme}://127.0.0.1:9000"
    assert svc.endpoint_url == expected_url
    assert svc.fsspec_kwargs == {
        "endpoint_url": expected_url,
        "key": "test-access-key",
        "secret": "test-token-placeholder",
        "use_ssl": secure,
        "client_kwargs": {"endpoint_url": expected_url, "verify": False},
        "config_kwargs": {"s3": {"addressing_style": "path"}},
    }
    assert svc.obstore_kwargs == {
        "aws_endpoint": expected_url,
        "aws_access_key_id": "test-access-key",
        "aws_secret_access_key": "test-token-placeholder",
        "aws_virtual_hosted_style_request": False,
        "client_options": {"allow_http": not secure},
    }

    bucket_calls: list[tuple[str, str, str, str]] = []

    def _fake_create_bucket(endpoint_url: str, bucket_name: str, *, access_key: str, secret_key: str) -> bool:
        bucket_calls.append((endpoint_url, bucket_name, access_key, secret_key))
        return True

    monkeypatch.setattr(helpers_mod, "create_s3_bucket", _fake_create_bucket)
    svc.ensure_bucket("artifacts")
    assert bucket_calls == [(expected_url, "artifacts", "test-access-key", "test-token-placeholder")]

    @dataclasses.dataclass
    class _StubConn(PostgresConnectionSupport):
        host: str
        port: int
        user: str
        password: str
        database: str

    conn = _StubConn("127.0.0.1", 5432, "pg", "test-token-placeholder", "appdb")
    assert conn.dsn == "dbname=appdb user=pg host=127.0.0.1 port=5432 password=test-token-placeholder"
    assert conn.uri == "postgresql://pg:test-token-placeholder@127.0.0.1:5432/appdb"


def test_container_file_lock_and_run_container_init_scripts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify container_file_lock placeholder/mock/tempdir handling and run_container_init_scripts lifecycle."""
    container = MagicMock(id="  abcdef1234567890fedcba  ")
    templated_lock = container_file_lock(
        container,
        "svc_{container_id}_{container_id_short}.lock",
        lock_dir=tmp_path,
        timeout=5.0,
    )
    assert isinstance(templated_lock, filelock.FileLock)
    with templated_lock:
        assert (tmp_path / "svc_abcdef1234567890fedcba_abcdef123456.lock").exists()

    literal_lock = container_file_lock("raw_container_id", "literal.lock", lock_dir=tmp_path)
    assert isinstance(literal_lock, filelock.FileLock)
    with literal_lock:
        assert (tmp_path / "literal.lock").exists()

    fallback_dir = tmp_path / "fallback_tmp"
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(fallback_dir))
    mock_lock = container_file_lock("cid1234567890123", "guard.lock", lock_dir=MagicMock())
    assert isinstance(mock_lock, filelock.FileLock)
    assert mock_lock.lock_file == str(fallback_dir / "guard.lock")

    for invalid_container in (MagicMock(), MagicMock(id=None), MagicMock(id="   "), object(), ""):
        null_cm = container_file_lock(invalid_container, "{container_id}.lock", lock_dir=tmp_path / "unused")
        assert isinstance(null_cm, contextlib.nullcontext)
    assert not (tmp_path / "unused").exists()

    init_once_calls = 0

    def _init_action() -> None:
        nonlocal init_once_calls
        init_once_calls += 1

    assert run_container_init_once("cid123", "scope", "fp1", _init_action, lock_dir=MagicMock()) is True
    assert init_once_calls == 1
    assert len(list(fallback_dir.glob("pytest-databases-init-*.done"))) == 1

    assert (
        run_container_init_scripts(
            container,
            "db:empty",
            None,
            lambda _sql: (0, b""),
            error_prefix="Init failed",
            lock_dir=tmp_path,
        )
        is False
    )

    executed_fail: list[str] = []

    def _failing_exec(stmt: str) -> tuple[int, bytes]:
        executed_fail.append(stmt)
        if "FAIL" in stmt:
            return 2, b"syntax error"
        return 0, b""

    with pytest.raises(RuntimeError, match=r"SQL init failed \(exit 2\): syntax error"):
        run_container_init_scripts(
            container,
            "db:fail",
            ["SELECT 1", "FAIL NOW"],
            _failing_exec,
            error_prefix="SQL init failed",
            lock_dir=tmp_path / "fail_locks",
        )
    assert executed_fail == ["SELECT 1", "FAIL NOW"]
    assert list((tmp_path / "fail_locks").glob("*.done")) == []

    executed_ok: list[str] = []
    seen_sep_inputs: list[tuple[str, ...]] = []
    script_file = tmp_path / "seed.sql"
    script_file.write_text("INSERT INTO t VALUES (1);", encoding="utf-8")

    def _fingerprint(stmts: object) -> str:
        items = tuple(str(item) for item in stmts) if isinstance(stmts, (list, tuple)) else ()
        seen_sep_inputs.append(items)
        return "custom-fp-01"

    def _ok_exec(stmt: str) -> tuple[int, bytes]:
        executed_ok.append(stmt)
        return 0, b"ok"

    assert (
        run_container_init_scripts(
            container,
            "db:ok",
            ["CREATE TABLE t (id INT);", script_file],
            _ok_exec,
            error_prefix="SQL init failed",
            separator="\n--\n",
            fingerprint_fn=_fingerprint,
            lock_dir=tmp_path / "ok_locks",
        )
        is True
    )
    assert (
        run_container_init_scripts(
            container,
            "db:ok",
            ["CREATE TABLE t (id INT);", script_file],
            _ok_exec,
            error_prefix="SQL init failed",
            separator="\n--\n",
            fingerprint_fn=_fingerprint,
            lock_dir=tmp_path / "ok_locks",
        )
        is False
    )
    assert executed_ok == ["CREATE TABLE t (id INT);", "INSERT INTO t VALUES (1);"]
    assert len(seen_sep_inputs) == 2


@pytest.mark.parametrize(
    ("status", "ok_statuses", "require_2xx", "should_raise"),
    [
        (200, (), False, False),
        (302, (), False, False),
        (302, (), True, True),
        (204, (), True, False),
        (409, (409,), True, False),
        (404, (409,), False, True),
    ],
)
def test_start_loopback_http_proxy_and_raise_for_http_status(
    status: int,
    ok_statuses: tuple[int, ...],
    require_2xx: bool,
    should_raise: bool,
) -> None:
    """Verify start_loopback_http_proxy bind/teardown and raise_for_http_status status/header/body rules."""

    class _PingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"pong"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _PingHandler)
    with start_loopback_http_proxy(server) as (host, port):
        assert host == "127.0.0.1"
        assert port > 0
        assert http_request(f"http://{host}:{port}/ping", timeout=2.0) == (200, b"pong")
    assert tcp_port_open(host, port, timeout=0.2) is False

    url = "http://127.0.0.1:8080/items"
    headers = {"X-Test": "1"}
    body = b'{"error":"detail"}'
    if should_raise:
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            raise_for_http_status(url, status, body, headers=headers, ok_statuses=ok_statuses, require_2xx=require_2xx)
        err = exc_info.value
        try:
            assert err.code == status
            assert err.headers["X-Test"] == "1"
            assert err.read() == body
        finally:
            err.close()
    else:
        raise_for_http_status(url, status, body, headers=headers, ok_statuses=ok_statuses, require_2xx=require_2xx)


@pytest.mark.parametrize(
    ("raw_int", "expected_int"),
    [
        (None, 7),
        ("   ", 7),
        (" 42 ", 42),
    ],
)
def test_fixture_and_env_helpers(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    raw_int: str | None,
    expected_int: int,
) -> None:
    """Verify fixture lookup helpers and env/command normalization utilities."""
    assert has_external_fixture_override(request, "docker_service") is False
    assert has_external_fixture_override(request, "nonexistent_fixture_xyz") is False
    assert has_external_fixture_override(request, "tmp_path") is True
    assert first_registered_fixture(request, ["missing_fixture_1", "docker_service", "tmp_path"]) == "docker_service"
    assert first_registered_fixture(request, ["missing_fixture_1", "missing_fixture_2"]) is None

    if raw_int is None:
        monkeypatch.delenv("TEST_POS_INT", raising=False)
    else:
        monkeypatch.setenv("TEST_POS_INT", raw_int)
    assert env_positive_int("TEST_POS_INT", 7) == expected_int

    for invalid_int in ("0", "-3", "not-an-int"):
        monkeypatch.setenv("TEST_POS_INT", invalid_int)
        with pytest.raises(ValueError):
            env_positive_int("TEST_POS_INT", 7)

    monkeypatch.delenv("TEST_ENV_STR", raising=False)
    assert env_str("TEST_ENV_STR") is None
    assert env_str("TEST_ENV_STR", "fallback") == "fallback"
    monkeypatch.setenv("TEST_ENV_STR", "   ")
    assert env_str("TEST_ENV_STR", "fallback") == "fallback"
    monkeypatch.setenv("TEST_ENV_STR", "  value-1  ")
    assert env_str("TEST_ENV_STR", "fallback") == "value-1"

    monkeypatch.delenv("TEST_ENV_CMD", raising=False)
    assert env_command("TEST_ENV_CMD") is None
    monkeypatch.setenv("TEST_ENV_CMD", "   ")
    assert env_command("TEST_ENV_CMD") is None
    monkeypatch.setenv("TEST_ENV_CMD", '  --flag "hello world" -n 2  ')
    assert env_command("TEST_ENV_CMD") == ["--flag", "hello world", "-n", "2"]

    assert normalize_command(None) is None
    assert normalize_command("echo hi") == "echo hi"
    assert normalize_command(("echo", "hi")) == ["echo", "hi"]
