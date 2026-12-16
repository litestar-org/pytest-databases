"""Tests for Azure Blob Storage (Azurite) container service fixtures."""

from __future__ import annotations

import asyncio
import http.server
import socket
import threading
from contextlib import contextmanager
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from pytest_databases.docker import azure_blob as azure_blob_mod
from pytest_databases.docker.azure_blob import (
    AZURE_API_VERSION,
    DEFAULT_ACCOUNT_KEY,
    DEFAULT_ACCOUNT_NAME,
    DEFAULT_AZURE_BLOB_IMAGE,
    DEFAULT_AZURE_BLOB_STARTUP_TIMEOUT,
    AzureBlobService,
    azure_blob_default_container_name,
    azure_blob_image,
    azure_blob_service,
    azure_blob_startup_timeout,
    azurite_container_exists,
    build_shared_key_authorization,
    ensure_azurite_container,
    provide_azure_blob_async_container_client,
    provide_azure_blob_container_client,
    provide_azure_blob_service,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel
from tests.conftest import assert_plugin_imports_without, run_recording_deprecations, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Mapping


def test_plugin_imports_without_azure_storage_blob(pytester: pytest.Pytester) -> None:
    """Verify ``pytest_databases.docker.azure_blob`` imports cleanly when ``azure.storage.blob`` is absent."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.azure_blob",
        ("azure.storage.blob",),
        expected_attrs=("AzureBlobService", "provide_azure_blob_service", "azure_blob_service"),
    )


def test_build_shared_key_authorization() -> None:
    """Verify deterministic SharedKey HMAC-SHA256 header generation for Azurite requests."""
    header = build_shared_key_authorization(
        method="PUT",
        account_name=DEFAULT_ACCOUNT_NAME,
        account_key=DEFAULT_ACCOUNT_KEY,
        container_name="pytest-databases",
        ms_date="Wed, 21 Oct 2026 12:00:00 GMT",
    )
    assert header.startswith(f"SharedKey {DEFAULT_ACCOUNT_NAME}:")
    signature = header.split(":", 1)[1]
    assert len(signature) > 20


def _start_azurite_loopback(
    responses: list[tuple[int, dict[str, str], bytes]],
) -> tuple[http.server.ThreadingHTTPServer, list[tuple[str, str, dict[str, str]]]]:
    recorded: list[tuple[str, str, dict[str, str]]] = []
    remaining = list(responses)

    class _Handler(http.server.BaseHTTPRequestHandler):
        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            recorded.append((self.command, self.path, dict(self.headers.items())))
            status, headers, body = remaining.pop(0) if remaining else (200, {}, b"")
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self) -> None:
            self._handle()

        def do_PUT(self) -> None:
            self._handle()

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, recorded


def test_ensure_and_exists_azurite_container_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``ensure_azurite_container`` and ``azurite_container_exists`` handle status codes and proxy bypass."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    server, recorded = _start_azurite_loopback([
        (201, {}, b""),
        (200, {}, b""),
        (404, {}, b""),
    ])
    account_url = f"http://127.0.0.1:{server.server_address[1]}/{DEFAULT_ACCOUNT_NAME}"
    try:
        assert ensure_azurite_container(
            account_url=account_url,
            account_name=DEFAULT_ACCOUNT_NAME,
            account_key=DEFAULT_ACCOUNT_KEY,
            container_name="pytest-databases",
        )
        assert azurite_container_exists(
            account_url=account_url,
            account_name=DEFAULT_ACCOUNT_NAME,
            account_key=DEFAULT_ACCOUNT_KEY,
            container_name="pytest-databases",
        )
        assert not azurite_container_exists(
            account_url=account_url,
            account_name=DEFAULT_ACCOUNT_NAME,
            account_key=DEFAULT_ACCOUNT_KEY,
            container_name="pytest-databases",
        )
    finally:
        server.shutdown()
        server.server_close()

    method, path, wire_headers = recorded[0]
    lower_headers = {k.lower(): v for k, v in wire_headers.items()}
    assert (method, path) == ("PUT", f"/{DEFAULT_ACCOUNT_NAME}/pytest-databases?restype=container")
    assert lower_headers.get("content-length") == "0"
    assert "content-type" not in lower_headers
    assert lower_headers.get("x-ms-version") == AZURE_API_VERSION
    assert str(lower_headers.get("authorization")).startswith(f"SharedKey {DEFAULT_ACCOUNT_NAME}:")


@pytest.mark.parametrize(
    ("resp_headers", "expected"),
    [
        ({"X-Ms-Error-Code": "ContainerAlreadyExists"}, True),
        ({"x-ms-error-code": "ContainerAlreadyExists"}, True),
        ({"x-ms-error-code": "ContainerBeingDeleted"}, False),
        ({}, False),
    ],
)
def test_ensure_azurite_container_409_error_code_matrix(
    monkeypatch: pytest.MonkeyPatch,
    resp_headers: dict[str, str],
    expected: bool,
) -> None:
    """Verify HTTP 409 succeeds only when case-insensitive x-ms-error-code is ContainerAlreadyExists."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    server, _recorded = _start_azurite_loopback([(409, resp_headers, b"<Error/>")])
    account_url = f"http://127.0.0.1:{server.server_address[1]}/{DEFAULT_ACCOUNT_NAME}"
    try:
        assert (
            ensure_azurite_container(
                account_url=account_url,
                account_name=DEFAULT_ACCOUNT_NAME,
                account_key=DEFAULT_ACCOUNT_KEY,
                container_name="c1",
            )
            is expected
        )
    finally:
        server.shutdown()
        server.server_close()


def test_ensure_azurite_container_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify unreachable loopback ports return ``False`` during readiness checks."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = int(sock.getsockname()[1])
    account_url = f"http://127.0.0.1:{closed_port}/{DEFAULT_ACCOUNT_NAME}"
    assert not ensure_azurite_container(
        account_url=account_url,
        account_name=DEFAULT_ACCOUNT_NAME,
        account_key=DEFAULT_ACCOUNT_KEY,
        container_name="pytest-databases",
        timeout=1.0,
    )
    assert not azurite_container_exists(
        account_url=account_url,
        account_name=DEFAULT_ACCOUNT_NAME,
        account_key=DEFAULT_ACCOUNT_KEY,
        container_name="pytest-databases",
        timeout=1.0,
    )


def test_deprecated_azure_blob_container_client_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_azure_blob_container_client`` emits ``DeprecationWarning`` and lazily imports."""
    fake_client = MagicMock()
    fake_ctx = MagicMock()
    fake_ctx.__enter__.return_value = fake_client
    fake_ctx.__exit__.return_value = False
    fake_cls = SimpleNamespace(from_connection_string=MagicMock(return_value=fake_ctx))
    fake_mod = SimpleNamespace(ContainerClient=fake_cls)

    monkeypatch.setattr(azure_blob_mod.importlib, "import_module", lambda _name: fake_mod)

    service = AzureBlobService(
        host="127.0.0.1",
        port=10000,
        container=MagicMock(),
        connection_string="DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;",
        account_url="http://127.0.0.1:10000/devstoreaccount1",
        account_key=DEFAULT_ACCOUNT_KEY,
        account_name=DEFAULT_ACCOUNT_NAME,
    )

    with (
        pytest.warns(DeprecationWarning, match=r"azure_blob_container_client.*v1\.0\.0") as record,
        provide_azure_blob_container_client(service, "pytest-databases") as client,
    ):
        assert client is fake_client

    assert len(record) == 1
    assert record[0].filename == __file__
    fake_cls.from_connection_string.assert_called_once_with(
        service.connection_string,
        container_name="pytest-databases",
    )


def test_deprecated_azure_blob_async_container_client_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_azure_blob_async_container_client`` warns once at the caller and lazily imports."""
    fake_client = MagicMock()
    fake_ctx = MagicMock()
    fake_ctx.__aenter__ = AsyncMock(return_value=fake_client)
    fake_ctx.__aexit__ = AsyncMock(return_value=False)
    fake_cls = SimpleNamespace(from_connection_string=MagicMock(return_value=fake_ctx))
    fake_mod = SimpleNamespace(ContainerClient=fake_cls)

    monkeypatch.setattr(azure_blob_mod.importlib, "import_module", lambda _name: fake_mod)

    service = AzureBlobService(
        host="127.0.0.1",
        port=10000,
        container=MagicMock(),
        connection_string="DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;",
        account_url="http://127.0.0.1:10000/devstoreaccount1",
        account_key=DEFAULT_ACCOUNT_KEY,
        account_name=DEFAULT_ACCOUNT_NAME,
    )

    async def open_client() -> object:
        async with provide_azure_blob_async_container_client(service, "pytest-databases") as client:
            return client

    with pytest.warns(DeprecationWarning, match=r"azure_blob_async_container_client.*v1\.0\.0") as record:
        assert asyncio.run(open_client()) is fake_client

    assert len(record) == 1
    assert record[0].filename == __file__


def test_default_no_xdist(pytester: pytest.Pytester) -> None:
    """Verify default Azurite container initialization without sidecar containers."""
    pytester.makepyfile("""
from pytest_databases.docker.azure_blob import AzureBlobService, azurite_container_exists

pytest_plugins = [
    "pytest_databases.docker.azure_blob",
]


def test_one(
    azure_blob_service: AzureBlobService,
    azure_blob_default_container_name: str,
) -> None:
    assert azurite_container_exists(
        account_url=azure_blob_service.account_url,
        account_name=azure_blob_service.account_name,
        account_key=azure_blob_service.account_key,
        container_name=azure_blob_default_container_name,
    )


def test_two(
    azure_blob_service: AzureBlobService,
    azure_blob_default_container_name: str,
) -> None:
    assert azurite_container_exists(
        account_url=azure_blob_service.account_url,
        account_name=azure_blob_service.account_name,
        account_key=azure_blob_service.account_key,
        container_name=azure_blob_default_container_name,
    )
""")
    result = pytester.runpytest_subprocess("-p", "pytest_databases")
    result.assert_outcomes(passed=2)


def test_xdist_isolate_server(pytester: pytest.Pytester) -> None:
    """Verify ``server`` isolation starts separate Azurite containers per worker."""
    pytester.makepyfile("""
import pytest
from pytest_databases.docker.azure_blob import AzureBlobService, azurite_container_exists

pytest_plugins = [
    "pytest_databases.docker.azure_blob",
]


@pytest.fixture(scope="session")
def azure_blob_xdist_isolation_level():
    return "server"


def test_one(
    azure_blob_service: AzureBlobService,
    azure_blob_default_container_name: str,
) -> None:
    assert azurite_container_exists(
        account_url=azure_blob_service.account_url,
        account_name=azure_blob_service.account_name,
        account_key=azure_blob_service.account_key,
        container_name=azure_blob_default_container_name,
    )


def test_two(
    azure_blob_service: AzureBlobService,
    azure_blob_default_container_name: str,
) -> None:
    assert azurite_container_exists(
        account_url=azure_blob_service.account_url,
        account_name=azure_blob_service.account_name,
        account_key=azure_blob_service.account_key,
        container_name=azure_blob_default_container_name,
    )
""")
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)


def test_xdist_isolate_database(pytester: pytest.Pytester) -> None:
    """Verify ``database`` isolation creates per-worker Azurite accounts and default containers."""
    pytester.makepyfile("""
from pytest_databases.docker.azure_blob import AzureBlobService, azurite_container_exists
from pytest_databases.helpers import get_xdist_worker_num

pytest_plugins = [
    "pytest_databases.docker.azure_blob",
]


def test_one(
    azure_blob_service: AzureBlobService,
    azure_blob_default_container_name: str,
) -> None:
    assert azurite_container_exists(
        account_url=azure_blob_service.account_url,
        account_name=azure_blob_service.account_name,
        account_key=azure_blob_service.account_key,
        container_name=azure_blob_default_container_name,
    )
    assert azure_blob_service.account_name == f"test_account_{get_xdist_worker_num()}"
    assert azure_blob_default_container_name == f"pytest-databases-{get_xdist_worker_num()}"


def test_two(
    azure_blob_service: AzureBlobService,
    azure_blob_default_container_name: str,
) -> None:
    assert azurite_container_exists(
        account_url=azure_blob_service.account_url,
        account_name=azure_blob_service.account_name,
        account_key=azure_blob_service.account_key,
        container_name=azure_blob_default_container_name,
    )
    assert azure_blob_service.account_name == f"test_account_{get_xdist_worker_num()}"
    assert azure_blob_default_container_name == f"pytest-databases-{get_xdist_worker_num()}"
""")
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)


@pytest.mark.parametrize(
    ("env_val", "worker", "isolation_level", "expected"),
    [
        (None, None, "database", "pytest-databases"),
        ("", None, "database", "pytest-databases"),
        ("my-blobs", None, "database", "my-blobs"),
        (None, "gw2", "database", "pytest-databases-2"),
        ("my-blobs", "gw2", "database", "my-blobs-2"),
        (None, "gw2", "server", "pytest-databases"),
        ("my-blobs", "gw2", "server", "my-blobs"),
    ],
)
def test_azure_blob_default_container_name_isolation(
    monkeypatch: pytest.MonkeyPatch,
    env_val: str | None,
    worker: str | None,
    isolation_level: XdistIsolationLevel,
    expected: str,
) -> None:
    """Verify ``azure_blob_default_container_name`` isolates per worker under ``database`` mode."""
    if env_val is None:
        monkeypatch.delenv("AZURE_BLOB_DEFAULT_CONTAINER_NAME", raising=False)
    else:
        monkeypatch.setenv("AZURE_BLOB_DEFAULT_CONTAINER_NAME", env_val)
    if worker is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    assert unwrap_fixture(azure_blob_default_container_name)(isolation_level) == expected


@pytest.mark.parametrize("mode", ["default", "override", "legacy_override", "legacy"])
def test_xdist_azure_blob_isolation_level_and_legacy_alias(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Verify standard ``xdist_azure_blob_isolation_level`` and deprecated ``azure_blob_xdist_isolation_level``."""
    monkeypatch.delenv("AZURE_BLOB_DEFAULT_CONTAINER_NAME", raising=False)
    if mode == "override":
        monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
        source = """
        import pytest

        pytest_plugins = ["pytest_databases.docker.azure_blob"]

        @pytest.fixture(scope="session")
        def xdist_azure_blob_isolation_level():
            return "server"

        def test_isolation(
            xdist_azure_blob_isolation_level,
            azure_blob_default_container_name,
            azure_blob_xdist_isolation_level,
        ):
            assert xdist_azure_blob_isolation_level == "server"
            assert azure_blob_default_container_name == "pytest-databases"
            assert azure_blob_xdist_isolation_level == "server"
        """
    elif mode == "legacy_override":
        source = """
        import pytest

        pytest_plugins = ["pytest_databases.docker.azure_blob"]

        @pytest.fixture(scope="session")
        def azure_blob_xdist_isolation_level():
            return "server"

        def test_isolation(xdist_azure_blob_isolation_level):
            assert xdist_azure_blob_isolation_level == "server"
        """
    elif mode == "legacy":
        source = """
        pytest_plugins = ["pytest_databases.docker.azure_blob"]

        def test_isolation(azure_blob_xdist_isolation_level):
            assert azure_blob_xdist_isolation_level == "database"
        """
    else:
        source = """
        pytest_plugins = ["pytest_databases.docker.azure_blob"]

        def test_isolation(xdist_azure_blob_isolation_level):
            assert xdist_azure_blob_isolation_level == "database"
        """

    recorded = run_recording_deprecations(pytester, source)
    if mode == "default":
        assert recorded == []
        return
    assert len(recorded) == 1, recorded
    assert "xdist_azure_blob_isolation_level" in recorded[0]
    assert "v1.0.0" in recorded[0]


@pytest.mark.parametrize(
    ("image_env", "timeout_env", "expected_image", "expected_timeout"),
    [
        (None, None, DEFAULT_AZURE_BLOB_IMAGE, DEFAULT_AZURE_BLOB_STARTUP_TIMEOUT),
        ("", "", DEFAULT_AZURE_BLOB_IMAGE, DEFAULT_AZURE_BLOB_STARTUP_TIMEOUT),
        ("   ", "   ", DEFAULT_AZURE_BLOB_IMAGE, DEFAULT_AZURE_BLOB_STARTUP_TIMEOUT),
        (
            "mcr.microsoft.com/azure-storage/azurite:3.30.0",
            "120",
            "mcr.microsoft.com/azure-storage/azurite:3.30.0",
            120,
        ),
        ("ghcr.io/example/azurite:latest", " 45 ", "ghcr.io/example/azurite:latest", 45),
    ],
)
def test_azure_blob_image_and_startup_timeout_fixtures(
    monkeypatch: pytest.MonkeyPatch,
    image_env: str | None,
    timeout_env: str | None,
    expected_image: str,
    expected_timeout: int,
) -> None:
    """Verify ``azure_blob_image`` and ``azure_blob_startup_timeout`` env handling and provider forwarding."""
    if image_env is None:
        monkeypatch.delenv("AZURE_BLOB_IMAGE", raising=False)
    else:
        monkeypatch.setenv("AZURE_BLOB_IMAGE", image_env)
    if timeout_env is None:
        monkeypatch.delenv("AZURE_BLOB_STARTUP_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("AZURE_BLOB_STARTUP_TIMEOUT", timeout_env)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setattr("pytest_databases.docker.azure_blob.ensure_azurite_container", lambda **_kw: True)

    resolved_image = unwrap_fixture(azure_blob_image)()
    resolved_timeout = unwrap_fixture(azure_blob_startup_timeout)()
    assert resolved_image == expected_image
    assert resolved_timeout == expected_timeout

    docker_service = MagicMock()
    captured: list[tuple[str, int]] = []

    def fake_run(image: str, **kwargs: Any) -> Any:
        @contextmanager
        def _ctx() -> Any:
            captured.append((image, kwargs["timeout"]))
            yield ServiceContainer(host="127.0.0.1", port=10000, container=MagicMock())

        return _ctx()

    docker_service.run.side_effect = fake_run

    with provide_azure_blob_service(
        docker_service,
        azurite_in_memory=True,
        azure_blob_xdist_isolation_level="database",
        azure_blob_default_container_name="pytest-databases",
        image=resolved_image,
        timeout=resolved_timeout,
    ):
        pass

    assert captured == [(expected_image, expected_timeout)]


@pytest.mark.parametrize("bad_timeout", ["0", "-10", "abc"])
def test_azure_blob_startup_timeout_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch,
    bad_timeout: str,
) -> None:
    """Verify ``azure_blob_startup_timeout`` raises ``ValueError`` for non-positive or non-integer values."""
    monkeypatch.setenv("AZURE_BLOB_STARTUP_TIMEOUT", bad_timeout)
    with pytest.raises(ValueError):
        unwrap_fixture(azure_blob_startup_timeout)()


@pytest.mark.parametrize(
    ("isolation_level", "worker_num", "worker_count", "expected_account", "expected_name", "expected_transient"),
    [
        ("database", None, 0, DEFAULT_ACCOUNT_NAME, "azurite-blob", False),
        ("database", 1, 2, "test_account_1", "azurite-blob", False),
        ("database", 2, 0, "test_account_2", "azurite-blob", False),
        ("server", None, 0, DEFAULT_ACCOUNT_NAME, "azurite-blob", False),
        ("server", 1, 2, DEFAULT_ACCOUNT_NAME, "azurite-blob_1", True),
    ],
)
def test_provide_azure_blob_service_xdist_and_readiness(
    monkeypatch: pytest.MonkeyPatch,
    isolation_level: str,
    worker_num: int | None,
    worker_count: int,
    expected_account: str,
    expected_name: str,
    expected_transient: bool,
) -> None:
    """Verify provide_azure_blob_service readiness checks, worker-count fallback, and xdist container naming."""
    monkeypatch.setattr("pytest_databases.docker.azure_blob.get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr("pytest_databases.docker.azure_blob.get_xdist_worker_count", lambda: worker_count)
    ensured_containers: list[str] = []

    def fake_ensure_container(**kwargs: Any) -> bool:
        ensured_containers.append(kwargs["container_name"])
        return True

    monkeypatch.setattr("pytest_databases.docker.azure_blob.ensure_azurite_container", fake_ensure_container)
    docker_service = MagicMock()
    captured_runs: list[tuple[str, bool]] = []

    def fake_run(image: str, **kwargs: Any) -> Any:
        @contextmanager
        def _ctx() -> Any:
            captured_runs.append((kwargs["name"], kwargs["transient"]))
            svc = ServiceContainer(host="127.0.0.1", port=10000, container=MagicMock())
            assert kwargs["check"](svc) is True
            yield svc

        return _ctx()

    docker_service.run.side_effect = fake_run

    with provide_azure_blob_service(
        docker_service,
        azurite_in_memory=True,
        azure_blob_xdist_isolation_level=isolation_level,  # type: ignore[arg-type]
        azure_blob_default_container_name="pytest-databases",
    ) as service:
        assert service.account_name == expected_account
        assert captured_runs == [(expected_name, expected_transient)]
        assert "pytest-databases" in ensured_containers


def test_azure_blob_all_fixtures_inprocess(pytester: pytest.Pytester) -> None:
    """Verify Azure Blob fixtures execute in-process with mocked docker_service and SDK."""
    pytester.makepyfile("""
    import asyncio
    from contextlib import contextmanager
    import sys
    from unittest.mock import AsyncMock, MagicMock
    import pytest
    import pytest_databases.docker.azure_blob as ab_mod
    from pytest_databases.types import ServiceContainer

    pytest_plugins = ["pytest_databases.docker.azure_blob"]

    @pytest.fixture(autouse=True, scope="session")
    def mock_ensure():
        fake_sync = MagicMock()
        fake_async = MagicMock()
        fake_client = AsyncMock()
        fake_async.ContainerClient.from_connection_string.return_value = fake_client
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(ab_mod, "ensure_azurite_container", lambda **kw: True)
            mp.setitem(sys.modules, "azure", MagicMock())
            mp.setitem(sys.modules, "azure.storage", MagicMock())
            mp.setitem(sys.modules, "azure.storage.blob", fake_sync)
            mp.setitem(sys.modules, "azure.storage.blob.aio", fake_async)
            yield

    @pytest.fixture(scope="session")
    def docker_service():
        captured_kwargs = {}
        mock_ds = MagicMock()
        @contextmanager
        def _run(image, **kwargs):
            captured_kwargs.update(kwargs)
            yield ServiceContainer(host="127.0.0.1", port=10000, container=MagicMock())
        mock_ds.run.side_effect = _run
        mock_ds.captured_kwargs = captured_kwargs
        return mock_ds

    def test_fixtures(request, docker_service):
        nullable_defaults = {
            "azure_blob_port",
            "azure_blob_tmpfs",
            "azure_blob_mem_limit",
            "azure_blob_env",
            "azure_blob_platform",
        }
        skip_exports = {
            "AzureBlobService",
            "azure_blob_async_container_client",
            "azurite_container_exists",
            "build_shared_key_authorization",
            "ensure_azurite_container",
            "provide_azure_blob_async_container_client",
            "provide_azure_blob_container_client",
            "provide_azure_blob_service",
        }
        for name in ab_mod.__all__:
            if name.isupper() or name in skip_exports:
                continue
            value = request.getfixturevalue(name)
            if name in nullable_defaults:
                assert value is None
            elif name == "azurite_in_memory":
                assert value is True
            elif name in {"xdist_azure_blob_isolation_level", "azure_blob_xdist_isolation_level"}:
                assert value == "database"
            elif name == "azure_blob_image":
                assert value == ab_mod.DEFAULT_AZURE_BLOB_IMAGE
            elif name == "azure_blob_startup_timeout":
                assert value == ab_mod.DEFAULT_AZURE_BLOB_STARTUP_TIMEOUT
            elif name == "azure_blob_default_container_name":
                assert value == "pytest-databases"
            elif name == "azure_blob_service":
                assert value.port == 10000
            else:
                assert value is not None

        assert docker_service.captured_kwargs["host_port"] is None
        assert docker_service.captured_kwargs["timeout"] == ab_mod.DEFAULT_AZURE_BLOB_STARTUP_TIMEOUT
        assert docker_service.captured_kwargs["pause"] == pytest.approx(0.5)
        assert docker_service.captured_kwargs["tmpfs"] is None
        assert docker_service.captured_kwargs["mem_limit"] is None
        assert docker_service.captured_kwargs["env"] == {}
        assert docker_service.captured_kwargs["platform"] is None

        azure_blob_service = request.getfixturevalue("azure_blob_service")
        azure_blob_default_container_name = request.getfixturevalue("azure_blob_default_container_name")

        async def _run_async_fixture() -> None:
            agen = ab_mod.azure_blob_async_container_client.__wrapped__(
                azure_blob_service,
                azure_blob_default_container_name,
            )
            client = await agen.__anext__()
            assert client is not None
            try:
                await agen.__anext__()
            except StopAsyncIteration:
                pass

        asyncio.run(_run_async_fixture())
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "-W", "ignore::DeprecationWarning")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_name", "expected"),
    [
        pytest.param("AZURE_BLOB_PORT", None, "azure_blob_port", None, id="port-unset"),
        pytest.param("AZURE_BLOB_PORT", "   ", "azure_blob_port", None, id="port-blank"),
        pytest.param("AZURE_BLOB_PORT", " 10001 ", "azure_blob_port", 10001, id="port-set"),
        pytest.param("AZURE_BLOB_PORT", "0", "azure_blob_port", ValueError, id="port-zero"),
        pytest.param("AZURE_BLOB_PORT", "70000", "azure_blob_port", ValueError, id="port-high"),
        pytest.param("AZURE_BLOB_PORT", "bad", "azure_blob_port", ValueError, id="port-non-int"),
        pytest.param("AZURE_BLOB_MEM_LIMIT", None, "azure_blob_mem_limit", None, id="mem-unset"),
        pytest.param("AZURE_BLOB_MEM_LIMIT", "   ", "azure_blob_mem_limit", None, id="mem-blank"),
        pytest.param("AZURE_BLOB_MEM_LIMIT", " 512m ", "azure_blob_mem_limit", "512m", id="mem-set"),
        pytest.param("AZURE_BLOB_PLATFORM", None, "azure_blob_platform", None, id="platform-unset"),
        pytest.param("AZURE_BLOB_PLATFORM", "   ", "azure_blob_platform", None, id="platform-blank"),
        pytest.param("AZURE_BLOB_PLATFORM", " linux/amd64 ", "azure_blob_platform", "linux/amd64", id="platform-set"),
    ],
)
def test_azure_blob_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_name: str,
    expected: object,
) -> None:
    """Verify Azure Blob tuning fixtures parse env overrides, merge AZURITE_ACCOUNTS, and forward to run."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)

    fixture_fn = unwrap_fixture(getattr(azure_blob_mod, fixture_name))
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            fixture_fn()
        return

    assert fixture_fn() == expected
    assert unwrap_fixture(azure_blob_mod.azure_blob_tmpfs)() is None
    assert unwrap_fixture(azure_blob_mod.azure_blob_env)() is None

    monkeypatch.setattr(azure_blob_mod, "ensure_azurite_container", lambda **_kw: True)
    monkeypatch.setattr(azure_blob_mod, "get_xdist_worker_num", lambda: None)
    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=10001,
        container=MagicMock(),
    )
    mock_docker.run.return_value.__exit__.return_value = False

    env_override: Mapping[str, str] = MappingProxyType({"AZURITE_CUSTOM": "enabled"})
    gen = unwrap_fixture(azure_blob_service)(
        mock_docker,
        True,
        "database",
        "pytest-databases",
        DEFAULT_AZURE_BLOB_IMAGE,
        90,
        10001,
        {"/var/lib/azurite": "size=64m"},
        "512m",
        env_override,
        "linux/amd64",
    )
    svc = next(gen)
    assert svc.port == 10001
    with pytest.raises(StopIteration):
        next(gen)

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["host_port"] == 10001
    assert run_kwargs["timeout"] == 90
    assert run_kwargs["pause"] == pytest.approx(0.5)
    assert run_kwargs["tmpfs"] == {"/var/lib/azurite": "size=64m"}
    assert run_kwargs["mem_limit"] == "512m"
    assert run_kwargs["platform"] == "linux/amd64"
    assert type(run_kwargs["env"]) is dict
    assert run_kwargs["env"] == {"AZURITE_CUSTOM": "enabled"}

    mock_docker.reset_mock()
    monkeypatch.setattr(azure_blob_mod, "get_xdist_worker_num", lambda: 1)
    monkeypatch.setattr(azure_blob_mod, "get_xdist_worker_count", lambda: 2)
    with provide_azure_blob_service(
        mock_docker,
        azurite_in_memory=True,
        azure_blob_xdist_isolation_level="database",
        azure_blob_default_container_name="pytest-databases-1",
        env=env_override,
    ):
        pass
    worker_kwargs = mock_docker.run.call_args.kwargs
    assert type(worker_kwargs["env"]) is dict
    assert "AZURITE_ACCOUNTS" in worker_kwargs["env"]
    assert worker_kwargs["env"]["AZURITE_CUSTOM"] == "enabled"

    mock_docker.reset_mock()
    monkeypatch.setattr(azure_blob_mod, "get_xdist_worker_num", lambda: None)
    with provide_azure_blob_service(
        mock_docker,
        azurite_in_memory=True,
        azure_blob_xdist_isolation_level="database",
        azure_blob_default_container_name="pytest-databases",
    ):
        pass
    default_kwargs = mock_docker.run.call_args.kwargs
    assert default_kwargs["host_port"] is None
    assert default_kwargs["timeout"] == DEFAULT_AZURE_BLOB_STARTUP_TIMEOUT
    assert default_kwargs["pause"] == pytest.approx(0.5)
    assert default_kwargs["tmpfs"] is None
    assert default_kwargs["mem_limit"] is None
    assert default_kwargs["env"] == {}
    assert default_kwargs["platform"] is None


def test_azure_blob_service_storage_kwargs() -> None:
    """Verify AzureBlobService exposes clientless fsspec_kwargs and obstore_kwargs."""
    service = AzureBlobService(
        host="127.0.0.1",
        port=10000,
        container=MagicMock(),
        connection_string="DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;",
        account_url="http://127.0.0.1:10000/devstoreaccount1",
        account_key=DEFAULT_ACCOUNT_KEY,
        account_name=DEFAULT_ACCOUNT_NAME,
    )
    assert service.fsspec_kwargs == {
        "account_name": DEFAULT_ACCOUNT_NAME,
        "account_key": DEFAULT_ACCOUNT_KEY,
        "connection_string": service.connection_string,
    }
    assert service.obstore_kwargs == {
        "account_name": DEFAULT_ACCOUNT_NAME,
        "account_key": DEFAULT_ACCOUNT_KEY,
        "endpoint": "http://127.0.0.1:10000/devstoreaccount1",
        "client_options": {"allow_http": True},
    }
