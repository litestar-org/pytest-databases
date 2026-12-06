"""Unit tests for deterministic session ownership and scoped cleanup."""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import filelock
import pytest

import pytest_databases
from pytest_databases import (
    MANAGED_LABEL,
    OWNER_LABEL,
    SERVICE_LABEL,
    ContainerService,
    DockerService,
    derive_session_owner_id,
    docker,
    has_active_owner_sessions,
    helpers,
    register_plugins,
    resolve_postgres_backend,
    should_keep_containers,
    should_skip_unavailable_runtime,
    stop_owned_containers,
)
from pytest_databases._service import (
    _COMPLETED_SESSION_RUNS,
    _RUNTIME_STASH_KEY,
    POSTGRES_BACKEND_ENV,
    SESSION_LOCK_DIR_ENV,
    SKIP_UNAVAILABLE_RUNTIME_ENV,
    _cleanup_session_containers,
    _session_lock_dir,
    container_runtime,
)
from pytest_databases.runtime import ContainerRuntimeConfig, RuntimeResolutionError, RuntimeType
from tests.conftest import unwrap_fixture

if TYPE_CHECKING:
    from pathlib import Path


class FakeContainers:
    """Mock container collection for testing ownership filtering."""

    def __init__(self, listed: list[Any] | None = None) -> None:
        self.listed = listed or []
        self.list_calls: list[dict[str, Any]] = []
        self.run_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def list(self, **kwargs: Any) -> list[Any]:
        """Record list invocation and return canned container list."""
        self.list_calls.append(kwargs)
        return self.listed

    def run(self, *args: Any, **kwargs: Any) -> object:
        """Record run invocation and return a stub container object."""
        self.run_calls.append((args, kwargs))
        return MagicMock()


class FakeClient:
    """Mock DockerClient with controlled container collections."""

    def __init__(self, containers: FakeContainers | None = None) -> None:
        self.containers = containers or FakeContainers()
        self.close_calls = 0

    def close(self) -> None:
        """Record client close."""
        self.close_calls += 1


def make_service(
    tmp_path: Path,
    *,
    owner_id: str = "a" * 12,
    client: FakeClient | None = None,
) -> ContainerService:
    """Helper to construct a ContainerService with fake dependencies."""
    mock_session = MagicMock()
    mock_session.config.rootpath = tmp_path
    runtime_config = ContainerRuntimeConfig(RuntimeType.DOCKER, "unix:///docker.sock", "test")
    return ContainerService(
        client=cast("Any", client or FakeClient()),
        tmp_path=tmp_path,
        session=mock_session,
        runtime_config=runtime_config,
        owner_id=owner_id,
    )


def test_docker_service_is_a_compatibility_alias() -> None:
    """Ensure DockerService is an alias for ContainerService."""
    assert DockerService is ContainerService


def test_derive_session_owner_id_is_deterministic(tmp_path: Path) -> None:
    """Ensure identical paths produce identical 12-char hex digests."""
    first = derive_session_owner_id(tmp_path)
    second = derive_session_owner_id(tmp_path)
    assert first == second
    assert len(first) == 12
    assert all(c in "0123456789abcdef" for c in first)


def test_container_service_temp_dir_exposes_session_tmp_path(tmp_path: Path) -> None:
    """Ensure ContainerService.temp_dir returns the shared session temporary directory."""
    service = make_service(tmp_path)
    assert service.temp_dir == tmp_path
    assert service.temp_dir.is_dir()


def test_derive_session_owner_id_distinguishes_different_paths(tmp_path: Path) -> None:
    """Ensure distinct paths produce distinct owner digests."""
    dir_a = tmp_path / "worktree_a"
    dir_b = tmp_path / "worktree_b"
    dir_a.mkdir()
    dir_b.mkdir()
    assert derive_session_owner_id(dir_a) != derive_session_owner_id(dir_b)


def test_derive_session_owner_id_with_namespace(tmp_path: Path) -> None:
    """Ensure namespace suffix is sanitized and appended."""
    owner = derive_session_owner_id(tmp_path, namespace="CI-Job-123!")
    assert owner.endswith("_ci_job_123")


def test_derive_session_owner_id_with_env_namespace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure PYTEST_DATABASES_NAMESPACE environment variable is honored."""
    monkeypatch.setenv("PYTEST_DATABASES_NAMESPACE", "env_worker_42")
    owner = derive_session_owner_id(tmp_path)
    assert owner.endswith("_env_worker_42")


def test_container_lookup_uses_exact_owner_and_service_labels(tmp_path: Path) -> None:
    """Ensure _get_container filters specifically by managed, owner, and service labels."""
    container = MagicMock()
    containers = FakeContainers([container])
    service = make_service(tmp_path, client=FakeClient(containers), owner_id="1234567890ab")

    assert service._get_container("postgres") is container
    assert containers.list_calls == [
        {
            "filters": {
                "label": [
                    f"{MANAGED_LABEL}=true",
                    f"{OWNER_LABEL}=1234567890ab",
                    f"{SERVICE_LABEL}=postgres",
                ]
            },
            "ignore_removed": True,
        }
    ]


def test_owner_names_make_same_logical_service_independent(tmp_path: Path) -> None:
    """Ensure separate owner IDs generate distinct container names."""
    first = make_service(tmp_path, owner_id="111111111111")
    second = make_service(tmp_path, owner_id="222222222222")

    assert first.container_name("postgres") != second.container_name("postgres")
    assert first.container_name("postgres").endswith("111111111111")
    assert second.container_name("postgres").endswith("222222222222")


def test_managed_run_container_injects_owner_labels_and_namespaced_name(
    tmp_path: Path,
) -> None:
    """Ensure run_container helper attaches ownership metadata."""
    containers = FakeContainers()
    service = make_service(tmp_path, client=FakeClient(containers), owner_id="abcdef123456")

    service.run_container("busybox:latest", "true", service_name="bootstrap")

    assert len(containers.run_calls) == 1
    _, kwargs = containers.run_calls[0]
    assert kwargs["name"] == service.container_name("bootstrap")
    assert kwargs["labels"] == {
        MANAGED_LABEL: "true",
        OWNER_LABEL: "abcdef123456",
        SERVICE_LABEL: "bootstrap",
    }


def test_cleanup_filters_one_owner_and_leaves_other_sessions_unlisted() -> None:
    """Ensure stop_owned_containers filters strictly by the target owner ID."""
    running = MagicMock(status="running")
    client = FakeClient(FakeContainers([running]))

    stop_owned_containers(cast("Any", client), "target-owner-id")

    assert client.containers.list_calls[0]["filters"] == {"label": f"{OWNER_LABEL}=target-owner-id"}
    running.kill.assert_called_once_with()


def test_container_service_lifecycle_cleans_owned_containers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure __enter__ and __exit__ trigger scoped cleanup of owned containers."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "locks"))
    stray_container = MagicMock(status="running")
    containers = FakeContainers([stray_container])
    client = FakeClient(containers)
    service = make_service(tmp_path, client=client, owner_id="session123456")

    with service:
        stray_container.kill.assert_called_once_with()
        stray_container.kill.reset_mock()

    stray_container.kill.assert_called_once_with()


def test_concurrent_sessions_share_owner_without_killing_active_containers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ensure concurrent local sessions sharing an owner_id defer teardown until the last session exits."""
    lock_root = tmp_path / "session_locks"
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(lock_root))

    owner_id = "sharedowner12"
    stale_dir = lock_root / owner_id
    stale_dir.mkdir(parents=True)
    stale_lease = stale_dir / "deadrun000000__999999_deadbeef.lease"
    stale_lease.write_text("", encoding="utf-8")
    assert has_active_owner_sessions(owner_id) is False
    assert not stale_lease.exists()

    running_container = MagicMock(status="running")
    client = FakeClient(FakeContainers([running_container]))
    run_a_dir = tmp_path / "run_a"
    run_b_dir = tmp_path / "run_b"
    run_a_dir.mkdir()
    run_b_dir.mkdir()
    svc_a = make_service(run_a_dir, client=client, owner_id=owner_id)
    svc_b = make_service(run_b_dir, client=client, owner_id=owner_id)

    ctrl_b = run_b_dir / "ctrl"
    ctrl_b.write_text(owner_id, encoding="utf-8")
    runtime = MagicMock(spec=ContainerRuntimeConfig)
    runtime.create_client.return_value = client

    with svc_a:
        running_container.kill.assert_called_once_with()
        running_container.kill.reset_mock()
        assert has_active_owner_sessions(owner_id) is True

        with svc_b:
            running_container.kill.assert_not_called()

        running_container.kill.assert_not_called()
        _cleanup_session_containers(make_finishing_session(run_b_dir, runtime), ctrl_b)
        running_container.kill.assert_not_called()

    running_container.kill.assert_called_once_with()
    assert has_active_owner_sessions(owner_id) is False


def test_container_service_records_owner_in_control_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure entering the service writes its owner to the session control file."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "locks"))
    ctrl_file = tmp_path / "ctrl"
    monkeypatch.setattr("pytest_databases._service._get_ctrl_file", lambda _session: ctrl_file)
    service = make_service(tmp_path, owner_id="custom-owner")

    with service:
        assert ctrl_file.read_text(encoding="utf-8") == "custom-owner"


def make_finishing_session(tmp_path: Path, runtime: ContainerRuntimeConfig | None) -> MagicMock:
    """Build a session whose config carries a real stash and rootpath."""
    session = MagicMock()
    session.config.rootpath = tmp_path
    session.config.stash = pytest.Stash()
    session.config.getoption.return_value = None
    session.config.getini.return_value = ""
    if runtime is not None:
        session.config.stash[_RUNTIME_STASH_KEY] = runtime
    return session


def test_session_cleanup_reuses_stashed_runtime_and_recorded_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure controller cleanup uses the resolved runtime and the owner written to the control file."""
    ctrl_file = tmp_path / "ctrl"
    ctrl_file.write_text("recorded-owner", encoding="utf-8")
    client = FakeClient()
    runtime = MagicMock(spec=ContainerRuntimeConfig)
    runtime.create_client.return_value = client

    def fail_resolution(*_args: object, **_kwargs: object) -> ContainerRuntimeConfig:
        msg = "should not resolve again"
        raise AssertionError(msg)

    monkeypatch.setattr("pytest_databases._service.resolve_container_runtime", fail_resolution)
    _cleanup_session_containers(make_finishing_session(tmp_path, runtime), ctrl_file)

    assert client.containers.list_calls[0]["filters"] == {"label": f"{OWNER_LABEL}=recorded-owner"}
    assert client.close_calls == 1


def test_session_cleanup_warns_instead_of_raising_on_resolution_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ensure a runtime resolution failure at session end becomes a warning."""
    ctrl_file = tmp_path / "ctrl"
    ctrl_file.write_text("recorded-owner", encoding="utf-8")

    def unavailable(*_args: object, **_kwargs: object) -> ContainerRuntimeConfig:
        msg = "no runtime reachable"
        raise RuntimeResolutionError(msg)

    monkeypatch.setattr("pytest_databases._service.resolve_container_runtime", unavailable)

    with pytest.warns(RuntimeWarning, match="no runtime reachable"):
        _cleanup_session_containers(make_finishing_session(tmp_path, None), ctrl_file)


def test_pytest_plugin_does_not_import_docker_package(pytester: pytest.Pytester) -> None:
    """Ensure pytest11 plugin startup does not import pytest_databases.docker."""
    pytester.makepyfile(
        textwrap.dedent(
            """
            import sys


            def test_no_eager_docker_import() -> None:
                assert "pytest_databases._service" in sys.modules
                assert "pytest_databases.docker" not in sys.modules
            """
        )
    )
    result = pytester.runpytest_subprocess("-o", "addopts=", "-q")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        ("True", True),
        ("true", True),
        ("1", True),
        ("yes", True),
        (" yes ", True),
        ("y", True),
        ("Y", True),
        ("T", True),
        ("on", True),
        ("enabled", True),
        ("ok", True),
        (None, False),
        ("", False),
        ("false", False),
        ("0", False),
        ("TRUE", False),
    ],
)
def test_true_values_compatibility_and_keep_containers(
    monkeypatch: pytest.MonkeyPatch,
    env_value: str | None,
    expected: bool,
) -> None:
    """Ensure TRUE_VALUES stays compatible across helpers and docker packages."""
    assert docker.TRUE_VALUES is helpers.TRUE_VALUES
    assert len(helpers.TRUE_VALUES) == 10
    assert "TRUE_VALUES" in helpers.__all__
    assert "TRUE_VALUES" in docker.__all__
    if env_value is None:
        monkeypatch.delenv("PYTEST_DATABASES_KEEP_CONTAINERS", raising=False)
    else:
        monkeypatch.setenv("PYTEST_DATABASES_KEEP_CONTAINERS", env_value)
    assert should_keep_containers(None) is expected


@pytest.mark.parametrize(
    ("cli_args", "ini_value", "env_value", "expected", "raises_usage_error"),
    [
        ([], None, None, "docker", False),
        ([], None, "embedded", "embedded", False),
        ([], "docker", "embedded", "docker", False),
        (["--postgres-backend=embedded"], "docker", "docker", "embedded", False),
        ([], None, " EMBEDDED ", "embedded", False),
        ([], "sqlite", None, None, True),
        ([], None, "podman", None, True),
    ],
)
def test_resolve_postgres_backend_precedence(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    cli_args: list[str],
    ini_value: str | None,
    env_value: str | None,
    expected: str | None,
    raises_usage_error: bool,
) -> None:
    """Verify --postgres-backend resolves CLI > ini > PYTEST_DATABASES_POSTGRES_BACKEND > docker."""
    if env_value is None:
        monkeypatch.delenv(POSTGRES_BACKEND_ENV, raising=False)
    else:
        monkeypatch.setenv(POSTGRES_BACKEND_ENV, env_value)
    if ini_value is not None:
        pytester.makeini(f"[pytest]\npostgres_backend = {ini_value}\n")
    config = pytester.parseconfig(*cli_args)
    if raises_usage_error:
        with pytest.raises(pytest.UsageError, match=r"docker.*embedded"):
            resolve_postgres_backend(config)
        return
    assert resolve_postgres_backend(config) == expected


def test_enter_releases_lease_on_exception_and_holds_coord_lock_during_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify __enter__ cleans up its lease on error and holds .coord.lock across stop_owned_containers."""
    lock_root = tmp_path / "locks"
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(lock_root))
    owner_id = "toctou_owner"
    coord_lock_path = _session_lock_dir(owner_id) / ".coord.lock"
    coord_locked_during_list: list[bool] = []

    class _LockCheckingContainers(FakeContainers):
        def list(self, **kwargs: Any) -> list[Any]:
            probe = filelock.FileLock(coord_lock_path)
            try:
                probe.acquire(timeout=0)
            except filelock.Timeout:
                coord_locked_during_list.append(True)
            else:
                probe.release()
                coord_locked_during_list.append(False)
            return super().list(**kwargs)

    client = FakeClient(_LockCheckingContainers())
    service = make_service(tmp_path, client=client, owner_id=owner_id)
    with service:
        pass
    assert coord_locked_during_list == [True, True]

    ctrl_file = tmp_path / "ctrl"
    ctrl_file.write_text(owner_id, encoding="utf-8")
    runtime = MagicMock(spec=ContainerRuntimeConfig)
    runtime.create_client.return_value = client
    _cleanup_session_containers(make_finishing_session(tmp_path, runtime), ctrl_file)
    runtime.create_client.assert_not_called()

    _COMPLETED_SESSION_RUNS.clear()
    _cleanup_session_containers(make_finishing_session(tmp_path, runtime), ctrl_file)
    assert coord_locked_during_list == [True, True, True]
    assert runtime.create_client.call_count == 1

    def _boom_list(**_kwargs: Any) -> list[Any]:
        msg = "daemon down"
        raise RuntimeError(msg)

    failing_containers = FakeContainers()
    monkeypatch.setattr(failing_containers, "list", _boom_list)
    failing_service = make_service(tmp_path, client=FakeClient(failing_containers), owner_id="leak_owner")
    with pytest.raises(RuntimeError, match="daemon down"), failing_service:
        pass
    assert failing_service._session_lease is None
    assert failing_service._session_lease_path is None
    assert has_active_owner_sessions("leak_owner") is False


def test_register_plugins_normalization_dedup_and_ignore_missing() -> None:
    """Verify register_plugins normalizes plugin names, skips duplicates, and handles ignore_missing."""
    loaded: set[str] = {"pytest_databases.docker.already"}
    imported: list[str] = []

    def _has_plugin(name: str) -> bool:
        return name in loaded

    def _import_plugin(name: str) -> None:
        if name.endswith("missing"):
            msg = f"no module {name}"
            raise ImportError(msg)
        loaded.add(name)
        imported.append(name)

    config = MagicMock()
    config.pluginmanager.has_plugin.side_effect = _has_plugin
    config.pluginmanager.import_plugin.side_effect = _import_plugin

    registered = register_plugins(
        config,
        "postgres",
        "docker",
        "embedded",
        "docker.redis",
        "embedded.postgres",
        "pytest_databases.docker.mysql",
        "already",
        "postgres",
        "missing",
        ignore_missing=True,
    )
    assert registered == (
        "pytest_databases.docker.postgres",
        "pytest_databases.docker",
        "pytest_databases.embedded",
        "pytest_databases.docker.redis",
        "pytest_databases.embedded.postgres",
        "pytest_databases.docker.mysql",
    )
    assert imported == list(registered)

    with pytest.raises(ImportError):
        register_plugins(config, "missing", ignore_missing=False)


def test_skip_unavailable_runtime_options_and_fixture(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify --skip-unavailable-runtime, ini option, env var, and container_runtime fixture skip behavior."""
    monkeypatch.delenv(SKIP_UNAVAILABLE_RUNTIME_ENV, raising=False)
    default_cfg = pytester.parseconfig()
    assert should_skip_unavailable_runtime(default_cfg) is False

    cli_cfg = pytester.parseconfig("--skip-unavailable-runtime")
    assert should_skip_unavailable_runtime(cli_cfg) is True

    monkeypatch.setenv(SKIP_UNAVAILABLE_RUNTIME_ENV, "1")
    assert should_skip_unavailable_runtime(default_cfg) is True
    monkeypatch.delenv(SKIP_UNAVAILABLE_RUNTIME_ENV, raising=False)

    pytester.makeini("[pytest]\nskip_unavailable_runtime = true\n")
    ini_cfg = pytester.parseconfig()
    assert should_skip_unavailable_runtime(ini_cfg) is True

    def _fail_runtime(*_a: object, **_kw: object) -> ContainerRuntimeConfig:
        msg = "no docker"
        raise RuntimeResolutionError(msg)

    monkeypatch.setattr("pytest_databases._service.resolve_container_runtime", _fail_runtime)
    req_skip = MagicMock(config=cli_cfg)
    with pytest.raises(pytest.skip.Exception, match="no docker"):
        unwrap_fixture(container_runtime)(req_skip)

    req_fail = MagicMock(config=default_cfg)
    with pytest.raises(RuntimeResolutionError, match="no docker"):
        unwrap_fixture(container_runtime)(req_fail)


def test_container_service_standalone_and_public_exports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ContainerService.standalone lifecycle, temp dir cleanup, and top-level public exports."""
    assert "register_plugins" in pytest_databases.__all__
    assert "resolve_postgres_backend" in pytest_databases.__all__
    assert "should_skip_unavailable_runtime" in pytest_databases.__all__

    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "locks"))
    client = FakeClient()
    runtime = MagicMock(spec=ContainerRuntimeConfig)
    runtime.create_client.return_value = client

    with ContainerService.standalone(runtime=runtime, namespace="cli-run") as service:
        managed_tmp = service.temp_dir
        assert managed_tmp.is_dir()
        assert service.owner_id.endswith("_cli_run")
        assert service._session is None

    assert not managed_tmp.exists()
    assert client.close_calls == 1
