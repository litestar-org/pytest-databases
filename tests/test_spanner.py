"""Tests for Cloud Spanner emulator container service fixtures."""

from __future__ import annotations

import io
import json
import logging
import os
import socket
import sys
import threading
import types
import urllib.error
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from pytest_databases.docker import spanner as spanner_mod
from pytest_databases.docker.spanner import (
    _SPANNER_LOGGER_NAMES,
    DEFAULT_SPANNER_STARTUP_TIMEOUT,
    SpannerService,
    _install_closed_stream_guard,
    _send_spanner_request_with_retry,
    bootstrap_spanner_emulator,
    configure_spanner_emulator_client_guards,
    provide_spanner_service,
    pytest_configure,
    pytest_unconfigure,
    restore_spanner_closed_stream_guards,
    spanner_connection,
    spanner_service,
    spanner_startup_timeout,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_plugin_imports_without, run_recording_deprecations, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

pytest_plugins = ["pytest_databases.docker.spanner"]
pytestmark = pytest.mark.usefixtures("_restore_spanner_guards")


@pytest.fixture
def _restore_spanner_guards() -> Generator[None, None, None]:
    restore_spanner_closed_stream_guards()
    try:
        yield
    finally:
        restore_spanner_closed_stream_guards()


@contextmanager
def _spanner_loopback_server(
    statuses: list[int],
    recorded_urls: list[str] | None = None,
    recorded_payloads: list[dict[str, Any]] | None = None,
) -> Generator[int, None, None]:
    """Run a loopback HTTP server returning a deterministic sequence of status codes under poisoned proxies.

    Yields:
        Bound TCP port on 127.0.0.1.
    """
    remaining = list(statuses)
    port_holder = [0]

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            if recorded_urls is not None:
                recorded_urls.append(f"http://127.0.0.1:{port_holder[0]}{self.path}")
            if recorded_payloads is not None:
                recorded_payloads.append(json.loads(raw_body.decode("utf-8")))
            status = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            body = b"{}" if status < 400 else b'{"error": "spanner error"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            return

    saved_proxies = {
        var: os.environ.get(var)
        for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    }
    for var in saved_proxies:
        os.environ[var] = "http://127.0.0.1:1"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port_holder[0] = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port_holder[0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        for var, prev in saved_proxies.items():
            if prev is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = prev


def test_xdist_spanner_isolation_level_default(xdist_spanner_isolation_level: str) -> None:
    """Ensure xdist_spanner_isolation_level defaults to database."""
    assert xdist_spanner_isolation_level == "database"


def test_spanner_deprecated_connection_and_properties() -> None:
    """Verify spanner_connection, SpannerService.credentials, and SpannerService.client_options emit DeprecationWarning."""
    service = SpannerService(
        host="127.0.0.1",
        port=9010,
        container=MagicMock(),
        project="emulator-test-project",
        instance_name="emulator-test-instance",
        database_name="emulator-test-database",
        rest_port=9020,
    )
    mock_creds_mod = MagicMock()
    mock_options_mod = MagicMock()
    mock_spanner_mod = MagicMock()
    mock_client = MagicMock()
    mock_spanner_mod.Client.return_value = mock_client

    def fake_import(name: str) -> MagicMock:
        if name == "google.auth.credentials":
            return mock_creds_mod
        if name == "google.api_core.client_options":
            return mock_options_mod
        return mock_spanner_mod

    with patch("importlib.import_module", side_effect=fake_import):
        with pytest.warns(DeprecationWarning, match=r"SpannerService\.credentials") as credentials_record:
            assert service.credentials is mock_creds_mod.AnonymousCredentials.return_value
        with pytest.warns(DeprecationWarning, match=r"SpannerService\.client_options") as options_record:
            assert service.client_options is mock_options_mod.ClientOptions.return_value
        with pytest.warns(DeprecationWarning, match="spanner_connection") as connection_record:
            gen = unwrap_fixture(spanner_connection)(service)
            client = next(gen)
            assert client is mock_client
            with pytest.raises(StopIteration):
                next(gen)

    for record in (credentials_record, options_record, connection_record):
        assert len(record) == 1
        assert record[0].filename == __file__
    mock_options_mod.ClientOptions.assert_called_with(api_endpoint="127.0.0.1:9010")
    mock_client.close.assert_called_once_with()


def test_spanner_service_accepts_deprecated_credentials_argument() -> None:
    """Verify the v0.19.0 ``credentials=`` constructor argument warns once and is ignored."""
    with pytest.warns(DeprecationWarning, match="Passing 'credentials' to SpannerService") as record:
        service = SpannerService(
            container=MagicMock(),
            host="127.0.0.1",
            port=9010,
            project="p",
            database_name="d",
            instance_name="i",
            credentials=object(),
        )

    assert len(record) == 1
    assert record[0].filename == __file__
    assert "credentials" not in vars(service)
    assert service.endpoint == "127.0.0.1:9010"


def test_spanner_database_isolation_naming() -> None:
    """Ensure database isolation preserves shared container name and suffixes database."""
    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_service = ServiceContainer(container=mock_container, host="127.0.0.1", port=9010)
    mock_docker.run.return_value.__enter__.return_value = mock_service
    mock_docker.resolve_port.return_value = 39020

    with (
        patch("pytest_databases.docker.spanner.get_xdist_worker_num", return_value=1),
        patch("pytest_databases.docker.spanner.bootstrap_spanner_emulator") as mock_bootstrap,
        provide_spanner_service(
            docker_service=mock_docker,
            spanner_image="emulator:latest",
            spanner_project="test-proj",
            spanner_instance_name="test-inst",
            spanner_database_name="test-db",
            isolation_level="database",
        ) as service,
    ):
        assert service.database_name == "test-db_1"
        assert service.rest_port == 39020

    call_kwargs = mock_docker.run.call_args[1]
    assert call_kwargs["name"] == "spanner"
    assert call_kwargs["transient"] is False
    mock_bootstrap.assert_called_once_with(
        "127.0.0.1",
        39020,
        project="test-proj",
        instance_name="test-inst",
        database_name="test-db_1",
    )


def test_spanner_server_isolation_naming() -> None:
    """Ensure server isolation suffixes container name and retains database name."""
    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_service = ServiceContainer(container=mock_container, host="127.0.0.1", port=9010)
    mock_docker.run.return_value.__enter__.return_value = mock_service
    mock_docker.resolve_port.return_value = 39020

    with (
        patch("pytest_databases.docker.spanner.get_xdist_worker_num", return_value=1),
        patch("pytest_databases.docker.spanner.bootstrap_spanner_emulator"),
        provide_spanner_service(
            docker_service=mock_docker,
            spanner_image="emulator:latest",
            spanner_project="test-proj",
            spanner_instance_name="test-inst",
            spanner_database_name="test-db",
            isolation_level="server",
        ) as service,
    ):
        assert service.database_name == "test-db"

    call_kwargs = mock_docker.run.call_args[1]
    assert call_kwargs["name"] == "spanner_1"
    assert call_kwargs["transient"] is True


def test_bootstrap_spanner_emulator_rest_calls() -> None:
    """Ensure bootstrap_spanner_emulator sends REST POST requests."""
    recorded_urls: list[str] = []
    recorded_payloads: list[dict[str, Any]] = []

    with _spanner_loopback_server([200], recorded_urls=recorded_urls, recorded_payloads=recorded_payloads) as port:
        bootstrap_spanner_emulator(
            "127.0.0.1",
            port,
            project="test-proj",
            instance_name="test-inst",
            database_name="test-db",
        )

    assert len(recorded_urls) == 2
    assert recorded_urls[0] == f"http://127.0.0.1:{port}/v1/projects/test-proj/instances"
    assert recorded_payloads[0]["instanceId"] == "test-inst"
    assert recorded_urls[1] == f"http://127.0.0.1:{port}/v1/projects/test-proj/instances/test-inst/databases"
    assert recorded_payloads[1]["createStatement"] == "CREATE DATABASE `test-db`"


def test_bootstrap_spanner_emulator_handles_409() -> None:
    """Ensure bootstrap_spanner_emulator treats HTTP 409 conflict as success."""
    recorded_urls: list[str] = []
    with _spanner_loopback_server([409], recorded_urls=recorded_urls) as port:
        bootstrap_spanner_emulator(
            "127.0.0.1",
            port,
            project="test-proj",
            instance_name="test-inst",
            database_name="test-db",
        )
    assert len(recorded_urls) == 2
    assert recorded_urls[0] == f"http://127.0.0.1:{port}/v1/projects/test-proj/instances"
    assert recorded_urls[1] == f"http://127.0.0.1:{port}/v1/projects/test-proj/instances/test-inst/databases"


def test_bootstrap_spanner_emulator_raises_on_500() -> None:
    """Ensure bootstrap_spanner_emulator raises HTTPError on 500 error."""
    with _spanner_loopback_server([500]) as port, pytest.raises(urllib.error.HTTPError) as exc_info:
        bootstrap_spanner_emulator(
            "127.0.0.1",
            port,
            project="test-proj",
            instance_name="test-inst",
            database_name="test-db",
        )
    assert exc_info.value.code == 500


def test_send_spanner_request_with_retry_retries_503_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _send_spanner_request_with_retry retries transient 503 responses and succeeds on 200."""
    monkeypatch.setattr("pytest_databases.docker.spanner.time.sleep", lambda _: None)
    recorded_urls: list[str] = []
    with _spanner_loopback_server([503, 200], recorded_urls=recorded_urls) as port:
        _send_spanner_request_with_retry(
            f"http://127.0.0.1:{port}/v1/projects/p/instances",
            {"instanceId": "inst"},
            max_attempts=3,
        )
    assert len(recorded_urls) == 2


def test_plugin_imports_without_google_cloud_spanner(pytester: pytest.Pytester) -> None:
    """Verify spanner plugin imports cleanly without google-cloud-spanner installed."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.spanner",
        ("google.cloud.spanner", "google.api_core.client_options", "google.auth.credentials"),
        expected_attrs=("SpannerService", "provide_spanner_service", "spanner_service"),
    )


def test_service_fixture(pytester: pytest.Pytester) -> None:
    """Verify spanner_service starts and provisions a database via REST."""
    pytester.makepyfile("""
    import json

    from pytest_databases import helpers

    pytest_plugins = ["pytest_databases.docker.spanner"]

    def test_spanner_service(spanner_service) -> None:
        assert spanner_service.endpoint == f"{spanner_service.host}:{spanner_service.port}"
        assert spanner_service.rest_endpoint == f"{spanner_service.host}:{spanner_service.rest_port}"

        status, body = helpers.http_request(
            f"http://{spanner_service.rest_endpoint}/v1/{spanner_service.database_path}/sessions",
            method="POST",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            timeout=5.0,
        )
        assert status == 200, body.decode("utf-8", errors="replace")
        session_name = json.loads(body.decode("utf-8"))["name"]
        try:
            sql_status, sql_body = helpers.http_request(
                f"http://{spanner_service.rest_endpoint}/v1/{session_name}:executeSql",
                method="POST",
                data=json.dumps({"sql": "SELECT 1"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                timeout=5.0,
            )
            assert sql_status == 200, sql_body.decode("utf-8", errors="replace")
            payload = json.loads(sql_body.decode("utf-8"))
            assert payload["rows"] == [["1"]]
        finally:
            delete_status, delete_body = helpers.http_request(
                f"http://{spanner_service.rest_endpoint}/v1/{session_name}",
                method="DELETE",
                timeout=5.0,
            )
            assert delete_status == 200, delete_body.decode("utf-8", errors="replace")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_send_spanner_request_with_retry_urlerror_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _send_spanner_request_with_retry retries URLError and raises after max attempts."""
    monkeypatch.setattr("pytest_databases.docker.spanner.time.sleep", lambda _: None)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]

    with pytest.raises(urllib.error.URLError):
        _send_spanner_request_with_retry(
            f"http://127.0.0.1:{closed_port}/v1/projects/p/instances",
            {"instanceId": "inst"},
            max_attempts=2,
        )


def test_spanner_service_emulator_host_property() -> None:
    """Verify SpannerService.emulator_host exposes host:port for SPANNER_EMULATOR_HOST."""
    service = SpannerService(
        host="127.0.0.1",
        port=9010,
        container=MagicMock(),
        project="test-proj",
        instance_name="test-inst",
        database_name="test-db",
    )
    assert service.emulator_host == "127.0.0.1:9010"
    assert service.database_path == "projects/test-proj/instances/test-inst/databases/test-db"
    assert service.url() == "spanner+spanner:///projects/test-proj/instances/test-inst/databases/test-db"
    assert service.url("spanner") == "spanner:///projects/test-proj/instances/test-inst/databases/test-db"


@pytest.mark.parametrize(
    ("preset_metrics", "expected_inside", "expected_after"),
    [
        (None, "true", None),
        ("false", "false", "false"),
    ],
)
def test_configure_spanner_emulator_client_guards_metrics_env(
    monkeypatch: pytest.MonkeyPatch,
    preset_metrics: str | None,
    expected_inside: str,
    expected_after: str | None,
) -> None:
    """Verify SPANNER_DISABLE_BUILTIN_METRICS defaults to true and restores prior environment state."""
    if preset_metrics is None:
        monkeypatch.delenv("SPANNER_DISABLE_BUILTIN_METRICS", raising=False)
    else:
        monkeypatch.setenv("SPANNER_DISABLE_BUILTIN_METRICS", preset_metrics)

    with configure_spanner_emulator_client_guards():
        assert os.environ.get("SPANNER_DISABLE_BUILTIN_METRICS") == expected_inside

    assert os.environ.get("SPANNER_DISABLE_BUILTIN_METRICS") == expected_after


def _register_fake_spanner_modules(monkeypatch: pytest.MonkeyPatch) -> tuple[type[Any], type[Any]]:
    """Register synthetic sync and async Spanner session manager modules in ``sys.modules``."""
    google_pkg = types.ModuleType("google")
    cloud_pkg = types.ModuleType("google.cloud")
    spanner_pkg = types.ModuleType("google.cloud.spanner_v1")
    async_pkg = types.ModuleType("google.cloud.spanner_v1._async")
    sync_mod = types.ModuleType("google.cloud.spanner_v1.database_sessions_manager")
    async_mod = types.ModuleType("google.cloud.spanner_v1._async.database_sessions_manager")

    class _SyncManager:
        _MAINTENANCE_THREAD_POLLING_INTERVAL = timedelta(seconds=300)

    class _AsyncManager:
        _MAINTENANCE_THREAD_POLLING_INTERVAL = timedelta(seconds=600)

    sync_mod.DatabaseSessionsManager = _SyncManager  # type: ignore[attr-defined]
    async_mod.DatabaseSessionsManager = _AsyncManager  # type: ignore[attr-defined]
    spanner_pkg.database_sessions_manager = sync_mod  # type: ignore[attr-defined]
    async_pkg.database_sessions_manager = async_mod  # type: ignore[attr-defined]
    spanner_pkg._async = async_pkg  # type: ignore[attr-defined]
    cloud_pkg.spanner_v1 = spanner_pkg  # type: ignore[attr-defined]
    google_pkg.cloud = cloud_pkg  # type: ignore[attr-defined]
    for mod in (google_pkg, cloud_pkg, spanner_pkg, async_pkg, sync_mod, async_mod):
        monkeypatch.setitem(sys.modules, mod.__name__, mod)
    return _SyncManager, _AsyncManager


def test_configure_spanner_emulator_client_guards_sessions_and_loggers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify maintenance polling intervals, logger levels, and closed-stream ValueError handling restore on exit."""
    sync_mgr, async_mgr = _register_fake_spanner_modules(monkeypatch)
    parent_logger = logging.getLogger("google.cloud")
    target_logger = logging.getLogger(_SPANNER_LOGGER_NAMES[0])
    error_logger = logging.getLogger(_SPANNER_LOGGER_NAMES[1])
    orig_levels = (parent_logger.level, target_logger.level, error_logger.level)
    parent_logger.setLevel(logging.ERROR)
    target_logger.setLevel(logging.NOTSET)
    error_logger.setLevel(logging.INFO)

    healthy_stream = io.StringIO()
    healthy_handler = logging.StreamHandler(healthy_stream)
    closed_stream = io.StringIO()
    closed_stream.close()
    closed_handler = logging.StreamHandler(closed_stream)
    error_logger.addHandler(closed_handler)
    error_logger.addHandler(healthy_handler)
    orig_error_call = error_logger.callHandlers

    try:
        with configure_spanner_emulator_client_guards():
            assert timedelta(milliseconds=100) == sync_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
            assert timedelta(milliseconds=100) == async_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
            assert target_logger.level == logging.NOTSET
            assert target_logger.getEffectiveLevel() == logging.ERROR
            assert error_logger.level == logging.WARNING

            record = logging.LogRecord("x", logging.WARNING, __file__, 1, "healthy-msg", (), None)
            error_logger.callHandlers(record)
            assert "healthy-msg" in healthy_stream.getvalue()
            target_logger.callHandlers(record)

        assert timedelta(seconds=300) == sync_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
        assert timedelta(seconds=600) == async_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
        assert target_logger.level == logging.NOTSET
        assert error_logger.level == logging.INFO
        assert error_logger.callHandlers is not orig_error_call

        post_exit_record = logging.LogRecord("x", logging.WARNING, __file__, 1, "post-exit-msg", (), None)
        error_logger.callHandlers(post_exit_record)
        assert "post-exit-msg" in healthy_stream.getvalue()

        pytest_unconfigure(MagicMock())
        assert error_logger.callHandlers == orig_error_call
    finally:
        error_logger.removeHandler(closed_handler)
        error_logger.removeHandler(healthy_handler)
        parent_logger.setLevel(orig_levels[0])
        target_logger.setLevel(orig_levels[1])
        error_logger.setLevel(orig_levels[2])


def _make_mux_record() -> logging.LogRecord:
    return logging.LogRecord(
        "google.cloud.spanner_v1.session",
        logging.WARNING,
        __file__,
        1,
        "Created multiplexed session.",
        (),
        None,
    )


def test_configure_spanner_emulator_client_guards_reentrant_refcounting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nested, interleaved, and mixed guard contexts use reference counting and unconfigure idempotently."""
    monkeypatch.delenv("SPANNER_DISABLE_BUILTIN_METRICS", raising=False)
    sync_mgr, async_mgr = _register_fake_spanner_modules(monkeypatch)
    error_logger = logging.getLogger(_SPANNER_LOGGER_NAMES[1])
    session_logger = logging.getLogger("google.cloud.spanner_v1.session")
    orig_error_level = error_logger.level
    orig_session_filters = list(session_logger.filters)
    error_logger.setLevel(logging.INFO)
    orig_error_call = error_logger.callHandlers
    mux_record = _make_mux_record()

    try:
        with configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=True):
            assert os.environ.get("SPANNER_DISABLE_BUILTIN_METRICS") == "true"
            assert timedelta(milliseconds=100) == sync_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
            assert error_logger.level == logging.WARNING
            assert session_logger.filter(mux_record) is False

            with configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=True):
                restore_spanner_closed_stream_guards()
                assert error_logger.callHandlers is not orig_error_call
                assert session_logger.filter(mux_record) is False

            assert os.environ.get("SPANNER_DISABLE_BUILTIN_METRICS") == "true"
            assert timedelta(milliseconds=100) == sync_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
            assert timedelta(milliseconds=100) == async_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
            assert error_logger.level == logging.WARNING
            assert session_logger.filter(mux_record) is False

        assert "SPANNER_DISABLE_BUILTIN_METRICS" not in os.environ
        assert timedelta(seconds=300) == sync_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
        assert timedelta(seconds=600) == async_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
        assert error_logger.level == logging.INFO
        assert list(session_logger.filters) == orig_session_filters
        assert error_logger.callHandlers is not orig_error_call

        pytest_unconfigure(MagicMock())
        pytest_unconfigure(MagicMock())
        assert error_logger.callHandlers == orig_error_call

        with configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=False):
            assert bool(session_logger.filter(mux_record)) is True
            with configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=True):
                assert session_logger.filter(mux_record) is False
            assert bool(session_logger.filter(mux_record)) is True
            assert os.environ.get("SPANNER_DISABLE_BUILTIN_METRICS") == "true"
            assert error_logger.level == logging.WARNING
        assert "SPANNER_DISABLE_BUILTIN_METRICS" not in os.environ
        assert error_logger.level == logging.INFO
    finally:
        error_logger.setLevel(orig_error_level)


def test_configure_spanner_emulator_client_guards_interleaved_and_prewrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify out-of-order interleaved exit and already-wrapped logger guard skip."""
    monkeypatch.delenv("SPANNER_DISABLE_BUILTIN_METRICS", raising=False)
    sync_mgr, _ = _register_fake_spanner_modules(monkeypatch)
    error_logger = logging.getLogger(_SPANNER_LOGGER_NAMES[1])
    session_logger = logging.getLogger("google.cloud.spanner_v1.session")
    orig_error_level = error_logger.level
    orig_session_filters = list(session_logger.filters)
    error_logger.setLevel(logging.INFO)
    orig_error_call = error_logger.callHandlers
    mux_record = _make_mux_record()

    try:
        first_stack = ExitStack()
        second_stack = ExitStack()
        try:
            first_stack.enter_context(configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=False))
            assert bool(session_logger.filter(mux_record)) is True
            second_stack.enter_context(configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=True))
            assert session_logger.filter(mux_record) is False

            first_stack.close()
            assert os.environ.get("SPANNER_DISABLE_BUILTIN_METRICS") == "true"
            assert timedelta(milliseconds=100) == sync_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
            assert error_logger.level == logging.WARNING
            assert session_logger.filter(mux_record) is False

            second_stack.close()
            assert "SPANNER_DISABLE_BUILTIN_METRICS" not in os.environ
            assert timedelta(seconds=300) == sync_mgr._MAINTENANCE_THREAD_POLLING_INTERVAL
            assert error_logger.level == logging.INFO
            assert list(session_logger.filters) == orig_session_filters
        finally:
            second_stack.close()
            first_stack.close()

        pytest_unconfigure(MagicMock())
        assert error_logger.callHandlers == orig_error_call

        pre_wrapped_logger = logging.getLogger(_SPANNER_LOGGER_NAMES[2])
        orig_pre_wrapped_call = pre_wrapped_logger.callHandlers
        _install_closed_stream_guard(pre_wrapped_logger)
        try:
            with configure_spanner_emulator_client_guards():
                pass
            pytest_unconfigure(MagicMock())
            assert pre_wrapped_logger.callHandlers is not None
            assert callable(pre_wrapped_logger.callHandlers)
        finally:
            setattr(pre_wrapped_logger, "callHandlers", orig_pre_wrapped_call)
    finally:
        error_logger.setLevel(orig_error_level)


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        (None, DEFAULT_SPANNER_STARTUP_TIMEOUT),
        ("120", 120),
        ("   ", DEFAULT_SPANNER_STARTUP_TIMEOUT),
        ("0", ValueError),
        ("-1", ValueError),
        ("bad", ValueError),
    ],
)
def test_spanner_startup_timeout_fixture_and_wiring(
    monkeypatch: pytest.MonkeyPatch,
    env_value: str | None,
    expected: int | type[ValueError],
) -> None:
    """Verify spanner_startup_timeout parsing and timeout forwarding into provide_spanner_service."""
    if env_value is None:
        monkeypatch.delenv("SPANNER_STARTUP_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("SPANNER_STARTUP_TIMEOUT", env_value)

    timeout_fn = unwrap_fixture(spanner_startup_timeout)
    if expected is ValueError:
        with pytest.raises(ValueError):
            timeout_fn()
        return

    resolved = timeout_fn()
    assert resolved == expected

    monkeypatch.setattr("pytest_databases.docker.spanner.bootstrap_spanner_emulator", lambda *_a, **_kw: None)
    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=9010,
        container=MagicMock(),
    )
    mock_docker.run.return_value.__exit__.return_value = False
    mock_docker.resolve_port.return_value = 9020

    with provide_spanner_service(
        mock_docker,
        "emulator:latest",
        "p",
        "i",
        "d",
        timeout=resolved,
    ):
        pass
    assert mock_docker.run.call_args.kwargs["timeout"] == resolved

    mock_docker.reset_mock()
    gen = unwrap_fixture(spanner_service)(
        mock_docker,
        "database",
        "emulator:latest",
        "p",
        "i",
        "d",
        resolved,
        None,
        None,
        None,
        None,
        None,
    )
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)
    assert mock_docker.run.call_args.kwargs["timeout"] == resolved


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_name", "expected"),
    [
        pytest.param("SPANNER_PORT", None, "spanner_port", None, id="port-unset"),
        pytest.param("SPANNER_PORT", "   ", "spanner_port", None, id="port-blank"),
        pytest.param("SPANNER_PORT", " 19010 ", "spanner_port", 19010, id="port-set"),
        pytest.param("SPANNER_PORT", "0", "spanner_port", ValueError, id="port-zero"),
        pytest.param("SPANNER_PORT", "70000", "spanner_port", ValueError, id="port-high"),
        pytest.param("SPANNER_PORT", "bad", "spanner_port", ValueError, id="port-non-int"),
        pytest.param("SPANNER_MEM_LIMIT", None, "spanner_mem_limit", None, id="mem-unset"),
        pytest.param("SPANNER_MEM_LIMIT", "   ", "spanner_mem_limit", None, id="mem-blank"),
        pytest.param("SPANNER_MEM_LIMIT", " 1g ", "spanner_mem_limit", "1g", id="mem-set"),
        pytest.param("SPANNER_PLATFORM", None, "spanner_platform", None, id="platform-unset"),
        pytest.param("SPANNER_PLATFORM", "   ", "spanner_platform", None, id="platform-blank"),
        pytest.param("SPANNER_PLATFORM", " linux/amd64 ", "spanner_platform", "linux/amd64", id="platform-set"),
    ],
)
def test_spanner_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_name: str,
    expected: object,
) -> None:
    """Verify Spanner tuning fixtures parse env overrides and forward options to DockerService.run."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)

    fixture_fn = unwrap_fixture(getattr(spanner_mod, fixture_name))
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            fixture_fn()
        return

    assert fixture_fn() == expected
    assert unwrap_fixture(spanner_mod.spanner_tmpfs)() is None
    assert unwrap_fixture(spanner_mod.spanner_env)() is None

    monkeypatch.setattr(spanner_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(spanner_mod, "bootstrap_spanner_emulator", lambda *_a, **_kw: None)
    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=19010,
        container=MagicMock(),
    )
    mock_docker.run.return_value.__exit__.return_value = False
    mock_docker.resolve_port.return_value = 9020

    env_override: Mapping[str, str] = MappingProxyType({"SPANNER_EMULATOR_LOG_LEVEL": "debug"})
    gen = unwrap_fixture(spanner_service)(
        mock_docker,
        "database",
        "emulator:latest",
        "p",
        "i",
        "d",
        90,
        19010,
        {"/var/lib/spanner": "size=64m"},
        "1g",
        env_override,
        "linux/amd64",
    )
    svc = next(gen)
    assert svc.port == 19010
    with pytest.raises(StopIteration):
        next(gen)

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["host_port"] == 19010
    assert run_kwargs["timeout"] == 90
    assert run_kwargs["tmpfs"] == {"/var/lib/spanner": "size=64m"}
    assert run_kwargs["mem_limit"] == "1g"
    assert run_kwargs["platform"] == "linux/amd64"
    assert run_kwargs["extra_ports"] == {9020: None}
    assert type(run_kwargs["env"]) is dict
    assert run_kwargs["env"] == {"SPANNER_EMULATOR_LOG_LEVEL": "debug"}

    mock_docker.reset_mock()
    with provide_spanner_service(
        mock_docker,
        "emulator:latest",
        "p",
        "i",
        "d",
    ):
        pass
    default_kwargs = mock_docker.run.call_args.kwargs
    assert default_kwargs["host_port"] is None
    assert default_kwargs["timeout"] == DEFAULT_SPANNER_STARTUP_TIMEOUT
    assert default_kwargs["tmpfs"] is None
    assert default_kwargs["mem_limit"] is None
    assert default_kwargs["env"] is None
    assert default_kwargs["platform"] is None
    assert default_kwargs["extra_ports"] == {9020: None}


def test_provide_spanner_service_activates_emulator_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify provide_spanner_service enables emulator client guards around yield and restores on teardown."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.delenv("SPANNER_DISABLE_BUILTIN_METRICS", raising=False)
    monkeypatch.setattr("pytest_databases.docker.spanner.bootstrap_spanner_emulator", lambda *_a, **_kw: None)

    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=9010,
        container=MagicMock(),
    )
    mock_docker.run.return_value.__exit__.return_value = False
    mock_docker.resolve_port.return_value = 9020

    with provide_spanner_service(
        mock_docker,
        spanner_image="gcr.io/cloud-spanner-emulator/emulator:latest",
        spanner_project="p",
        spanner_instance_name="i",
        spanner_database_name="d",
        isolation_level="database",
    ) as service:
        assert service.emulator_host == "127.0.0.1:9010"
        assert os.environ.get("SPANNER_DISABLE_BUILTIN_METRICS") == "true"

    assert "SPANNER_DISABLE_BUILTIN_METRICS" not in os.environ


def test_spanner_all_fixtures_inprocess(pytester: pytest.Pytester) -> None:
    """Verify all Spanner fixtures execute in-process with mocked docker_service."""
    pytester.makepyfile("""
    from contextlib import ExitStack, contextmanager
    import sys
    from unittest.mock import MagicMock
    import pytest
    from pytest_databases._service import DockerService
    from pytest_databases.types import ServiceContainer

    pytest_plugins = ["pytest_databases.docker.spanner"]

    @pytest.fixture(autouse=True, scope="session")
    def mock_spanner():
        import pytest_databases.docker.spanner as sp_mod
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(sp_mod, "bootstrap_spanner_emulator", lambda *a, **kw: None)
            mp.setitem(sys.modules, "google", MagicMock())
            mp.setitem(sys.modules, "google.cloud", MagicMock())
            mp.setitem(sys.modules, "google.cloud.spanner", MagicMock())
            mp.setitem(sys.modules, "google.auth", MagicMock())
            mp.setitem(sys.modules, "google.auth.credentials", MagicMock())
            mp.setitem(sys.modules, "google.api_core", MagicMock())
            mp.setitem(sys.modules, "google.api_core.client_options", MagicMock())
            yield

    @pytest.fixture(scope="session")
    def docker_service():
        captured_kwargs = {}
        mock_ds = MagicMock(spec=DockerService)
        mock_ds.resolve_port.return_value = 9020
        @contextmanager
        def _run(image, **kwargs):
            captured_kwargs.update(kwargs)
            yield ServiceContainer(host="127.0.0.1", port=9010, container=MagicMock())
        mock_ds.run.side_effect = _run
        mock_ds.captured_kwargs = captured_kwargs
        return mock_ds

    def test_fixtures(request, docker_service):
        import pytest_databases.docker.spanner as sp_mod
        nullable_defaults = {
            "spanner_port",
            "spanner_tmpfs",
            "spanner_mem_limit",
            "spanner_env",
            "spanner_platform",
        }
        skip_exports = {
            "SpannerService",
            "bootstrap_spanner_emulator",
            "configure_spanner_emulator_client_guards",
            "provide_spanner_service",
            "pytest_configure",
            "pytest_unconfigure",
            "restore_spanner_closed_stream_guards",
        }
        for name in sp_mod.__all__:
            if name.isupper() or name in skip_exports:
                continue
            value = request.getfixturevalue(name)
            if name in nullable_defaults:
                assert value is None
            elif name == "spanner_startup_timeout":
                assert value == 60
            elif name == "xdist_spanner_isolation_level":
                assert value == "database"
            elif name == "spanner_project":
                assert value == "emulator-test-project"
            elif name == "spanner_instance_name":
                assert value == "emulator-test-instance"
            elif name == "spanner_database_name":
                assert value == "emulator-test-database"
            elif name == "spanner_image":
                assert "cloud-spanner-emulator" in value
            elif name == "spanner_service":
                assert value.port == 9010
                assert value.rest_port == 9020
                assert value.rest_endpoint == "127.0.0.1:9020"
            else:
                assert value is not None
        assert docker_service.captured_kwargs["host_port"] is None
        assert docker_service.captured_kwargs["timeout"] == 60
        assert docker_service.captured_kwargs["pause"] == pytest.approx(0.5)
        assert docker_service.captured_kwargs["tmpfs"] is None
        assert docker_service.captured_kwargs["mem_limit"] is None
        assert docker_service.captured_kwargs["env"] is None
        assert docker_service.captured_kwargs["platform"] is None
        assert docker_service.captured_kwargs["extra_ports"] == {9020: None}
        docker_service.resolve_port.assert_called_once_with(request.getfixturevalue("spanner_service").container, 9020)
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "-W", "ignore::DeprecationWarning")
    result.assert_outcomes(passed=1)


def test_spanner_multiplexed_session_log_filter_and_tcp_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify multiplexed-session log suppression, deduplication, and gRPC TCP port readiness check."""
    session_logger = logging.getLogger("google.cloud.spanner_v1.session")
    orig_filters = list(session_logger.filters)
    mux_record = logging.LogRecord(
        "google.cloud.spanner_v1.session",
        logging.WARNING,
        __file__,
        1,
        "Created multiplexed session.",
        (),
        None,
    )
    other_record = logging.LogRecord(
        "google.cloud.spanner_v1.session",
        logging.WARNING,
        __file__,
        1,
        "Other warning",
        (),
        None,
    )

    with configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=True):
        assert session_logger.filter(mux_record) is False
        assert bool(session_logger.filter(other_record)) is True
        filter_count = len(session_logger.filters)
        with configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=True):
            assert len(session_logger.filters) == filter_count
    assert list(session_logger.filters) == orig_filters

    with configure_spanner_emulator_client_guards(suppress_multiplexed_session_logs=False):
        assert bool(session_logger.filter(mux_record)) is True

    monkeypatch.setattr("pytest_databases.docker.spanner.bootstrap_spanner_emulator", lambda *_a, **_kw: None)
    mock_docker = MagicMock()
    svc_container = ServiceContainer(host="127.0.0.1", port=9010, container=MagicMock())
    mock_docker.run.return_value.__enter__.return_value = svc_container
    mock_docker.resolve_port.return_value = 9020
    with provide_spanner_service(mock_docker, "emulator:latest", "p", "i", "d"):
        pass
    assert mock_docker.run.call_args.kwargs["pause"] == pytest.approx(0.5)
    check = mock_docker.run.call_args.kwargs["check"]
    monkeypatch.setattr(
        "pytest_databases.docker.spanner.tcp_port_open", lambda host, port: (host, port) == ("127.0.0.1", 9010)
    )
    assert check(svc_container) is True
    assert check(ServiceContainer(host="127.0.0.1", port=9999, container=MagicMock())) is False


def test_spanner_connection_fixture_emits_single_deprecation_warning(pytester: pytest.Pytester) -> None:
    """Verify requesting ``spanner_connection`` records exactly one DeprecationWarning."""
    recorded = run_recording_deprecations(
        pytester,
        """
import sys
from unittest.mock import MagicMock

import pytest

from pytest_databases.docker.spanner import SpannerService

pytest_plugins = ["pytest_databases.docker.spanner"]

@pytest.fixture(scope="session")
def spanner_service():
    with pytest.MonkeyPatch.context() as mp:
        for name in ("google.cloud.spanner", "google.auth.credentials", "google.api_core.client_options"):
            mp.setitem(sys.modules, name, MagicMock())
        yield SpannerService(
            container=MagicMock(), host="127.0.0.1", port=9010, project="p", database_name="d", instance_name="i"
        )

def test_fixture(spanner_connection):
    assert spanner_connection is not None
""",
    )
    assert len(recorded) == 1, recorded
    assert "'spanner_connection'" in recorded[0]
    assert "v1.0.0" in recorded[0]


@pytest.mark.parametrize(
    ("initial", "expected"),
    [
        (None, "true"),
        ("false", "false"),
    ],
)
def test_pytest_configure_sets_metrics_env(
    monkeypatch: pytest.MonkeyPatch,
    initial: str | None,
    expected: str,
) -> None:
    """Verify ``pytest_configure`` sets ``SPANNER_DISABLE_BUILTIN_METRICS`` early when unset."""
    if initial is None:
        monkeypatch.delenv("SPANNER_DISABLE_BUILTIN_METRICS", raising=False)
    else:
        monkeypatch.setenv("SPANNER_DISABLE_BUILTIN_METRICS", initial)

    pytest_configure(MagicMock())

    assert os.environ.get("SPANNER_DISABLE_BUILTIN_METRICS") == expected
