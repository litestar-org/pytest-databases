"""Tests for Google Cloud Pub/Sub emulator fixtures and clientless readiness probes."""

from __future__ import annotations

import contextlib
import json
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from pytest_databases.docker import pubsub
from pytest_databases.docker.pubsub import DEFAULT_PUBSUB_STARTUP_TIMEOUT, PubSubService, provide_pubsub_service
from pytest_databases.types import ServiceContainer, XdistIsolationLevel
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

PUBSUB_IMAGE = "gcr.io/google.com/cloudsdktool/google-cloud-cli:596.0.0-emulators"


def test_pubsub_service_metadata() -> None:
    """Verify PubSubService attributes and endpoint property."""
    service = PubSubService(
        container=MagicMock(),
        host="127.0.0.1",
        port=8085,
        project="pytest-databases",
        emulator_host="127.0.0.1:8085",
    )

    assert isinstance(service, ServiceContainer)
    assert service.project == "pytest-databases"
    assert service.emulator_host == f"{service.host}:{service.port}"
    assert service.endpoint == "http://127.0.0.1:8085"


def test_pubsub_contract_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify default values of pubsub_image, pubsub_project, and xdist_pubsub_isolation_level."""
    monkeypatch.delenv("PUBSUB_IMAGE", raising=False)
    assert unwrap_fixture(pubsub.pubsub_image)() == PUBSUB_IMAGE
    assert unwrap_fixture(pubsub.pubsub_project)() == "pytest-databases"
    assert unwrap_fixture(pubsub.xdist_pubsub_isolation_level)() == "database"


def test_pubsub_project_is_worker_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify pubsub_project appends the pytest-xdist worker number when active."""
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw2")
    assert unwrap_fixture(pubsub.pubsub_project)() == "pytest-databases-2"


def test_pubsub_start_command() -> None:
    """Verify _pubsub_start_command builds the expected gcloud emulator command."""
    assert pubsub._pubsub_start_command("pytest-databases-gw2") == [
        "gcloud",
        "beta",
        "emulators",
        "pubsub",
        "start",
        "--host-port=0.0.0.0:8085",
        "--project=pytest-databases-gw2",
    ]


def test_pubsub_readiness_requires_http(mocker: Any) -> None:
    """Verify _is_pubsub_responsive probes the mapped REST /v1/projects/{project}/topics endpoint."""
    service = ServiceContainer(container=MagicMock(), host="127.0.0.1", port=8085)
    http_get_ok = mocker.patch.object(pubsub, "http_get_ok", return_value=True)

    assert pubsub._is_pubsub_responsive(service, project="pytest-databases-2") is True
    http_get_ok.assert_called_once_with("http://127.0.0.1:8085/v1/projects/pytest-databases-2/topics", timeout=2.0)

    http_get_ok.return_value = False
    assert pubsub._is_pubsub_responsive(service, project="pytest-databases-2") is False


@pytest.mark.parametrize(
    ("worker", "isolation_level", "expected_name", "expected_transient"),
    [
        (None, "server", "pubsub", False),
        (None, "database", "pubsub", False),
        ("gw1", "database", "pubsub", False),
        ("gw1", "server", "pubsub_1", True),
    ],
)
def test_pubsub_container_naming_and_transient_rule(
    monkeypatch: pytest.MonkeyPatch,
    worker: str | None,
    isolation_level: XdistIsolationLevel,
    expected_name: str,
    expected_transient: bool,
) -> None:
    """Verify only xdist workers in server isolation get a transient per-worker container."""
    if worker is not None:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    captured: dict[str, Any] = {}

    @contextlib.contextmanager
    def fake_run(**kwargs: Any) -> Generator[ServiceContainer, None, None]:
        captured.update(kwargs)
        yield ServiceContainer(container=MagicMock(), host="127.0.0.1", port=18085)

    container_service = MagicMock()
    container_service.run.side_effect = fake_run
    with pubsub.provide_pubsub_service(container_service, PUBSUB_IMAGE, "pytest-databases", isolation_level) as service:
        assert service.emulator_host == "127.0.0.1:18085"
    assert captured["name"] == expected_name
    assert captured["transient"] is expected_transient


def test_pubsub_image_environment_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``PUBSUB_IMAGE`` overrides the default emulator image."""
    monkeypatch.delenv("PUBSUB_IMAGE", raising=False)
    assert unwrap_fixture(pubsub.pubsub_image)() == PUBSUB_IMAGE
    monkeypatch.setenv("PUBSUB_IMAGE", "example.test/cloud-cli:emulators")
    assert unwrap_fixture(pubsub.pubsub_image)() == "example.test/cloud-cli:emulators"


def test_plugin_imports_without_google_cloud_pubsub(pytester: pytest.Pytester) -> None:
    """Ensure the Pub/Sub module imports cleanly when google-cloud-pubsub is absent."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.pubsub",
        ("google.cloud.pubsub", "google.cloud.pubsub_v1"),
        expected_attrs=("PubSubService", "provide_pubsub_service", "pubsub_service"),
    )


def test_pubsub_service_fixture(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify pubsub_service starts and yields a running PubSubService."""
    _clear_google_environment(monkeypatch)
    pytester.makepyfile("""
    pytest_plugins = ["pytest_databases.docker.pubsub"]

    def test_service(pubsub_service) -> None:
        assert pubsub_service.project == "pytest-databases"
        assert pubsub_service.emulator_host == f"{pubsub_service.host}:{pubsub_service.port}"
        assert pubsub_service.container.status == "running"
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("isolation_level", "expect_shared_container"),
    [("database", True), ("server", False)],
)
@pytest.mark.xdist_group(name="pubsub_nested_xdist")
def test_pubsub_xdist_isolation(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    isolation_level: str,
    expect_shared_container: bool,
) -> None:
    """Verify database and server xdist isolation modes for pubsub_service."""
    _clear_google_environment(monkeypatch)
    monkeypatch.setenv("PUBSUB_RECORD_DIR", str(pytester.path))
    pytester.makepyfile(f"""
    import json
    import os
    from pathlib import Path

    import pytest

    pytest_plugins = ["pytest_databases.docker.pubsub"]

    @pytest.fixture(scope="session")
    def xdist_pubsub_isolation_level():
        return {isolation_level!r}

    @pytest.mark.parametrize("case", [0, 1])
    def test_isolation(pubsub_service, case) -> None:
        worker_id = os.environ["PYTEST_XDIST_WORKER"]
        worker_num = int(worker_id.removeprefix("gw"))
        assert pubsub_service.project == f"pytest-databases-{{worker_num}}"
        expected_name = "pubsub" if {isolation_level!r} == "database" else f"pubsub_{{worker_num}}"
        assert pubsub_service.container.labels["pytest_databases.service"] == expected_name
        record = {{
            "container_id": pubsub_service.container.id,
            "project": pubsub_service.project,
        }}
        path = Path(os.environ["PUBSUB_RECORD_DIR"]) / f"pubsub-{{worker_id}}.json"
        path.write_text(json.dumps(record), encoding="utf-8")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "--dist=load", "-vv")
    result.assert_outcomes(passed=2)
    records = [json.loads(path.read_text(encoding="utf-8")) for path in pytester.path.glob("pubsub-gw*.json")]
    assert len(records) == 2
    assert len({record["project"] for record in records}) == 2
    container_count = len({record["container_id"] for record in records})
    assert container_count == (1 if expect_shared_container else 2)


def _clear_google_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove Google Cloud environment variables from the test environment."""
    for variable in (
        "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "PUBSUB_EMULATOR_HOST",
    ):
        monkeypatch.delenv(variable, raising=False)


def test_pubsub_all_fixtures_inprocess(pytester: pytest.Pytester) -> None:
    """Verify Pub/Sub fixtures execute in-process with and without xdist."""
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock
    import pytest
    from pytest_databases.types import ServiceContainer

    pytest_plugins = ["pytest_databases.docker.pubsub"]

    @pytest.fixture(scope="session")
    def container_service():
        captured_kwargs = {}
        mock_cs = MagicMock()
        @contextmanager
        def _run(image, **kwargs):
            captured_kwargs.update(kwargs)
            yield ServiceContainer(host="127.0.0.1", port=8085, container=MagicMock())
        mock_cs.run.side_effect = _run
        mock_cs.captured_kwargs = captured_kwargs
        return mock_cs

    def test_fixtures(request, container_service):
        import pytest_databases.docker.pubsub as ps_mod
        nullable_defaults = {
            "pubsub_port",
            "pubsub_tmpfs",
            "pubsub_mem_limit",
            "pubsub_env",
            "pubsub_platform",
        }
        skip_exports = {"PubSubService", "provide_pubsub_service"}
        for name in ps_mod.__all__:
            if name.isupper() or name in skip_exports:
                continue
            value = request.getfixturevalue(name)
            if name in nullable_defaults:
                assert value is None
            elif name == "pubsub_startup_timeout":
                assert value == 60
            elif name == "pubsub_image":
                assert "google-cloud-cli" in value
            elif name == "pubsub_project":
                assert value == "pytest-databases"
            elif name == "xdist_pubsub_isolation_level":
                assert value == "database"
            elif name == "pubsub_service":
                assert value.port == 8085
            else:
                assert value is not None
        assert container_service.captured_kwargs["host_port"] is None
        assert container_service.captured_kwargs["timeout"] == 60
        assert container_service.captured_kwargs["tmpfs"] is None
        assert container_service.captured_kwargs["mem_limit"] is None
        assert container_service.captured_kwargs["env"] is None
        assert container_service.captured_kwargs["platform"] is None
        assert container_service.captured_kwargs["command"] == (
            "gcloud beta emulators pubsub start --host-port=0.0.0.0:8085 --project=pytest-databases"
        )
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_pubsub_project_fixture_with_xdist_worker_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify pubsub_project appends xdist worker number when present."""
    monkeypatch.setattr("pytest_databases.docker.pubsub.get_xdist_worker_num", lambda: 3)
    fn = unwrap_fixture(pubsub.pubsub_project)
    assert fn() == "pytest-databases-3"


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_name", "expected"),
    [
        pytest.param("PUBSUB_PORT", None, "pubsub_port", None, id="port-unset"),
        pytest.param("PUBSUB_PORT", "   ", "pubsub_port", None, id="port-blank"),
        pytest.param("PUBSUB_PORT", " 18085 ", "pubsub_port", 18085, id="port-set"),
        pytest.param("PUBSUB_PORT", "0", "pubsub_port", ValueError, id="port-zero"),
        pytest.param("PUBSUB_PORT", "70000", "pubsub_port", ValueError, id="port-high"),
        pytest.param("PUBSUB_PORT", "bad", "pubsub_port", ValueError, id="port-non-int"),
        pytest.param("PUBSUB_STARTUP_TIMEOUT", None, "pubsub_startup_timeout", 60, id="timeout-unset"),
        pytest.param("PUBSUB_STARTUP_TIMEOUT", "   ", "pubsub_startup_timeout", 60, id="timeout-blank"),
        pytest.param("PUBSUB_STARTUP_TIMEOUT", " 120 ", "pubsub_startup_timeout", 120, id="timeout-valid"),
        pytest.param("PUBSUB_STARTUP_TIMEOUT", "0", "pubsub_startup_timeout", ValueError, id="timeout-zero"),
        pytest.param("PUBSUB_STARTUP_TIMEOUT", "-5", "pubsub_startup_timeout", ValueError, id="timeout-negative"),
        pytest.param("PUBSUB_STARTUP_TIMEOUT", "abc", "pubsub_startup_timeout", ValueError, id="timeout-non-int"),
        pytest.param("PUBSUB_MEM_LIMIT", None, "pubsub_mem_limit", None, id="mem-unset"),
        pytest.param("PUBSUB_MEM_LIMIT", "   ", "pubsub_mem_limit", None, id="mem-blank"),
        pytest.param("PUBSUB_MEM_LIMIT", " 1g ", "pubsub_mem_limit", "1g", id="mem-set"),
        pytest.param("PUBSUB_PLATFORM", None, "pubsub_platform", None, id="platform-unset"),
        pytest.param("PUBSUB_PLATFORM", "   ", "pubsub_platform", None, id="platform-blank"),
        pytest.param("PUBSUB_PLATFORM", " linux/amd64 ", "pubsub_platform", "linux/amd64", id="platform-set"),
    ],
)
def test_pubsub_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_name: str,
    expected: object,
) -> None:
    """Verify Pub/Sub tuning fixtures parse env overrides and forward options to ContainerService.run."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)

    fixture_fn = unwrap_fixture(getattr(pubsub, fixture_name))
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            fixture_fn()
        return

    assert fixture_fn() == expected
    assert unwrap_fixture(pubsub.pubsub_tmpfs)() is None
    assert unwrap_fixture(pubsub.pubsub_env)() is None

    monkeypatch.setattr(pubsub, "get_xdist_worker_num", lambda: None)
    mock_cs = MagicMock()
    mock_cs.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=18085,
        container=MagicMock(),
    )
    mock_cs.run.return_value.__exit__.return_value = False

    env_override: Mapping[str, str] = MappingProxyType({"CLOUDSDK_CORE_DISABLE_PROMPTS": "1"})
    gen = unwrap_fixture(pubsub.pubsub_service)(
        mock_cs,
        PUBSUB_IMAGE,
        "pytest-databases",
        "database",
        18085,
        120,
        {"/var/lib/pubsub": "size=64m"},
        "1g",
        env_override,
        "linux/amd64",
    )
    svc = next(gen)
    assert svc.port == 18085
    with pytest.raises(StopIteration):
        next(gen)

    run_kwargs = mock_cs.run.call_args.kwargs
    assert run_kwargs["host_port"] == 18085
    assert run_kwargs["timeout"] == 120
    assert run_kwargs["tmpfs"] == {"/var/lib/pubsub": "size=64m"}
    assert run_kwargs["mem_limit"] == "1g"
    assert run_kwargs["platform"] == "linux/amd64"
    assert type(run_kwargs["env"]) is dict
    assert run_kwargs["env"] == {"CLOUDSDK_CORE_DISABLE_PROMPTS": "1"}

    mock_cs.reset_mock()
    with provide_pubsub_service(mock_cs, PUBSUB_IMAGE, "pytest-databases", "database"):
        pass
    default_kwargs = mock_cs.run.call_args.kwargs
    assert default_kwargs["host_port"] is None
    assert default_kwargs["timeout"] == DEFAULT_PUBSUB_STARTUP_TIMEOUT
    assert default_kwargs["tmpfs"] is None
    assert default_kwargs["mem_limit"] is None
    assert default_kwargs["env"] is None
    assert default_kwargs["platform"] is None


@pytest.mark.parametrize("bad_timeout", [0, -5, True])
def test_provide_pubsub_service_rejects_invalid_timeout(bad_timeout: Any) -> None:
    """Verify provide_pubsub_service rejects non-positive or boolean startup timeouts."""
    container_service = MagicMock()
    with (
        pytest.raises(ValueError, match="timeout must be a positive integer"),
        provide_pubsub_service(
            container_service,
            PUBSUB_IMAGE,
            "pytest-databases",
            "database",
            timeout=bad_timeout,
        ),
    ):
        pass
    container_service.run.assert_not_called()
