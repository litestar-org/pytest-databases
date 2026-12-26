"""Unit tests for lock-free dynamic port retry, healthcheck readiness, and container capabilities."""

from __future__ import annotations

import concurrent.futures
import http.server
import io
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, call

import filelock
import pytest
from docker.errors import APIError, DockerException, ImageNotFound, NotFound

import pytest_databases
from pytest_databases import (
    ContainerService,
    ServiceReadinessTimeoutError,
    copy_from_container,
    copy_to_container,
    create_s3_bucket,
    exec_container_command,
    send_http_request,
    should_keep_containers,
    wait_for_container_health,
)
from pytest_databases import _service as service_mod
from pytest_databases import helpers as helpers_mod
from pytest_databases._service import (
    _COMPLETED_SESSION_RUNS,
    _NON_RUNNING_ORPHAN_STATUSES,
    _REGISTERED_ATEXIT_RUNS,
    _RUNTIME_STASH_KEY,
    SESSION_LOCK_DIR_ENV,
    _check_container_alive,
    _cleanup_session_containers,
    _ensure_image,
    _get_base_tmp_path,
    _register_atexit_cleanup,
    _resolve_binding,
    _session_lock_dir,
    _stop_single_container,
    _wait_for_readiness,
    container_client,
    container_runtime,
    container_service,
    docker_client,
    docker_service,
    get_docker_client,
    get_docker_host,
    pytest_sessionfinish,
    stop_all_containers,
    stop_owned_containers,
)
from pytest_databases.docker import DockerServiceRegistry, wait_until_responsive
from pytest_databases.helpers import http_request
from pytest_databases.runtime import ContainerRuntimeConfig, RuntimeResolutionError, RuntimeType
from pytest_databases.types import ServiceContainer
from tests.conftest import unwrap_fixture

if TYPE_CHECKING:
    from pathlib import Path


def make_service(
    tmp_path: Path,
    client: Any,
    *,
    keep_containers: bool = False,
    basetemp: Path | None = None,
) -> ContainerService:
    """Construct a ContainerService instance with a mock client."""
    mock_session = MagicMock()
    mock_session.config.rootpath = tmp_path
    mock_session.config.getoption.side_effect = lambda opt, default=None: (
        keep_containers if opt == "--keep-containers" else default
    )
    mock_session.config._tmp_path_factory.getbasetemp.return_value = tmp_path if basetemp is None else basetemp
    if basetemp is None:
        del mock_session.config.workerinput
    runtime_config = ContainerRuntimeConfig(RuntimeType.DOCKER, "unix:///docker.sock", "test")
    client.containers.list.return_value = []
    return ContainerService(
        client=client,
        tmp_path=tmp_path,
        session=mock_session,
        runtime_config=runtime_config,
        owner_id="0123456789ab",
    )


def test_service_exports_session_lock_dir_env() -> None:
    """Ensure SESSION_LOCK_DIR_ENV is declared in pytest_databases._service.__all__."""
    assert "SESSION_LOCK_DIR_ENV" in service_mod.__all__
    assert isinstance(service_mod.__all__, tuple)


def test_dynamic_port_retry_succeeds_on_second_attempt(tmp_path: Path) -> None:
    """Ensure dynamic port allocation retries when encountering address already in use."""
    mock_client = MagicMock()
    mock_container = MagicMock(status="running", attrs={"State": {"Status": "running"}})
    mock_container.ports = {"5432/tcp": [{"HostPort": "32800"}]}

    port_error = APIError(
        "driver failed programming external connectivity: failed to bind host port: address already in use"
    )
    mock_client.containers.run.side_effect = [port_error, mock_container]

    service = make_service(tmp_path, mock_client)

    with service.run(
        image="postgres:latest",
        container_port=5432,
        name="retry_test",
        check=lambda _s: True,
    ) as s:
        assert s.port == 32800

    assert mock_client.containers.run.call_count == 2
    first_kwargs = mock_client.containers.run.call_args_list[0].kwargs
    assert first_kwargs["name"] == service.container_name("pytest_databases_retry_test")
    assert first_kwargs["labels"] == service.container_labels("pytest_databases_retry_test")
    mock_client.containers.get.assert_called_once_with(service.container_name("pytest_databases_retry_test"))


def test_pinned_port_does_not_retry_on_conflict(tmp_path: Path) -> None:
    """Ensure explicit host_port fails immediately without retry on port collision."""
    mock_client = MagicMock()
    port_error = APIError("failed to bind host port 0.0.0.0:15432/tcp: address already in use")
    mock_client.containers.run.side_effect = port_error

    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(APIError),
        service.run(
            image="postgres:latest",
            container_port=5432,
            name="pinned_conflict",
            host_port=15432,
            check=lambda _s: True,
        ),
    ):
        pass

    assert mock_client.containers.run.call_count == 1


def test_dynamic_port_retry_re_raises_after_three_failures(tmp_path: Path) -> None:
    """Ensure dynamic port allocation gives up after 3 consecutive collisions."""
    mock_client = MagicMock()
    port_error = APIError("listen tcp4 0.0.0.0:33000: bind: address already in use")
    mock_client.containers.run.side_effect = [port_error, port_error, port_error]

    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(APIError),
        service.run(
            image="postgres:latest",
            container_port=5432,
            name="three_failures",
            check=lambda _s: True,
        ),
    ):
        pass

    assert mock_client.containers.run.call_count == 3


def test_unrelated_apierror_does_not_retry(tmp_path: Path) -> None:
    """Ensure errors not involving port in use are raised immediately."""
    mock_client = MagicMock()
    disk_error = APIError("no space left on device")
    mock_client.containers.run.side_effect = disk_error

    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(APIError),
        service.run(
            image="postgres:latest",
            container_port=5432,
            name="disk_error",
            check=lambda _s: True,
        ),
    ):
        pass

    assert mock_client.containers.run.call_count == 1


def test_container_fast_fail_when_status_exited(tmp_path: Path) -> None:
    """Ensure readiness check raises RuntimeError immediately if container status is exited."""
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_container.status = "exited"
    mock_container.ports = {"5432/tcp": [{"HostPort": "32800"}]}
    mock_container.logs.return_value = b"FATAL: configuration error"
    mock_client.containers.run.return_value = mock_container

    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(RuntimeError, match="exited prematurely with status 'exited'"),
        service.run(
            image="postgres:latest",
            container_port=5432,
            name="fast_fail_test",
            check=lambda _s: False,
            timeout=10,
        ),
    ):
        pass


def test_disappeared_container_stops_readiness(tmp_path: Path) -> None:
    """A 404 after port binding must abort before the first probe."""
    client = MagicMock()
    service = make_service(tmp_path, client)
    container = client.containers.run.return_value
    container.status = "running"
    container.ports = {"5432/tcp": [{"HostPort": "32800"}]}
    container.reload.side_effect = [None, NotFound("gone")]
    container.remove.side_effect = NotFound("already gone")
    check = MagicMock(return_value=False)

    with (
        pytest.raises(RuntimeError, match=r"pytest_databases_missing.*disappeared") as exc,
        service.run("postgres", 5432, "missing", check=check, timeout=0),
    ):
        pytest.fail("Unexpected readiness")

    assert isinstance(exc.value.__cause__, NotFound)
    check.assert_not_called()
    container.remove.assert_called_once_with(force=True)


@pytest.mark.parametrize(("status", "code", "oom"), [("exited", 1, False), ("dead", 137, True), ("exited", 0, False)])
def test_exit_diagnostics_before_port_binding(tmp_path: Path, status: str, code: int, oom: bool) -> None:
    """Preserve state and logs before cleaning up a container that never bound its port."""
    client = MagicMock()
    service = make_service(tmp_path, client)
    container = client.containers.run.return_value
    container.status = status
    container.attrs = {"State": {"ExitCode": code, "OOMKilled": oom}}
    container.logs.return_value = b"startup failed\n"

    with (
        pytest.raises(RuntimeError, match=f"status '{status}'") as exc,
        service.run("postgres", 5432, "crash", check=lambda _: True),
    ):
        pytest.fail("Unexpected readiness")

    assert f"ExitCode={code}" in str(exc.value)
    assert f"OOMKilled={oom}" in str(exc.value)
    assert "startup failed" in str(exc.value)
    container.logs.assert_called_once_with(tail=50)
    container.remove.assert_called_once_with(force=True)
    container.kill.assert_not_called()


def test_startup_log_tail_diagnostics() -> None:
    """Distinguish empty output, removal, and transport failures."""
    container = MagicMock()
    container.logs.side_effect = [b"  \n", NotFound("gone"), OSError("broken pipe")]
    assert service_mod._read_container_log_tail(container) == "<no logs available>"
    assert "removed" in service_mod._read_container_log_tail(container)
    assert "broken pipe" in service_mod._read_container_log_tail(container)


@pytest.mark.parametrize(
    ("reused", "keep", "transient"), [(False, False, False), (True, False, True), (False, True, True)]
)
def test_startup_cleanup_ownership(tmp_path: Path, reused: bool, keep: bool, transient: bool) -> None:
    """Only clean up new, unretained containers when startup fails after binding."""
    client = MagicMock()
    service = make_service(tmp_path, client, keep_containers=keep)
    container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "32800"}]})
    client.containers.list.return_value = [container] if reused else []
    client.containers.run.return_value = container
    container.logs.return_value = b"still starting"

    with (
        pytest.raises(ServiceReadinessTimeoutError, match="still starting"),
        service.run("postgres", 5432, "slow", check=lambda _: False, timeout=0, transient=transient),
    ):
        pytest.fail("Unexpected readiness")

    if reused or keep:
        container.kill.assert_not_called()
        container.remove.assert_not_called()
    else:
        container.remove.assert_called_once_with(force=True)


def test_successful_start_retains_container(tmp_path: Path) -> None:
    """Leave the container available for reuse and session teardown."""
    client = MagicMock()
    service = make_service(tmp_path, client)
    container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "32800"}]})
    client.containers.run.return_value = container
    with service.run("postgres", 5432, "ready", check=lambda _: True) as handle:
        assert handle.container is container
    assert not client.containers.run.call_args.kwargs.get("remove")
    container.remove.assert_not_called()


def test_resolve_port_extracts_mapped_host_port() -> None:
    """Ensure ContainerService.resolve_port extracts port binding."""
    mock_container = MagicMock()
    mock_container.ports = {"9020/tcp": [{"HostPort": "39020"}]}
    port = ContainerService.resolve_port(mock_container, 9020)
    assert port == 39020


def test_wait_for_health_succeeds_when_healthy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure wait_for_health=True keeps polling State.Health.Status while starting and returns once healthy."""
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_container.status = "running"
    mock_container.ports = {"5432/tcp": [{"HostPort": "32801"}]}
    sleeps: list[float] = []
    monkeypatch.setattr("pytest_databases._service.time.sleep", sleeps.append)

    starting = {"Status": "running", "Health": {"Status": "starting", "Log": []}}
    states = [
        starting,
        starting,
        {"Status": "running", "Health": {"Status": "healthy", "Log": [{"ExitCode": 0, "Output": "ok"}]}},
    ]
    call_idx = 0

    def reload_side_effect() -> None:
        nonlocal call_idx
        idx = min(call_idx, len(states) - 1)
        mock_container.attrs = {"State": states[idx]}
        call_idx += 1

    mock_container.reload.side_effect = reload_side_effect
    mock_client.containers.run.return_value = mock_container

    service = make_service(tmp_path, mock_client)
    with service.run(
        image="postgres:latest",
        container_port=5432,
        name="health_ok",
        wait_for_health=True,
        pause=0.01,
    ) as s:
        assert s.port == 32801

    assert call_idx == len(states)
    assert sleeps == [0.01]


def test_wait_for_health_times_out_while_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure a container that stays in the starting state fails after the timeout."""
    clock = iter(range(100))
    monkeypatch.setattr("pytest_databases._service.time.time", lambda: float(next(clock)))
    monkeypatch.setattr("pytest_databases._service.time.sleep", lambda _pause: None)
    mock_container = MagicMock(status="running")
    mock_container.attrs = {"State": {"Status": "running", "Health": {"Status": "starting", "Log": []}}}

    with pytest.raises(RuntimeError, match=r"did not become healthy within 3s \(last status: 'starting'\)"):
        wait_for_container_health(mock_container, "pytest_databases_slow", timeout=3, pause=0.01)


def test_wait_for_health_fails_immediately_without_healthcheck(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure wait_for_health on an image without HEALTHCHECK fails at once instead of waiting for the timeout."""
    sleeps: list[float] = []
    monkeypatch.setattr("pytest_databases._service.time.sleep", sleeps.append)
    mock_container = MagicMock(status="running")
    mock_container.attrs = {"State": {"Status": "running"}, "Config": {"Image": "postgres:18"}}

    with pytest.raises(RuntimeError, match=r"image 'postgres:18' defines no HEALTHCHECK"):
        wait_for_container_health(mock_container, "pytest_databases_plain", timeout=60, pause=1)
    assert sleeps == []


def test_wait_for_health_fails_fast_when_unhealthy() -> None:
    """Ensure wait_for_container_health raises RuntimeError with logs when unhealthy."""
    mock_container = MagicMock()
    mock_container.status = "running"
    mock_container.attrs = {
        "State": {
            "Status": "running",
            "Health": {
                "Status": "unhealthy",
                "Log": [{"ExitCode": 1, "Output": "database readiness probe failed"}],
            },
        }
    }

    with pytest.raises(RuntimeError, match="database readiness probe failed"):
        wait_for_container_health(mock_container, "pytest_databases_broken", timeout=2, pause=0.01)


def test_enterprise_container_capabilities_forwarded(tmp_path: Path) -> None:
    """Ensure enterprise runtime kwargs including user, tmpfs, and extra_hosts are forwarded."""
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_container.status = "running"
    mock_container.ports = {"50000/tcp": [{"HostPort": "50000"}]}
    mock_client.containers.run.return_value = mock_container
    volumes = {"/host/wallet": {"bind": "/u01/app/oracle/wallets/tls_wallet", "mode": "rw"}}
    tmpfs = {"/run/scratch": "size=64m"}
    extra_hosts = {"db.internal": "127.0.0.1"}

    service = make_service(tmp_path, mock_client)
    with service.run(
        image="icr.io/db2_community/db2:latest",
        container_port=50000,
        name="db2_cap_test",
        command=["/bin/sh", "-c", "echo ok"],
        entrypoint=["/entrypoint.sh"],
        shm_size="2g",
        privileged=True,
        ipc_mode="host",
        cap_add=["SYS_ADMIN", "IPC_LOCK"],
        devices=["/dev/fuse"],
        hostname="my-adb.adb.us-ashburn-1.oraclecloud.com",
        volumes=volumes,
        user="1001:1001",
        tmpfs=tmpfs,
        extra_hosts=extra_hosts,
        check=lambda _s: True,
    ):
        pass

    _, kwargs = mock_client.containers.run.call_args
    assert kwargs["shm_size"] == "2g"
    assert kwargs["entrypoint"] == ["/entrypoint.sh"]
    assert kwargs["privileged"] is True
    assert kwargs["ipc_mode"] == "host"
    assert kwargs["cap_add"] == ["SYS_ADMIN", "IPC_LOCK"]
    assert kwargs["devices"] == ["/dev/fuse"]
    assert kwargs["hostname"] == "my-adb.adb.us-ashburn-1.oraclecloud.com"
    assert kwargs["volumes"] == volumes
    assert kwargs["user"] == "1001:1001"
    assert kwargs["tmpfs"] == tmpfs
    assert kwargs["extra_hosts"] == extra_hosts


@pytest.mark.parametrize(
    ("value", "expected"), [("1", True), ("on", True), ("enabled", True), ("0", False), ("", False)]
)
def test_should_keep_containers_reads_truthy_env_values(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    """Verify PYTEST_DATABASES_KEEP_CONTAINERS accepts the shared truthy values."""
    monkeypatch.setenv("PYTEST_DATABASES_KEEP_CONTAINERS", value)
    assert should_keep_containers() is expected


def test_should_keep_containers_respects_env_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify should_keep_containers honors environment variable and CLI flag and skips teardown."""
    monkeypatch.delenv("PYTEST_DATABASES_KEEP_CONTAINERS", raising=False)
    assert should_keep_containers() is False

    monkeypatch.setenv("PYTEST_DATABASES_KEEP_CONTAINERS", "1")
    assert should_keep_containers() is True

    monkeypatch.delenv("PYTEST_DATABASES_KEEP_CONTAINERS", raising=False)
    mock_client = MagicMock()
    mock_container = MagicMock()
    mock_container.status = "running"
    mock_container.ports = {"5432/tcp": [{"HostPort": "32802"}]}
    mock_client.containers.run.return_value = mock_container

    service = make_service(tmp_path, mock_client, keep_containers=True)
    with (
        service,
        service.run(
            image="postgres:latest",
            container_port=5432,
            name="keep_test",
            transient=True,
            check=lambda _s: True,
        ),
    ):
        pass

    mock_container.stop.assert_not_called()
    mock_container.kill.assert_not_called()


def test_wait_until_responsive_retries_and_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify wait_until_responsive retries until check returns True and raises RuntimeError on timeout."""
    monkeypatch.setattr("pytest_databases.docker.time.sleep", lambda _s: None)
    attempts = 0

    def _eventual_ok(expected: int) -> bool:
        nonlocal attempts
        attempts += 1
        return attempts >= expected

    wait_until_responsive(_eventual_ok, timeout=1.0, pause=0.01, expected=2)
    assert attempts == 2

    ticks = iter([0.0, 0.5, 1.5])
    monkeypatch.setattr("pytest_databases.docker.timeit.default_timer", lambda: next(ticks))
    with pytest.raises(RuntimeError, match="Timeout reached while waiting on service!"):
        wait_until_responsive(lambda: False, timeout=1.0, pause=0.01)


@pytest.mark.parametrize(
    ("docker_host", "expected_ip", "raises"),
    [
        ("", "127.0.0.1", False),
        ("unix:///var/run/docker.sock", "127.0.0.1", False),
        ("tcp://192.168.99.100:2376", "192.168.99.100", False),
        ("http://invalid-host", "", True),
    ],
)
def test_docker_service_registry_get_docker_ip(
    monkeypatch: pytest.MonkeyPatch,
    docker_host: str,
    expected_ip: str,
    raises: bool,
) -> None:
    """Verify DockerServiceRegistry._get_docker_ip parses empty, unix://, tcp://, and rejects invalid hosts."""
    if docker_host:
        monkeypatch.setenv("DOCKER_HOST", docker_host)
    else:
        monkeypatch.delenv("DOCKER_HOST", raising=False)

    if raises:
        with pytest.raises(ValueError, match="Invalid value for DOCKER_HOST"):
            DockerServiceRegistry._get_docker_ip()
    else:
        assert DockerServiceRegistry._get_docker_ip() == expected_ip


@pytest.mark.parametrize("skip_compose", [False, True])
def test_docker_service_registry_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    skip_compose: bool,
) -> None:
    """Verify DockerServiceRegistry start, stop, down, before_start callbacks, and SKIP_DOCKER_COMPOSE."""
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr("pytest_databases.docker.SKIP_DOCKER_COMPOSE", skip_compose)
    commands: list[list[str]] = []
    monkeypatch.setattr(
        "pytest_databases.docker.subprocess.run",
        lambda cmd, **_kw: commands.append(list(cmd)),
    )
    callback_calls: list[str] = []
    compose_file = tmp_path / "docker-compose.yml"
    compose_file.write_text("services: {}")

    with (
        pytest.deprecated_call(match="DockerServiceRegistry is deprecated"),
        DockerServiceRegistry(
            "gw0",
            compose_project_name="testproj",
            before_start=[lambda: callback_calls.append("ran")],
        ) as registry,
    ):
        registry.start(
            "postgres",
            [compose_file],
            check=lambda host, port: host == "127.0.0.1" and port == 5432,
            timeout=1.0,
            pause=0.01,
            port=5432,
        )
        registry.start(
            "postgres",
            [compose_file],
            check=lambda host: host == "127.0.0.1",
            timeout=1.0,
            pause=0.01,
        )
        registry.stop("postgres")

    assert callback_calls == ["ran", "ran"]
    if skip_compose:
        assert len(commands) == 1
        assert commands[0][-4:] == ["down", "--volumes", "-t", "10", "postgres"][-4:]
    else:
        assert any("up" in cmd for cmd in commands)
        assert any("down" in cmd for cmd in commands)


def test_container_service_lifecycle_and_helper_branches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify ContainerService xdist enter, network IP, image pull retry, port resolution, and cleanup branches."""
    monkeypatch.setattr("pytest_databases._service.time.sleep", lambda _s: None)
    mock_client = MagicMock()
    mock_client.containers.list.return_value = []
    service = make_service(tmp_path, mock_client)
    assert service.owner_id == "0123456789ab"
    assert service.resolve_service_host("10.1.2.3") == "10.1.2.3"
    service._runtime_config = None
    assert service.resolve_service_host() == "127.0.0.1"

    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    xdist_tmp = tmp_path / "xdist_run" / "gw0"
    xdist_tmp.mkdir(parents=True)
    xdist_service = make_service(xdist_tmp.parent, mock_client, basetemp=xdist_tmp)
    with xdist_service:
        assert (xdist_tmp.parent / "ctrl").exists()
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)

    net_container = MagicMock(name="c1")
    net_container.attrs = {"NetworkSettings": {"Networks": {}}}
    with pytest.raises(RuntimeError, match="no network settings"):
        ContainerService.get_internal_network_ip(net_container)

    net_container.attrs = {
        "NetworkSettings": {
            "Networks": {
                "custom": {"IPAddress": "172.18.0.5"},
                "bridge": {"IPAddress": "172.17.0.2"},
            }
        }
    }
    assert ContainerService.get_internal_network_ip(net_container, "custom") == "172.18.0.5"
    assert ContainerService.get_internal_network_ip(net_container, "missing") == "172.18.0.5"

    net_container.attrs = {"NetworkSettings": {"Networks": {"bridge": {"IPAddress": ""}}}}
    with pytest.raises(RuntimeError, match="no assigned IP address"):
        ContainerService.get_internal_network_ip(net_container)

    with (
        pytest.raises(ValueError, match="Must set at least check"),
        service.run("postgres:latest", 5432, "invalid_args"),
    ):
        pass

    no_port_container = MagicMock(status="running", ports={})
    mock_client.containers.run.return_value = no_port_container
    with (
        pytest.raises(ValueError, match="failed to create container"),
        service.run("postgres:latest", 5432, "no_ports", check=lambda _s: True),
    ):
        pass

    existing_container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35432"}]})
    mock_client.containers.list.return_value = [existing_container]
    with service.run(
        "postgres:latest",
        5432,
        "existing_svc",
        platform="linux/amd64",
        extra_ports={8080: None},
        exec_after_start=["echo", "ok"],
        transient=True,
        check=lambda _s: True,
    ) as svc_handle:
        assert svc_handle.port == 35432
    existing_container.exec_run.assert_called_once_with(["echo", "ok"])
    existing_container.kill.assert_called_once_with()
    existing_container.remove.assert_called_once_with(force=True)
    existing_container.stop.assert_not_called()

    resp_404 = MagicMock(status_code=404)
    existing_container.kill.side_effect = APIError("gone", response=resp_404)
    with service.run("postgres:latest", 5432, "transient_404", transient=True, check=lambda _s: True):
        pass

    resp_500 = MagicMock(status_code=500)
    existing_container.kill.side_effect = APIError("boom", response=resp_500)
    with (
        pytest.raises(APIError),
        service.run("postgres:latest", 5432, "transient_500", transient=True, check=lambda _s: True),
    ):
        pass

    mock_client.containers.list.return_value = [existing_container, existing_container]
    with pytest.raises(ValueError, match="More than one running container"):
        service._get_container("dup")


def test_service_helpers_and_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _ensure_image, _resolve_binding, _wait_for_readiness, and stop helpers."""
    monkeypatch.setattr("pytest_databases._service.time.sleep", lambda _s: None)
    mock_client = MagicMock()
    mock_client.images.get.side_effect = ImageNotFound("missing")
    mock_client.images.pull.side_effect = [APIError("transient"), MagicMock()]
    _ensure_image(mock_client, "postgres:16", "linux/amd64")
    assert mock_client.images.pull.call_count == 2
    mock_client.images.pull.assert_called_with("postgres", tag="16", platform="linux/amd64")

    mock_client.images.pull.reset_mock()
    mock_client.images.pull.side_effect = None
    _ensure_image(mock_client, "localhost:5000/org/repo")
    mock_client.images.pull.assert_called_once_with("localhost:5000/org/repo", tag=None)

    mock_client.images.pull.reset_mock()
    _ensure_image(mock_client, "localhost:5000/org/repo:1.2")
    mock_client.images.pull.assert_called_once_with("localhost:5000/org/repo", tag="1.2")

    mock_client.images.pull.reset_mock()
    _ensure_image(mock_client, "postgres@sha256:abcdef123456")
    mock_client.images.pull.assert_called_once_with("postgres@sha256:abcdef123456", tag=None)

    mock_client.images.pull.side_effect = ImageNotFound("still missing")
    with pytest.raises(ImageNotFound):
        _ensure_image(mock_client, "postgres:16", None)

    c_ports = MagicMock(ports={"5432/udp": [{"HostPort": "45432"}]})
    assert _resolve_binding(c_ports, 5432, "both") == 45432
    with pytest.raises(ValueError, match="Invalid protocol"):
        _resolve_binding(c_ports, 5432, "sctp")
    with pytest.raises(RuntimeError, match="not found in exposed ports"):
        _resolve_binding(c_ports, 9999, "tcp")

    dead_c = MagicMock(status="exited")
    dead_c.reload.side_effect = DockerException("reload err")
    _check_container_alive(dead_c, "svc")
    dead_c.reload.side_effect = None
    dead_c.logs.side_effect = DockerException("log err")
    with pytest.raises(RuntimeError, match="log err"):
        _check_container_alive(dead_c, "svc")

    ready_c = MagicMock(status="running")
    ready_c.logs.return_value = b"server ready"
    svc_obj = ServiceContainer(container=ready_c, host="127.0.0.1", port=5432)
    _wait_for_readiness(svc_obj, "svc", "server ready", lambda _s: True, timeout=1, pause=0.01)

    ready_c.logs.return_value = b"starting..."
    ticks = iter([0.0, 0.2, 2.0])
    monkeypatch.setattr("pytest_databases._service.time.time", lambda: next(ticks))
    with pytest.raises(ValueError, match="failed to come online"):
        _wait_for_readiness(svc_obj, "svc", "server ready", None, timeout=1, pause=0.01)

    ticks2 = iter([0.0, 0.2, 2.0])
    monkeypatch.setattr("pytest_databases._service.time.time", lambda: next(ticks2))
    with pytest.raises(ValueError, match="failed to come online"):
        _wait_for_readiness(svc_obj, "svc", None, lambda _s: False, timeout=1, pause=0.01)

    c_stopped = MagicMock(status="stopped")
    _stop_single_container(c_stopped)
    c_stopped.remove.assert_called_once()
    c_paused = MagicMock(status="paused")
    with pytest.raises(RuntimeError, match="Cannot handle container in state paused"):
        _stop_single_container(c_paused)

    resp_404 = MagicMock(status_code=404)
    c_err = MagicMock(status="running")
    c_err.kill.side_effect = APIError("gone", response=resp_404)
    mock_client.containers.list.return_value = [c_err]
    stop_owned_containers(mock_client, "owner1")
    stop_all_containers(mock_client)


def test_service_session_fixtures_and_atexit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify session runtime/client/service fixtures and atexit/sessionfinish cleanup."""
    mock_client = MagicMock()
    runtime_cfg = ContainerRuntimeConfig(RuntimeType.DOCKER, "unix:///var/run/docker.sock", "test")
    monkeypatch.setattr("pytest_databases._service.resolve_container_runtime", lambda *_a, **_kw: runtime_cfg)
    monkeypatch.setattr(ContainerRuntimeConfig, "create_client", lambda _self: mock_client)
    assert get_docker_host() == "unix:///var/run/docker.sock"
    assert get_docker_client() is mock_client

    req = MagicMock()
    req.config.stash = {}
    req.config.getoption.return_value = None
    req.config.getini.return_value = None
    req.session.config.rootpath = tmp_path
    req.session.config.getoption.return_value = False
    req.session.config._tmp_path_factory.getbasetemp.return_value = tmp_path
    del req.session.config.workerinput
    rt = unwrap_fixture(container_runtime)(req)
    assert rt is runtime_cfg
    client_gen = unwrap_fixture(container_client)(rt)
    assert next(client_gen) is mock_client
    with pytest.raises(StopIteration):
        next(client_gen)
    dclient_gen = unwrap_fixture(docker_client)(mock_client)
    assert next(dclient_gen) is mock_client

    tpf = MagicMock()
    tpf.getbasetemp.return_value = tmp_path / "gw0"
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    assert _get_base_tmp_path(tpf) == tmp_path
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)

    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    svc_gen = unwrap_fixture(container_service)(mock_client, rt, tpf, req)
    svc_inst = next(svc_gen)
    dsvc_gen = unwrap_fixture(docker_service)(svc_inst)
    assert next(dsvc_gen) is svc_inst
    with pytest.raises(StopIteration):
        next(svc_gen)

    ctrl = tmp_path / "gw0" / "ctrl"
    ctrl.parent.mkdir(parents=True, exist_ok=True)
    ctrl.write_text("owner1", encoding="utf-8")
    req.session.config.stash = {_RUNTIME_STASH_KEY: runtime_cfg}
    hook_gen = pytest_sessionfinish(req.session, 0)
    next(hook_gen)
    with pytest.raises(StopIteration):
        hook_gen.send(None)

    def _bad_resolve(*_a: object, **_kw: object) -> None:
        msg = "no runtime"
        raise RuntimeResolutionError(msg)

    req.session.config.stash = {}
    monkeypatch.setattr("pytest_databases._service.resolve_container_runtime", _bad_resolve)
    with pytest.warns(RuntimeWarning, match="could not clean up session containers"):
        _cleanup_session_containers(req.session, ctrl)

    registered_fns: list[Any] = []
    monkeypatch.setattr("pytest_databases._service.atexit.register", registered_fns.append)
    _REGISTERED_ATEXIT_RUNS.discard(("atexit_owner", "run_1"))
    _COMPLETED_SESSION_RUNS.discard(("atexit_owner", "run_1"))
    _register_atexit_cleanup("atexit_owner", "run_1", runtime_cfg, req.session.config)
    _register_atexit_cleanup("atexit_owner", "run_1", runtime_cfg, req.session.config)
    assert len(registered_fns) == 1
    registered_fns[0]()


def test_exec_after_start_runs_once_across_xdist_workers_and_checks_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify exec_after_start runs once per container across xdist workers and rejects non-zero exit status."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    shared_container = MagicMock(id="abcdef0123456789", status="running", ports={"5432/tcp": [{"HostPort": "35432"}]})
    shared_container.exec_run.return_value = (0, b"bootstrapped")
    mock_client = MagicMock()
    mock_client.containers.list.return_value = [shared_container]

    shared_base = tmp_path / "xdist_shared"
    shared_base.mkdir()
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    worker_0 = make_service(shared_base, mock_client)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    worker_1 = make_service(shared_base, mock_client)
    mock_client.containers.list.return_value = [shared_container]

    with worker_0.run(
        "postgres:latest",
        5432,
        "pg_shared",
        exec_after_start=["sh", "-c", "init.sh"],
        check=lambda _s: True,
    ):
        pass
    with worker_1.run(
        "postgres:latest",
        5432,
        "pg_shared",
        exec_after_start=["sh", "-c", "init.sh"],
        check=lambda _s: True,
    ):
        pass

    shared_container.exec_run.assert_called_once_with(["sh", "-c", "init.sh"])

    failing_container = MagicMock(id="fail000011112222", status="running", ports={"5432/tcp": [{"HostPort": "35433"}]})
    failing_container.exec_run.return_value = (2, b"permission denied")
    mock_client.containers.list.return_value = [failing_container]
    with (
        pytest.raises(RuntimeError, match="exec_after_start failed with exit code 2: permission denied"),
        worker_0.run(
            "postgres:latest",
            5432,
            "pg_fail",
            exec_after_start=["sh", "-c", "fail.sh"],
            check=lambda _s: True,
        ),
    ):
        pass


def test_copy_to_container_and_service_container_helpers(tmp_path: Path) -> None:
    """Verify copy_to_container, mkdir retry on NotFound, uid/gid/mode overrides, and exec_command."""
    script = tmp_path / "collect.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

    uploaded: list[tuple[str, bytes]] = []
    mock_container = MagicMock()
    calls = 0

    def _put_archive(dest: str, data: bytes) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            missing_msg = "missing"
            raise NotFound(missing_msg)
        uploaded.append((dest, data))
        return True

    mock_container.put_archive.side_effect = _put_archive
    mock_container.exec_run.side_effect = [
        (0, b""),
        (0, iter([b"line1\n", b"line2\n"])),
        (0, b""),
    ]

    svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=5432)
    svc.copy_to(script, "/opt/scripts", arcname="sub/run.sh", mode=0o750, uid=1000, gid=1000)

    mock_container.exec_run.assert_called_once_with(["mkdir", "-p", "--", "/opt/scripts"])
    assert len(uploaded) == 1
    assert uploaded[0][0] == "/opt/scripts"
    with tarfile.open(fileobj=io.BytesIO(uploaded[0][1]), mode="r:*") as tar:
        member = tar.getmember("sub/run.sh")
        assert member.mode & 0o777 == 0o750
        assert member.uid == 1000
        assert member.gid == 1000
        assert member.uname == ""
        assert member.gname == ""
        extracted = tar.extractfile(member)
        assert extracted is not None
        assert extracted.read() == b"#!/bin/sh\necho ok\n"

    exit_code, output = svc.exec_command(
        ["/opt/scripts/sub/run.sh"],
        user="postgres",
        workdir="/opt/work",
        env={"A": "1"},
    )
    assert exit_code == 0
    assert output == b"line1\nline2\n"
    assert mock_container.exec_run.call_args.kwargs == {
        "user": "postgres",
        "workdir": "/opt/work",
        "environment": {"A": "1"},
    }
    assert exec_container_command(mock_container, "true") == (0, b"")


@pytest.mark.parametrize(
    ("bad_arcname", "expected_match"),
    [
        ("", "non-empty relative path"),
        ("/etc/passwd", "non-empty relative path"),
        ("../escape.sh", "parent traversal"),
        ("nested/../../escape.sh", "parent traversal"),
    ],
)
def test_copy_to_container_validation_and_error_branches(
    tmp_path: Path,
    bad_arcname: str,
    expected_match: str,
) -> None:
    """Verify copy_to_container rejects invalid paths, missing sources, mkdir failures, and rejected uploads."""
    src = tmp_path / "data.txt"
    src.write_text("payload", encoding="utf-8")
    mock_container = MagicMock()

    with pytest.raises(ValueError, match=expected_match):
        copy_to_container(mock_container, src, "/opt/work", arcname=bad_arcname)

    with pytest.raises(FileNotFoundError, match="does not exist"):
        copy_to_container(mock_container, tmp_path / "missing.txt", "/opt/work")

    with pytest.raises(ValueError, match="destination_dir"):
        copy_to_container(mock_container, src, "   ")

    mock_container.put_archive.return_value = False
    with pytest.raises(RuntimeError, match="rejected archive upload"):
        copy_to_container(mock_container, src, "/opt/work")

    mock_container.put_archive.side_effect = NotFound("missing")
    mock_container.exec_run.return_value = (1, b"read-only fs")
    with pytest.raises(RuntimeError, match="Failed to create container directory"):
        copy_to_container(mock_container, src, "/ro/dir")


def _build_test_tar(entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for info, data in entries:
            if data is not None:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.addfile(info)
    return buf.getvalue()


def test_copy_from_container_extracts_trees_and_strips_components(tmp_path: Path) -> None:
    """Verify copy_from_container extracts files, nested directories, safe relative symlinks, and strip_components."""
    dir_info = tarfile.TarInfo(name="results/")
    dir_info.type = tarfile.DIRTYPE
    file_info = tarfile.TarInfo(name="results/summary.json")
    file_info.mode = 0o640
    sub_info = tarfile.TarInfo(name="results/sub/run.sh")
    sub_info.mode = 0o755
    sym_info = tarfile.TarInfo(name="results/latest.json")
    sym_info.type = tarfile.SYMTYPE
    sym_info.linkname = "summary.json"
    archive = _build_test_tar([
        (dir_info, None),
        (file_info, b'{"ok":true}'),
        (sub_info, b"#!/bin/sh\n"),
        (sym_info, None),
    ])

    mock_container = MagicMock()
    mock_container.get_archive.return_value = (iter([archive]), {})
    svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=5432)

    kept_dest = svc.copy_from("/opt/results", tmp_path / "kept", strip_components=False)
    assert (kept_dest / "results" / "summary.json").read_text(encoding="utf-8") == '{"ok":true}'
    assert (kept_dest / "results" / "latest.json").is_symlink()

    mock_container.get_archive.return_value = (iter([archive]), {})
    stripped_dest = copy_from_container(mock_container, "/opt/results", tmp_path / "stripped", strip_components=True)
    assert (stripped_dest / "summary.json").read_text(encoding="utf-8") == '{"ok":true}'
    assert ((stripped_dest / "sub" / "run.sh").stat().st_mode & 0o111) != 0


@pytest.mark.parametrize(
    ("member_name", "member_type", "linkname", "expected_match"),
    [
        ("../outside.txt", tarfile.REGTYPE, "", "traversal"),
        ("/etc/shadow", tarfile.REGTYPE, "", "absolute"),
        ("dir/../../escape.txt", tarfile.REGTYPE, "", "traversal"),
        ("safe/link", tarfile.SYMTYPE, "/etc/passwd", "absolute link target"),
        ("safe/link", tarfile.SYMTYPE, "../../outside.txt", "escaping destination"),
        ("safe/fifo", tarfile.FIFOTYPE, "", "Unsupported special archive entry"),
    ],
)
def test_copy_from_container_rejects_unsafe_members(
    tmp_path: Path,
    member_name: str,
    member_type: bytes,
    linkname: str,
    expected_match: str,
) -> None:
    """Verify copy_from_container rejects traversal paths, escaping links, and special archive entries."""
    info = tarfile.TarInfo(name=member_name)
    info.type = member_type
    info.linkname = linkname
    payload = b"bad" if member_type == tarfile.REGTYPE else None
    mock_container = MagicMock()
    mock_container.get_archive.return_value = ([_build_test_tar([(info, payload)])], {})

    with pytest.raises(ValueError, match=expected_match):
        copy_from_container(mock_container, "/opt/out", tmp_path / "extract")


def _start_loopback_http_server(
    responses: list[tuple[int, dict[str, str], bytes]],
    *,
    ssl_context: ssl.SSLContext | None = None,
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
    if ssl_context is not None:
        server.socket = ssl_context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, recorded


def _create_self_signed_tls_context(tmp_path: Path) -> ssl.SSLContext:
    cert_path = tmp_path / "cert.pem"
    key_path = tmp_path / "key.pem"
    openssl_bin = shutil.which("openssl")
    assert openssl_bin is not None
    subprocess.run(
        [
            openssl_bin,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return server_ctx


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_s3_ensure_bucket_status_retry_and_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify create_s3_bucket retries HTTP 503 responses and raises RuntimeError on unexpected status."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setattr("pytest_databases.helpers.time.sleep", lambda _s: None)
    server, recorded = _start_loopback_http_server([
        (503, {}, b""),
        (200, {}, b""),
        (500, {}, b""),
    ])
    try:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        assert (
            create_s3_bucket(
                endpoint,
                "mybucket",
                access_key="ak",
                secret_key="sk",
            )
            is True
        )
        assert len(recorded) == 2

        with pytest.raises(RuntimeError, match="HTTP 500"):
            create_s3_bucket(
                endpoint,
                "mybucket",
                access_key="ak",
                secret_key="sk",
            )
    finally:
        server.shutdown()
        server.server_close()


def test_send_http_request_bypasses_proxies_and_preserves_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify send_http_request ignores ambient proxies, captures error headers, and preserves Request instances."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    server, recorded = _start_loopback_http_server([
        (200, {"X-Probe": "ok"}, b"ready"),
        (409, {"x-ms-error-code": "ContainerAlreadyExists"}, b"<Error/>"),
    ])
    try:
        port = server.server_address[1]
        status, headers, body = send_http_request(f"http://127.0.0.1:{port}/ping")
        assert status == 200
        assert {k.lower(): v for k, v in headers.items()}["x-probe"] == "ok"
        assert body == b"ready"

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/c1?restype=container",
            method="PUT",
            headers={"Content-Length": "0"},
        )
        err_status, err_headers, err_body = send_http_request(req)
        assert err_status == 409
        assert {k.lower(): v for k, v in err_headers.items()}["x-ms-error-code"] == "ContainerAlreadyExists"
        assert err_body == b"<Error/>"
        lower_headers = {k.lower(): v for k, v in recorded[1][2].items()}
        assert lower_headers.get("content-length") == "0"
        assert "content-type" not in lower_headers
    finally:
        server.shutdown()
        server.server_close()


def test_http_request_custom_ssl_context_bypasses_https_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify http_request honors ssl_context over HTTPS while ignoring HTTPS_PROXY."""
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    server_ctx = _create_self_signed_tls_context(tmp_path)
    server, _recorded = _start_loopback_http_server([(200, {}, b"tls-ok")], ssl_context=server_ctx)
    client_ctx = ssl.create_default_context()
    client_ctx.check_hostname = False
    client_ctx.verify_mode = ssl.CERT_NONE
    try:
        port = server.server_address[1]
        status, body = http_request(f"https://127.0.0.1:{port}/health", ssl_context=client_ctx)
        assert (status, body) == (200, b"tls-ok")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("raw_url", "wrap_request", "override_ftp", "kwargs"),
    [
        ("ftp://example.com/resource", False, False, {}),
        ("http://127.0.0.1:9/p", True, False, {"headers": {"X": "1"}}),
        ("http://127.0.0.1:9/p", True, False, {"data": b"payload"}),
        ("http://127.0.0.1:9/p", True, True, {}),
    ],
)
def test_send_http_request_validation_errors(
    raw_url: str, wrap_request: bool, override_ftp: bool, kwargs: dict[str, Any]
) -> None:
    """Verify send_http_request rejects non-HTTP schemes and Request + override kwargs."""
    if wrap_request:
        req = urllib.request.Request("http://127.0.0.1:9/p")
        if override_ftp:
            req.full_url = "ftp://example.com/resource"
        target: str | urllib.request.Request = req
    else:
        target = raw_url
    with pytest.raises(ValueError):
        send_http_request(target, **kwargs)


def test_send_http_request_propagates_transport_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify connection failures propagate from send_http_request without being swallowed."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    closed_port = _unused_loopback_port()
    with pytest.raises((urllib.error.URLError, OSError)):
        send_http_request(f"http://127.0.0.1:{closed_port}/ping", timeout=1.0)


@pytest.mark.parametrize("first_module", ["pytest_databases", "pytest_databases.helpers"])
def test_public_http_and_s3_exports_acyclic(first_module: str) -> None:
    """Verify send_http_request and create_s3_bucket export identically without circular imports."""
    assert create_s3_bucket is helpers_mod.create_s3_bucket
    assert send_http_request is helpers_mod.send_http_request
    assert "create_s3_bucket" in helpers_mod.__all__
    assert "send_http_request" in helpers_mod.__all__

    script = (
        f"import {first_module}, pytest_databases, pytest_databases.helpers; "
        "assert pytest_databases.create_s3_bucket is pytest_databases.helpers.create_s3_bucket; "
        "assert pytest_databases.send_http_request is pytest_databases.helpers.send_http_request"
    )
    proc = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(
    ("headers", "raw_stream", "expected"),
    [
        (
            {"Transfer-Encoding": "chunked"},
            b"5\r\nhello\r\n6;ext=1\r\n world\r\n0\r\nX-Trailer: 1\r\n\r\n",
            b"hello world",
        ),
        ({"Content-Length": "4"}, b"ping", b"ping"),
        ({}, b"ignored", b""),
    ],
)
def test_read_http_handler_body_chunked_and_content_length(
    headers: dict[str, str],
    raw_stream: bytes,
    expected: bytes,
) -> None:
    """Verify read_http_handler_body decodes chunked streams and Content-Length headers accurately."""
    assert helpers_mod.read_http_handler_body(headers, io.BytesIO(raw_stream)) == expected


@pytest.mark.parametrize(
    ("headers", "raw_stream"),
    [
        ({"Content-Length": "-1"}, b""),
        ({"Content-Length": "abc"}, b""),
        ({"Transfer-Encoding": "chunked"}, b"5\r\nhi"),
    ],
)
def test_read_http_handler_body_rejects_malformed_framing(headers: dict[str, str], raw_stream: bytes) -> None:
    """Verify read_http_handler_body raises ValueError on negative/invalid lengths or truncated chunks."""
    with pytest.raises(ValueError):
        helpers_mod.read_http_handler_body(headers, io.BytesIO(raw_stream))


def test_compute_fingerprint_long_inline_sql_without_enametoolong() -> None:
    """Verify compute_fingerprint hashes >255-byte inline SQL strings without raising ENAMETOOLONG."""
    long_sql = "CREATE TABLE big_schema (" + ", ".join(f"col_{i} integer" for i in range(60)) + ");"
    assert len(long_sql) > 500
    digest = helpers_mod.compute_fingerprint(long_sql, " null\x00byte ")
    assert len(digest) == 12


def test_exec_after_start_runs_distinct_commands_on_shared_container(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _run_exec_after_start hashes commands so distinct commands on one container both execute."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    client = MagicMock()
    service = make_service(tmp_path, client)
    container = MagicMock()
    container.id = "shared0123456789"
    container.exec_run.return_value = MagicMock(exit_code=0, output=b"ok")

    service._run_exec_after_start(container, "svc", ["echo", "first"], transient=False)
    service._run_exec_after_start(container, "svc", ["echo", "first"], transient=False)
    service._run_exec_after_start(container, "svc", ["echo", "second"], transient=False)
    assert container.exec_run.call_count == 2


def test_stop_single_container_exited_and_running_remove() -> None:
    """Verify _stop_single_container removes exited containers and cleans up running containers after kill."""
    exited = MagicMock(status="exited")
    _stop_single_container(exited)
    exited.remove.assert_called_once_with(force=True)

    running = MagicMock(status="running")
    running.remove.side_effect = NotFound("auto-removed")
    _stop_single_container(running)
    running.kill.assert_called_once_with()
    running.remove.assert_called_once_with(force=True)


def test_run_container_port_allocated_orphan_and_mixed_ports(tmp_path: Path) -> None:
    """Verify port-allocated retry, orphan cleanup on pinned/final failures, and no retry on mixed ports."""
    mock_client = MagicMock()
    mock_container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "33100"}]})
    orphan = MagicMock(status="created")
    mock_client.containers.get.return_value = orphan
    mock_client.containers.run.side_effect = [
        APIError("Bind for 0.0.0.0:33100 failed: port is already allocated"),
        mock_container,
    ]
    service = make_service(tmp_path, mock_client)
    with service.run("postgres:latest", 5432, "alloc_retry", check=lambda _s: True) as svc:
        assert svc.port == 33100
    assert mock_client.containers.run.call_count == 2
    orphan.remove.assert_called_once_with(force=True)

    mock_client.containers.run.reset_mock()
    orphan.remove.reset_mock()
    mock_client.containers.run.side_effect = APIError("port is already allocated")
    with (
        pytest.raises(APIError),
        service.run("postgres:latest", 5432, "mixed_ports", extra_ports={8080: 18080}, check=lambda _s: True),
    ):
        pass
    assert mock_client.containers.run.call_count == 1
    orphan.remove.assert_called_once_with(force=True)


def test_transient_run_cleans_up_container_on_pre_yield_failure(tmp_path: Path) -> None:
    """Verify transient=True containers are stopped and removed if readiness or exec_after_start fails."""
    mock_client = MagicMock()
    failing = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "33200"}]})
    failing.exec_run.return_value = (1, iter([b"streamed ", b"failure"]))
    mock_client.containers.run.return_value = failing
    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(RuntimeError, match="streamed failure"),
        service.run(
            "postgres:latest",
            5432,
            "transient_fail",
            transient=True,
            exec_after_start=["sh", "-c", "exit 1"],
            check=lambda _s: True,
        ),
    ):
        pass

    failing.kill.assert_called_once_with()
    failing.stop.assert_not_called()
    failing.remove.assert_called_once_with(force=True)


def test_readiness_edge_cases_empty_log_late_check_and_none_attrs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify empty wait_for_log rejection, at-least-once check after timeout, None-safe attrs, and xdist transient."""
    mock_client = MagicMock()
    service = make_service(tmp_path, mock_client)
    with (
        pytest.raises(ValueError, match="wait_for_log must not be empty"),
        service.run("postgres:latest", 5432, "empty_log", wait_for_log=""),
    ):
        pass

    ready_c = MagicMock(status="running")
    ready_c.logs.side_effect = [b"booting", b"ready"]
    svc = ServiceContainer(container=ready_c, host="127.0.0.1", port=5432)
    ticks = iter([0.0, 0.5, 5.0])
    checks: list[int] = []

    def _record_check(_s: ServiceContainer) -> bool:
        checks.append(1)
        return True

    with monkeypatch.context() as scoped:
        scoped.setattr("pytest_databases._service.time.time", lambda: next(ticks))
        scoped.setattr("pytest_databases._service.time.sleep", lambda _s: None)
        _wait_for_readiness(svc, "svc", "ready", _record_check, timeout=1, pause=0.01)
    assert checks == [1]

    none_attrs_c = MagicMock(status="running", name="c_none")
    none_attrs_c.attrs = {"State": None, "Config": None, "NetworkSettings": None}
    with pytest.raises(RuntimeError, match="image '<unknown>' defines no HEALTHCHECK"):
        wait_for_container_health(none_attrs_c, "svc", timeout=1, pause=0.01)

    svc_none = ServiceContainer(container=none_attrs_c, host="127.0.0.1", port=5432)
    with pytest.raises(RuntimeError, match="no network settings"):
        svc_none.internal_ip()

    none_attrs_c.attrs = {"NetworkSettings": {"Networks": {"net1": {"IPAddress": "10.0.0.9"}}}}
    assert svc_none.internal_ip("net1") == "10.0.0.9"

    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    xdist_svc = make_service(tmp_path, mock_client)
    c_trans = MagicMock(id="trans1234567890")
    c_trans.exec_run.return_value = (0, b"ok")
    xdist_svc._run_exec_after_start(c_trans, "svc", ["echo", "hi"], transient=False)
    xdist_svc._run_exec_after_start(c_trans, "svc", ["echo", "hi"], transient=True)
    assert c_trans.exec_run.call_count == 2


def test_copy_from_container_hardlink_with_strip_components(tmp_path: Path) -> None:
    """Verify copy_from_container strips leading segment on hardlinks when strip_components=True."""
    orig = tarfile.TarInfo(name="bundle/data.txt")
    link = tarfile.TarInfo(name="bundle/copy.txt")
    link.type = tarfile.LNKTYPE
    link.linkname = "bundle/data.txt"
    archive = _build_test_tar([(orig, b"payload"), (link, None)])

    mock_container = MagicMock()
    mock_container.get_archive.return_value = ([archive], {})
    dest = copy_from_container(mock_container, "/bundle", tmp_path / "out", strip_components=True)
    assert (dest / "data.txt").read_bytes() == b"payload"
    assert (dest / "copy.txt").read_bytes() == b"payload"


def test_http_uppercase_scheme_and_s3_clamped_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify send_http_request accepts uppercase HTTP scheme and create_s3_bucket clamps retry sleep."""
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    server, _ = _start_loopback_http_server([(200, {}, b"ok"), (503, {}, b""), (200, {}, b"")])
    try:
        port = server.server_address[1]
        status, _, body = send_http_request(f"HTTP://127.0.0.1:{port}/upper")
        assert (status, body) == (200, b"ok")

        sleeps: list[float] = []
        monkeypatch.setattr("pytest_databases.helpers.time.sleep", sleeps.append)
        ticks = iter([100.0, 100.95, 100.98])
        monkeypatch.setattr("pytest_databases.helpers.time.monotonic", lambda: next(ticks))
        assert (
            create_s3_bucket(f"http://127.0.0.1:{port}", "bkt", access_key="ak", secret_key="sk", timeout=1.0) is True
        )
        assert len(sleeps) == 1
        assert sleeps[0] == pytest.approx(0.05)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("status", ["created", "exited", "dead", "stopped"])
def test_run_container_409_recovers_non_running_orphan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    """Verify HTTP 409 removes non-running orphan containers once even when host_port is pinned."""
    sleeps: list[float] = []
    monkeypatch.setattr("pytest_databases._service.time.sleep", sleeps.append)
    mock_client = MagicMock()
    orphan = MagicMock(status=status)
    healthy = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "15432"}]})
    conflict = APIError("Conflict", response=MagicMock(status_code=409))
    mock_client.containers.get.return_value = orphan
    mock_client.containers.run.side_effect = [conflict, healthy]
    service = make_service(tmp_path, mock_client)

    with service.run("postgres:latest", 5432, "orphan_409", host_port=15432, check=lambda _s: True) as svc:
        assert svc.port == 15432

    mock_client.containers.get.assert_called_once_with(service.container_name("pytest_databases_orphan_409"))
    orphan.remove.assert_called_once_with(force=True)
    assert mock_client.containers.run.call_count == 2
    assert sleeps == [0.05]


def test_run_container_409_auto_removed_orphan_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify HTTP 409 retries once when the orphan finishes auto-removing before containers.get."""
    sleeps: list[float] = []
    monkeypatch.setattr("pytest_databases._service.time.sleep", sleeps.append)
    mock_client = MagicMock()
    healthy = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "33500"}]})
    conflict = APIError("Conflict", response=MagicMock(status_code=409))
    mock_client.containers.get.side_effect = NotFound("gone")
    mock_client.containers.run.side_effect = [conflict, healthy]
    service = make_service(tmp_path, mock_client)

    with service.run("postgres:latest", 5432, "auto_removed", check=lambda _s: True) as svc:
        assert svc.port == 33500

    assert mock_client.containers.run.call_count == 2
    assert sleeps == [0.05]


@pytest.mark.parametrize("status", ["running", "restarting", "paused", None])
def test_run_container_409_protects_live_or_unknown_containers(
    tmp_path: Path,
    status: str | None,
) -> None:
    """Verify HTTP 409 never removes running, restarting, paused, or unknown-status containers."""
    mock_client = MagicMock()
    live = MagicMock(status=status)
    conflict = APIError("Conflict", response=MagicMock(status_code=409))
    mock_client.containers.get.return_value = live
    mock_client.containers.run.side_effect = conflict
    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(APIError),
        service.run("postgres:latest", 5432, "live_409", check=lambda _s: True),
    ):
        pass

    live.remove.assert_not_called()
    assert mock_client.containers.run.call_count == 1


def test_run_container_409_caps_recovery_and_preserves_port_retry_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify 409 recovery triggers at most once and does not consume dynamic port retries."""
    monkeypatch.setattr("pytest_databases._service.time.sleep", lambda _s: None)
    mock_client = MagicMock()
    orphan = MagicMock(status="exited")
    conflict = APIError("Conflict", response=MagicMock(status_code=409))
    mock_client.containers.get.return_value = orphan
    mock_client.containers.run.side_effect = [conflict, conflict]
    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(APIError),
        service.run("postgres:latest", 5432, "repeat_409", check=lambda _s: True),
    ):
        pass
    assert mock_client.containers.run.call_count == 2
    orphan.remove.assert_called_once_with(force=True)

    mock_client.containers.run.reset_mock()
    orphan.remove.reset_mock()
    port_err = APIError("bind: address already in use")
    healthy = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "33510"}]})
    mock_client.containers.run.side_effect = [conflict, port_err, port_err, healthy]
    with service.run("postgres:latest", 5432, "orphan_then_ports", check=lambda _s: True) as svc:
        assert svc.port == 33510
    assert mock_client.containers.run.call_count == 4


def test_non_xdist_per_service_filelock_serializes_threads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify non-xdist ContainerService.run serializes concurrent callers with per-service FileLock."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    mock_client = MagicMock()
    state: dict[str, Any] = {"containers": []}
    entered_run = threading.Event()
    observed_lock_held = threading.Event()
    allow_finish = threading.Event()
    created = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35500"}]})

    def _list_containers(**_kwargs: Any) -> list[Any]:
        return list(state["containers"])

    def _run_container(*_args: Any, **_kwargs: Any) -> Any:
        entered_run.set()
        assert allow_finish.wait(timeout=5)
        state["containers"] = [created]
        return created

    mock_client.containers.list.side_effect = _list_containers
    mock_client.containers.run.side_effect = _run_container
    service = make_service(tmp_path, mock_client)
    assert service._is_xdist is False

    lock_path = _session_lock_dir(service.owner_id) / "pytest_databases_shared_lock_svc.lock"

    def _first() -> Any:
        with service.run("postgres:latest", 5432, "shared_lock_svc", check=lambda _s: True) as svc:
            return svc.container

    def _second() -> Any:
        assert entered_run.wait(timeout=5)
        probe = filelock.FileLock(lock_path)
        with pytest.raises(filelock.Timeout):
            probe.acquire(timeout=0)
        observed_lock_held.set()
        with service.run("postgres:latest", 5432, "shared_lock_svc", check=lambda _s: True) as svc:
            return svc.container

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(_first)
        second_future = executor.submit(_second)
        assert observed_lock_held.wait(timeout=5)
        allow_finish.set()
        results = [first_future.result(timeout=5), second_future.result(timeout=5)]

    assert results == [created, created]
    assert mock_client.containers.run.call_count == 1
    assert lock_path.exists()


def test_distinct_services_nest_without_deadlock_in_non_xdist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify nesting ContainerService.run across distinct service names uses separate lock files."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    mock_client = MagicMock()
    container_a = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35601"}]})
    container_b = MagicMock(status="running", ports={"6379/tcp": [{"HostPort": "35602"}]})
    mock_client.containers.run.side_effect = [container_a, container_b]
    service = make_service(tmp_path, mock_client)

    with (
        service.run("postgres:latest", 5432, "svc_a", check=lambda _s: True) as svc_a,
        service.run("redis:latest", 6379, "svc_b", check=lambda _s: True) as svc_b,
    ):
        assert svc_a.port == 35601
        assert svc_b.port == 35602

    lock_dir = _session_lock_dir(service.owner_id)
    assert (lock_dir / "pytest_databases_svc_a.lock").exists()
    assert (lock_dir / "pytest_databases_svc_b.lock").exists()


@pytest.mark.parametrize("with_session", [False, True])
def test_lock_dir_uses_session_lock_dir_only_with_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    with_session: bool,
) -> None:
    """Verify _lock_dir uses _session_lock_dir when session is set and tmp_path when session is None."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    mock_client = MagicMock()
    session = MagicMock() if with_session else None
    if session is not None:
        session.config.rootpath = tmp_path
        del session.config.workerinput
    service = ContainerService(
        client=mock_client,
        tmp_path=tmp_path,
        session=session,
        owner_id="lockdirowner",
    )

    expected = _session_lock_dir("lockdirowner") if with_session else tmp_path
    assert service._lock_dir() == expected


def test_non_xdist_sessions_sharing_owner_id_serialize_start_and_exec_after_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify distinct non-xdist sessions sharing owner_id serialize startup and run exec_after_start once."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    mock_client = MagicMock()
    state: dict[str, Any] = {"containers": []}
    entered_run = threading.Event()
    observed_lock_held = threading.Event()
    allow_finish = threading.Event()
    created = MagicMock(
        id="sharedsess123456",
        status="running",
        ports={"5432/tcp": [{"HostPort": "35510"}]},
    )
    created.exec_run.return_value = (0, b"ok")

    def _list_containers(**_kwargs: Any) -> list[Any]:
        return list(state["containers"])

    def _run_container(*_args: Any, **_kwargs: Any) -> Any:
        entered_run.set()
        assert allow_finish.wait(timeout=5)
        state["containers"] = [created]
        return created

    mock_client.containers.list.side_effect = _list_containers
    mock_client.containers.run.side_effect = _run_container

    tmp_a = tmp_path / "session_a"
    tmp_b = tmp_path / "session_b"
    tmp_a.mkdir()
    tmp_b.mkdir()
    service_a = make_service(tmp_a, mock_client)
    service_b = make_service(tmp_b, mock_client)
    assert service_a._is_xdist is False
    assert service_b._is_xdist is False

    lock_path = _session_lock_dir(service_a.owner_id) / "pytest_databases_cross_session_svc.lock"

    def _run_a() -> Any:
        with service_a.run(
            "postgres:latest",
            5432,
            "cross_session_svc",
            exec_after_start=["sh", "-c", "init.sh"],
            check=lambda _s: True,
        ) as svc:
            return svc.container

    def _run_b() -> Any:
        assert entered_run.wait(timeout=5)
        probe = filelock.FileLock(lock_path)
        with pytest.raises(filelock.Timeout):
            probe.acquire(timeout=0)
        observed_lock_held.set()
        with service_b.run(
            "postgres:latest",
            5432,
            "cross_session_svc",
            exec_after_start=["sh", "-c", "init.sh"],
            check=lambda _s: True,
        ) as svc:
            return svc.container

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        future_a = executor.submit(_run_a)
        future_b = executor.submit(_run_b)
        assert observed_lock_held.wait(timeout=5)
        allow_finish.set()
        results = [future_a.result(timeout=5), future_b.result(timeout=5)]

    assert results == [created, created]
    assert mock_client.containers.run.call_count == 1
    created.exec_run.assert_called_once_with(["sh", "-c", "init.sh"])


def test_non_xdist_exec_after_start_serializes_threads_under_filelock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify non-xdist _run_exec_after_start serializes concurrent callers under FileLock."""
    monkeypatch.setenv(SESSION_LOCK_DIR_ENV, str(tmp_path / "session_locks"))
    mock_client = MagicMock()
    service = make_service(tmp_path, mock_client)
    assert service._is_xdist is False
    container = MagicMock(id="concurrent123456")
    entered_exec = threading.Event()
    allow_finish = threading.Event()

    def _exec(_cmd: list[str]) -> tuple[int, bytes]:
        entered_exec.set()
        assert allow_finish.wait(timeout=5)
        return (0, b"ok")

    container.exec_run.side_effect = _exec

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            service._run_exec_after_start,
            container,
            "svc_concurrent",
            ["echo", "once"],
            transient=False,
        )
        assert entered_exec.wait(timeout=5)
        second = executor.submit(
            service._run_exec_after_start,
            container,
            "svc_concurrent",
            ["echo", "once"],
            transient=False,
        )
        allow_finish.set()
        first.result(timeout=5)
        second.result(timeout=5)

    container.exec_run.assert_called_once_with(["echo", "once"])


def test_wait_for_log_bounded_tail_polling_and_reused_scrolled_banner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify steady-state wait_for_log polls tail=200 and reused containers fall back once to full logs."""
    monkeypatch.setattr("pytest_databases._service.time.sleep", lambda _s: None)
    ready_c = MagicMock(status="running")
    ready_c.logs.side_effect = [b"booting", b"server ready"]
    svc_obj = ServiceContainer(container=ready_c, host="127.0.0.1", port=5432)
    _wait_for_readiness(svc_obj, "svc", "server ready", None, timeout=1, pause=0.01, reused=False)
    assert ready_c.logs.call_args_list == [call(tail=200), call(tail=200)]

    mock_client = MagicMock()
    reused_c = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35700"}]})
    runtime_tail = b"\n".join(f"runtime line {idx}".encode() for idx in range(200))
    full_logs = b"server ready\n" + b"\n".join(f"runtime line {idx}".encode() for idx in range(250))

    def _reused_logs(*, tail: int | None = None) -> bytes:
        if tail == 200:
            return runtime_tail
        return full_logs

    reused_c.logs.side_effect = _reused_logs
    service = make_service(tmp_path, mock_client)
    mock_client.containers.list.return_value = [reused_c]

    with service.run("postgres:latest", 5432, "reused_banner", wait_for_log="server ready") as svc:
        assert svc.port == 35700

    assert reused_c.logs.call_args_list == [call(tail=200), call()]


def test_wait_for_log_final_full_log_check_before_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify wait_for_log checks full logs once when reaching timeout before raising."""
    monkeypatch.setattr("pytest_databases._service.time.sleep", lambda _s: None)
    ticks = iter([0.0, 2.0])
    monkeypatch.setattr("pytest_databases._service.time.time", lambda: next(ticks))
    container = MagicMock(status="running")

    def _logs(*, tail: int | None = None) -> bytes:
        if tail == 200:
            return b"runtime noise"
        return b"server ready\nruntime noise"

    container.logs.side_effect = _logs
    svc = ServiceContainer(container=container, host="127.0.0.1", port=5432)

    _wait_for_readiness(svc, "svc", "server ready", None, timeout=1, pause=0.01, reused=False)
    assert container.logs.call_args_list == [call(tail=200), call()]


def test_readiness_timeout_raises_service_readiness_timeout_error_with_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify wait_for_log and check timeouts raise ServiceReadinessTimeoutError with tail logs or fallback."""
    monkeypatch.setattr("pytest_databases._service.time.sleep", lambda _s: None)
    log_c = MagicMock(status="running")
    log_c.logs.return_value = b"booting line 1\nbooting line 2"
    svc = ServiceContainer(container=log_c, host="127.0.0.1", port=5432)
    ticks = iter([0.0, 2.0])
    monkeypatch.setattr("pytest_databases._service.time.time", lambda: next(ticks))

    with pytest.raises(ServiceReadinessTimeoutError) as exc_info:
        _wait_for_readiness(svc, "svc", "server ready", None, timeout=1, pause=0.01)

    assert isinstance(exc_info.value, TimeoutError)
    assert isinstance(exc_info.value, ValueError)
    assert "failed to come online within 1s" in str(exc_info.value)
    assert "booting line 2" in str(exc_info.value)
    assert log_c.logs.call_args_list == [call(tail=200), call(), call(tail=50)]

    check_c = MagicMock(status="running")
    check_c.logs.side_effect = DockerException("socket closed")
    check_svc = ServiceContainer(container=check_c, host="127.0.0.1", port=5432)
    ticks2 = iter([0.0, 2.0])
    monkeypatch.setattr("pytest_databases._service.time.time", lambda: next(ticks2))

    with pytest.raises(ServiceReadinessTimeoutError) as check_exc_info:
        _wait_for_readiness(check_svc, "svc", None, lambda _s: False, timeout=1, pause=0.01)

    assert isinstance(check_exc_info.value, TimeoutError)
    assert isinstance(check_exc_info.value, ValueError)
    assert "socket closed" in str(check_exc_info.value)


def test_service_readiness_timeout_error_exports() -> None:
    """Verify ServiceReadinessTimeoutError is exported in package and _service __all__."""
    assert "ServiceReadinessTimeoutError" in pytest_databases.__all__
    assert "ServiceReadinessTimeoutError" in service_mod.__all__
    assert issubclass(pytest_databases.ServiceReadinessTimeoutError, TimeoutError)
    assert issubclass(pytest_databases.ServiceReadinessTimeoutError, ValueError)


@pytest.mark.parametrize("status_code", [404, 409])
def test_transient_teardown_tolerates_404_and_409_on_kill_and_still_removes(
    tmp_path: Path,
    status_code: int,
) -> None:
    """Verify transient teardown still calls remove(force=True) when kill() raises 404 or 409."""
    mock_client = MagicMock()
    container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35800"}]})
    container.kill.side_effect = APIError("not running", response=MagicMock(status_code=status_code))
    mock_client.containers.run.return_value = container
    service = make_service(tmp_path, mock_client)

    with service.run("postgres:latest", 5432, "transient_tolerant", transient=True, check=lambda _s: True):
        pass

    container.kill.assert_called_once_with()
    container.remove.assert_called_once_with(force=True)
    container.stop.assert_not_called()


@pytest.mark.parametrize("failing_method", ["kill", "remove"])
def test_transient_teardown_propagates_500_errors(tmp_path: Path, failing_method: str) -> None:
    """Verify transient teardown propagates non-404/409 APIError from kill() or remove()."""
    mock_client = MagicMock()
    container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35810"}]})
    getattr(container, failing_method).side_effect = APIError("boom", response=MagicMock(status_code=500))
    mock_client.containers.run.return_value = container
    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(APIError),
        service.run("postgres:latest", 5432, "transient_500_err", transient=True, check=lambda _s: True),
    ):
        pass


def test_transient_teardown_respects_keep_containers(tmp_path: Path) -> None:
    """Verify transient teardown does not kill, stop, or remove when keep_containers is True."""
    mock_client = MagicMock()
    container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35820"}]})
    mock_client.containers.run.return_value = container
    service = make_service(tmp_path, mock_client, keep_containers=True)

    with service.run("postgres:latest", 5432, "transient_keep", transient=True, check=lambda _s: True):
        pass

    container.kill.assert_not_called()
    container.stop.assert_not_called()
    container.remove.assert_not_called()


@pytest.mark.parametrize("status", sorted(_NON_RUNNING_ORPHAN_STATUSES))
def test_transient_teardown_skips_kill_for_non_running_statuses(tmp_path: Path, status: str) -> None:
    """Verify transient teardown skips kill() when container status is non-running and still removes it."""
    mock_client = MagicMock()
    container = MagicMock(status=status, ports={"5432/tcp": [{"HostPort": "35830"}]})
    service = make_service(tmp_path, mock_client)

    service._teardown_transient_container(container, transient=True)

    container.kill.assert_not_called()
    container.stop.assert_not_called()
    container.remove.assert_called_once_with(force=True)


def test_run_forwards_network_aliases_and_container_port(tmp_path: Path) -> None:
    """Verify ContainerService.run forwards network, EndpointConfig aliases, and ServiceContainer.container_port."""
    mock_client = MagicMock()
    mock_client.api._version = "1.45"
    mock_container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35900"}]})
    mock_client.containers.run.return_value = mock_container
    service = make_service(tmp_path, mock_client)

    with service.run(
        image="postgres:latest",
        container_port=5432,
        name="pg_net_aliases",
        network=" net_a ",
        network_aliases=(" pg-primary ", "db"),
        check=lambda _s: True,
    ) as svc:
        assert svc.container_port == 5432

    _, kwargs = mock_client.containers.run.call_args
    assert kwargs["network"] == "net_a"
    assert kwargs["networking_config"] == {"net_a": {"Aliases": ["pg-primary", "db"]}}


@pytest.mark.parametrize("network_aliases", [None, []])
def test_run_with_network_without_aliases_omits_networking_config(
    tmp_path: Path,
    network_aliases: list[str] | None,
) -> None:
    """Verify network without aliases sets network without adding networking_config."""
    mock_client = MagicMock()
    mock_container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "35901"}]})
    mock_client.containers.run.return_value = mock_container
    service = make_service(tmp_path, mock_client)

    with service.run(
        image="postgres:latest",
        container_port=5432,
        name="pg_net_only",
        network="net_a",
        network_aliases=network_aliases,
        check=lambda _s: True,
    ):
        pass

    _, kwargs = mock_client.containers.run.call_args
    assert kwargs["network"] == "net_a"
    assert "networking_config" not in kwargs


@pytest.mark.parametrize(
    ("network", "network_aliases", "message"),
    [
        (None, ["a"], "network_aliases requires network to be specified"),
        ("", None, "network must not be empty"),
        ("   ", None, "network must not be empty"),
        ("net_a", ["ok", " "], "network_aliases entries must be non-empty strings"),
        ("net_a", [123], "network_aliases entries must be non-empty strings"),
        ("net_a", "primary", "network_aliases must be a sequence of strings, not a single str or bytes"),
        ("net_a", b"primary", "network_aliases must be a sequence of strings, not a single str or bytes"),
    ],
)
def test_network_option_validation_rejects_invalid_inputs(
    tmp_path: Path,
    network: str | None,
    network_aliases: Any,
    message: str,
) -> None:
    """Verify run and run_container reject invalid network and network_aliases values before calling containers.run."""
    mock_client = MagicMock()
    service = make_service(tmp_path, mock_client)

    with (
        pytest.raises(ValueError, match=message),
        service.run(
            image="postgres:latest",
            container_port=5432,
            name="invalid_net",
            network=network,
            network_aliases=network_aliases,
            check=lambda _s: True,
        ),
    ):
        pass

    with pytest.raises(ValueError, match=message):
        service.run_container(
            "postgres:latest",
            service_name="invalid_net",
            network=network,
            network_aliases=network_aliases,
        )

    mock_client.containers.run.assert_not_called()


def test_run_container_rejects_whitespace_kwarg_network_and_network_mode_conflict(tmp_path: Path) -> None:
    """Verify run_container validates kwargs['network'] and rejects network + network_mode combinations."""
    mock_client = MagicMock()
    service = make_service(tmp_path, mock_client)
    kw_bad_net: dict[str, Any] = {"network": "   "}
    kw_conflict: dict[str, Any] = {"network": "net_a", "network_mode": "host"}

    with pytest.raises(ValueError, match="network must not be empty"):
        service.run_container("postgres:latest", service_name="bad_kw_net", **kw_bad_net)

    with pytest.raises(ValueError, match="network and network_mode cannot be used together"):
        service.run_container("postgres:latest", service_name="conflict_arg", network="net_a", network_mode="host")

    with pytest.raises(ValueError, match="network and network_mode cannot be used together"):
        service.run_container("postgres:latest", service_name="conflict_kw", **kw_conflict)

    mock_client.containers.run.assert_not_called()


def test_resolve_service_host_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify ``PYTEST_DATABASES_HOST`` overrides default host resolution including ``unix://`` endpoints."""
    runtime = pytest_databases.ContainerRuntimeConfig(
        kind=pytest_databases.RuntimeType.DOCKER,
        endpoint="unix:///var/run/docker.sock",
        source="env",
    )
    service = ContainerService(client=MagicMock(), tmp_path=tmp_path, runtime_config=runtime)

    monkeypatch.delenv(pytest_databases.CONTAINER_HOST_OVERRIDE_ENV, raising=False)
    assert service.resolve_service_host() == "127.0.0.1"

    monkeypatch.setenv(pytest_databases.CONTAINER_HOST_OVERRIDE_ENV, "  host.docker.internal  ")
    assert service.resolve_service_host() == "host.docker.internal"
    assert service.resolve_service_host("10.0.0.2") == "10.0.0.2"

    monkeypatch.setenv(pytest_databases.CONTAINER_HOST_OVERRIDE_ENV, "   ")
    assert service.resolve_service_host() == "127.0.0.1"


def test_session_id_cli_and_ini_precedence(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``--session-id`` CLI overrides ``session_id`` ini, which overrides ``PYTEST_DATABASES_NAMESPACE``."""
    monkeypatch.setenv("PYTEST_DATABASES_NAMESPACE", "env_ns")
    pytester.makeini("""
    [pytest]
    session_id = ini_ns
    """)
    pytester.makepyfile("""
    from pathlib import Path
    from unittest.mock import MagicMock
    from pytest_databases import ContainerService, derive_session_owner_id

    def test_owner_id(request, tmp_path: Path) -> None:
        svc = ContainerService(client=MagicMock(), tmp_path=tmp_path, session=request.session)
        expected_ns = request.config.getoption("expected_ns")
        assert svc.owner_id == derive_session_owner_id(request.session.config.rootpath, namespace=expected_ns)
    """)
    pytester.makeconftest("""
    def pytest_addoption(parser):
        parser.addoption("--expected-ns", action="store", default="")
    """)
    ini_result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "--expected-ns=ini_ns")
    ini_result.assert_outcomes(passed=1)

    cli_result = pytester.runpytest(
        "-p",
        "no:sugar",
        "-p",
        "pytest_databases",
        "--session-id=cli_ns",
        "--expected-ns=cli_ns",
    )
    cli_result.assert_outcomes(passed=1)


def test_standalone_container_service_cross_process_lock(tmp_path: Path) -> None:
    """Verify two standalone ``ContainerService`` instances sharing ``temp_dir`` serialize startup across processes."""
    lock_dir = tmp_path / "standalone_locks"
    lock_dir.mkdir()
    lock_file = lock_dir / "standalone_svc.lock"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import sys, time, filelock; "
                "lock = filelock.FileLock(sys.argv[1]); "
                "lock.acquire(); "
                "sys.stdout.write('LOCKED\\n'); sys.stdout.flush(); "
                "time.sleep(0.6); "
                "lock.release()"
            ),
            str(lock_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "LOCKED"
        mock_client = MagicMock()
        mock_client.containers.list.return_value = []
        started_container = MagicMock(status="running", ports={"5432/tcp": [{"HostPort": "55432"}]})
        mock_client.containers.run.return_value = started_container
        service = ContainerService(client=mock_client, tmp_path=lock_dir, session=None)
        started_at: list[float] = []

        t0 = time.monotonic()
        container, reused = service._start_or_reuse_container(
            "postgres:19",
            None,
            "standalone_svc",
            container_port=5432,
            host_port=None,
            extra_ports=None,
            env=None,
            ulimits=None,
            mem_limit=None,
            platform=None,
            extra_run_kwargs={},
        )
        elapsed = time.monotonic() - t0
        started_at.append(elapsed)
        assert container is started_container
        assert reused is False
        assert started_at[0] >= 0.4
    finally:
        child.wait(timeout=10)
        assert child.returncode == 0
