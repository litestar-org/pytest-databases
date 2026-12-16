"""Tests for YugabyteDB distributed SQL service fixtures."""

from __future__ import annotations

from contextlib import contextmanager
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import APIError

from pytest_databases.docker import yugabyte as yugabyte_mod
from pytest_databases.docker.yugabyte import (
    YUGABYTE_DATABASE,
    YUGABYTE_PASSWORD,
    YUGABYTE_TSERVER_FLAGS,
    YUGABYTE_USER,
    _ensure_yugabyte_database,
    _exec_ysqlsh,
    _make_ysqlsh_command,
    _prepare_yugabyte_database,
    _validate_mapped_endpoint,
    is_transient_yugabyte_error,
    provide_yugabyte_service,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Generator


def test_provide_yugabyte_service_validates_without_sidecar_containers(tmp_path: Any) -> None:
    """Verify provide_yugabyte_service uses service.container directly without spawning sidecar containers."""
    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    dummy_container = MagicMock()
    dummy_container.id = "yb-cid-1"
    dummy_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")

    @contextmanager
    def fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        check = kwargs["check"]
        assert callable(check)
        service_container = ServiceContainer(host="127.0.0.1", port=5433, container=dummy_container)
        assert check(service_container) is True
        yield service_container

    docker_service.run.side_effect = fake_run

    with (
        patch("pytest_databases.docker.yugabyte.tcp_port_open", return_value=True) as mock_tcp,
        provide_yugabyte_service(
            docker_service,
            isolation_level="database",
            image="software.yugabyte.com/yugabytedb/yugabyte:latest",
            user=YUGABYTE_USER,
            password=YUGABYTE_PASSWORD,
            database=YUGABYTE_DATABASE,
        ) as service,
    ):
        assert service.host == "127.0.0.1"
        assert service.port == 5433
        assert service.database == YUGABYTE_DATABASE
        assert service.user == YUGABYTE_USER
        assert service.password == YUGABYTE_PASSWORD
        mock_tcp.assert_called_once_with("127.0.0.1", 5433, timeout=2.0)
        docker_service._client.containers.run.assert_not_called()


def test_service_fixture(pytester: pytest.Pytester) -> None:
    """Verify yugabyte_service provisions custom credentials and executes SQL."""
    pytester.makepyfile("""
    import shlex
    import pytest

    pytest_plugins = ["pytest_databases.docker.yugabyte"]

    @pytest.fixture(scope="session")
    def yugabyte_user():
        return "custom_yugabyte_user"

    @pytest.fixture(scope="session")
    def yugabyte_password():
        return "custom-yugabyte-password"

    @pytest.fixture(scope="session")
    def yugabyte_database():
        return "custom_yugabyte_database"

    def run_ysqlsh(yugabyte_service, sql, database=None):
        database = database or yugabyte_service.database
        command = " ".join([
            "bin/ysqlsh",
            "-h $(hostname)",
            f"-U {shlex.quote(yugabyte_service.user)}",
            f"-d {shlex.quote(database)}",
            "-tAc",
            shlex.quote(sql),
        ])
        result = yugabyte_service.container.exec_run(["sh", "-c", command])
        assert result.exit_code == 0, result.output.decode(errors="replace")
        return result.output.decode().strip()

    def test(yugabyte_service) -> None:
        assert yugabyte_service.user == "custom_yugabyte_user"
        assert yugabyte_service.password == "custom-yugabyte-password"
        assert yugabyte_service.database == "custom_yugabyte_database"
        assert run_ysqlsh(yugabyte_service, "SELECT 1") == "1"
        run_ysqlsh(yugabyte_service, "CREATE TABLE IF NOT EXISTS simple_table AS SELECT 1")
        assert run_ysqlsh(yugabyte_service, "SELECT * FROM simple_table") == "1"
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_xdist_isolate_database(pytester: pytest.Pytester) -> None:
    """Verify database-isolated yugabyte_service isolates xdist workers in separate databases."""
    pytester.makepyfile("""
    import shlex
    import time
    import pytest
    from pytest_databases.docker.yugabyte import is_transient_yugabyte_error

    pytest_plugins = ["pytest_databases.docker.yugabyte"]

    def run_ysqlsh(yugabyte_service, sql):
        command = " ".join([
            "bin/ysqlsh",
            "-h $(hostname)",
            f"-U {shlex.quote(yugabyte_service.user)}",
            f"-d {shlex.quote(yugabyte_service.database)}",
            "-c",
            shlex.quote(sql),
        ])
        for attempt in range(10):
            result = yugabyte_service.container.exec_run(["sh", "-c", command])
            output = result.output.decode(errors="replace")
            if result.exit_code == 0:
                return
            if is_transient_yugabyte_error(output) and attempt < 9:
                time.sleep(0.3 * (attempt + 1))
                continue
            assert result.exit_code == 0, output

    def test_one(yugabyte_service) -> None:
        run_ysqlsh(yugabyte_service, "CREATE TABLE foo AS SELECT 1")

    def test_two(yugabyte_service) -> None:
        run_ysqlsh(yugabyte_service, "CREATE TABLE foo AS SELECT 1")
    """)

    result = pytester.runpytest_subprocess("-n", "2")
    result.assert_outcomes(passed=2)


def test_xdist_isolate_server(pytester: pytest.Pytester) -> None:
    """Verify server-isolated yugabyte_service starts separate containers per xdist worker."""
    pytester.makepyfile("""
    import shlex
    import time
    import pytest
    from pytest_databases.docker.yugabyte import is_transient_yugabyte_error

    pytest_plugins = ["pytest_databases.docker.yugabyte"]

    @pytest.fixture(scope="session")
    def xdist_yugabyte_isolation_level():
        return "server"

    def run_ysqlsh(yugabyte_service, sql, database="yugabyte"):
        command = " ".join([
            "bin/ysqlsh",
            "-h $(hostname)",
            f"-U {shlex.quote(yugabyte_service.user)}",
            f"-d {shlex.quote(database)}",
            "-c",
            shlex.quote(sql),
        ])
        for attempt in range(10):
            result = yugabyte_service.container.exec_run(["sh", "-c", command])
            output = result.output.decode(errors="replace")
            if result.exit_code == 0:
                return
            if is_transient_yugabyte_error(output) and attempt < 9:
                time.sleep(0.3 * (attempt + 1))
                continue
            assert result.exit_code == 0, output

    def test_one(yugabyte_service) -> None:
        run_ysqlsh(yugabyte_service, "CREATE DATABASE foo")

    def test_two(yugabyte_service) -> None:
        run_ysqlsh(yugabyte_service, "CREATE DATABASE foo")
    """)

    result = pytester.runpytest_subprocess("-n", "2")
    result.assert_outcomes(passed=2)


@pytest.mark.parametrize(
    ("worker_num", "isolation_level", "expected_name", "expected_db"),
    [
        (2, "database", "yugabyte", "pytest_databases_2"),
        (2, "server", "yugabyte_2", "pytest_databases"),
    ],
)
def test_provide_yugabyte_service_xdist_and_endpoint_retry(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int,
    isolation_level: str,
    expected_name: str,
    expected_db: str,
) -> None:
    """Verify provide_yugabyte_service xdist modes and mapped endpoint retry/failure."""
    monkeypatch.setattr("pytest_databases.docker.yugabyte.get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr("pytest_databases.docker.yugabyte.time.sleep", lambda _: None)
    monkeypatch.setattr("pytest_databases.docker.yugabyte._prepare_yugabyte_database", lambda *_a, **_kw: None)

    calls = 0

    def fake_validate(*_args: Any, **_kwargs: Any) -> tuple[int, bytes]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 1, b"not ready"
        return 0, b"1\n"

    monkeypatch.setattr("pytest_databases.docker.yugabyte._validate_mapped_endpoint", fake_validate)
    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    captured_name: list[str] = []

    @contextmanager
    def fake_run(**kwargs: Any) -> Generator[ServiceContainer, None, None]:
        captured_name.append(kwargs["name"])
        container = MagicMock()
        container.id = "yb-cid-2"
        yield ServiceContainer(host="127.0.0.1", port=5433, container=container)

    docker_service.run.side_effect = fake_run

    with provide_yugabyte_service(
        docker_service,
        isolation_level=isolation_level,  # type: ignore[arg-type]
        image="yugabyte:latest",
        user=YUGABYTE_USER,
        password=YUGABYTE_PASSWORD,
        database=YUGABYTE_DATABASE,
    ) as svc:
        assert svc.database == expected_db
        assert captured_name == [expected_name]

    monkeypatch.setattr(
        "pytest_databases.docker.yugabyte._validate_mapped_endpoint",
        lambda *_a, **_kw: (1, b"connection refused"),
    )
    with (
        pytest.raises(RuntimeError, match=r"mapped endpoint 127\.0\.0\.1:5433 was not ready"),
        provide_yugabyte_service(
            docker_service,
            isolation_level="database",
            image="yugabyte:latest",
            user=YUGABYTE_USER,
            password=YUGABYTE_PASSWORD,
            database=YUGABYTE_DATABASE,
        ),
    ):
        pass


def test_yugabyte_helpers_and_error_branches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Yugabyte helper branches including transient error detection and retry exhaustion."""
    assert "-p 5433" in _make_ysqlsh_command("SELECT 1", port=5433)
    assert is_transient_yugabyte_error(b"ERROR: Restart read required") is True
    assert is_transient_yugabyte_error("ERROR: Catalog Version Mismatch") is True
    assert (
        is_transient_yugabyte_error(
            "ERROR:  The catalog snapshot used for this transaction has been invalidated. "
            "Received from PG: 4, expected to be >= breaking catalog version: 5: MISMATCHED_SCHEMA"
        )
        is True
    )
    assert is_transient_yugabyte_error("ERROR: syntax error") is False

    container = MagicMock()
    container.exec_run.side_effect = APIError("daemon error")
    assert _exec_ysqlsh(container, "SELECT 1")[0] == -1

    container.exec_run.side_effect = [MagicMock(exit_code=1, output=b"exists err")]
    assert _ensure_yugabyte_database(container, "db", "usr") == (False, b"exists err")

    container.exec_run.side_effect = [
        MagicMock(exit_code=0, output=b""),
        MagicMock(exit_code=1, output=b"create err"),
    ]
    assert _ensure_yugabyte_database(container, "db", "usr") == (False, b"create err")

    container.exec_run.side_effect = [
        MagicMock(exit_code=0, output=b"1"),
        MagicMock(exit_code=1, output=b"grant err"),
    ]
    assert _ensure_yugabyte_database(container, "db", "usr") == (False, b"grant err")

    monkeypatch.setattr("pytest_databases.docker.yugabyte.time.sleep", lambda _: None)
    container.exec_run.side_effect = None
    container.exec_run.return_value = MagicMock(exit_code=1, output=b"role err")
    with pytest.raises(RuntimeError, match="could not reach database"):
        _prepare_yugabyte_database(container, "yugabyte", "db", "usr", "pwd")

    monkeypatch.setattr("pytest_databases.docker.yugabyte.tcp_port_open", lambda *_a, **_kw: False)
    svc = ServiceContainer(host="127.0.0.1", port=5433, container=container)
    assert _validate_mapped_endpoint(svc, "db", "usr", "pwd")[0] == 1


def test_yugabyte_all_fixtures_inprocess(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all Yugabyte fixtures execute in-process with mocked docker_service."""
    for env_var in (
        "YUGABYTE_PORT",
        "YUGABYTE_STARTUP_TIMEOUT",
        "YUGABYTE_SHM_SIZE",
        "YUGABYTE_MEM_LIMIT",
        "YUGABYTE_COMMAND",
        "YUGABYTE_PLATFORM",
    ):
        monkeypatch.delenv(env_var, raising=False)
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest
    import pytest_databases.docker.yugabyte as yb_mod
    from pytest_databases.types import ServiceContainer

    pytest_plugins = ["pytest_databases.docker.yugabyte"]

    @pytest.fixture(scope="session")
    def docker_service(tmp_path_factory):
        mock_ds = MagicMock()
        mock_ds.temp_dir = tmp_path_factory.mktemp("yb-locks")
        captured_kwargs = {}

        @contextmanager
        def _run(image, **kwargs):
            captured_kwargs.update(kwargs)
            c = MagicMock()
            c.id = "yb-cid-3"
            yield ServiceContainer(host="127.0.0.1", port=5433, container=c)

        mock_ds.run.side_effect = _run
        mock_ds.captured_kwargs = captured_kwargs
        return mock_ds

    def test_fixtures(request: pytest.FixtureRequest, docker_service: MagicMock) -> None:
        nullable_defaults = {
            "yugabyte_port",
            "yugabyte_shm_size",
            "yugabyte_mem_limit",
            "yugabyte_tmpfs",
            "yugabyte_env",
            "yugabyte_command",
            "yugabyte_platform",
        }
        skip_exports = {"YugabyteService", "is_transient_yugabyte_error", "provide_yugabyte_service"}
        with (
            patch.object(yb_mod, "_prepare_yugabyte_database", lambda *a, **kw: None),
            patch.object(yb_mod, "_validate_mapped_endpoint", lambda *a, **kw: (0, b"1")),
        ):
            for name in yb_mod.__all__:
                if name.isupper() or name in skip_exports:
                    continue
                value = request.getfixturevalue(name)
                if name in nullable_defaults:
                    assert value is None
                elif name == "yugabyte_startup_timeout":
                    assert value == 120
                elif name == "xdist_yugabyte_isolation_level":
                    assert value == "database"
                elif name == "yugabyte_user":
                    assert value == "yugabyte"
                elif name == "yugabyte_password":
                    assert value == "yugabyte"
                elif name == "yugabyte_database":
                    assert value == "pytest_databases"
                elif name == "yugabyte_service":
                    assert value.port == 5433
                else:
                    assert value is not None
        assert docker_service.captured_kwargs["host_port"] is None
        assert docker_service.captured_kwargs["timeout"] == 120
        assert docker_service.captured_kwargs["shm_size"] is None
        assert docker_service.captured_kwargs["mem_limit"] is None
        assert docker_service.captured_kwargs["tmpfs"] is None
        assert docker_service.captured_kwargs["env"] is None
        assert docker_service.captured_kwargs["platform"] is None
        assert "--tserver_flags=reject_writes_min_disk_space_mb=128" in docker_service.captured_kwargs["command"]
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_plugin_imports_without_yugabyte(pytester: pytest.Pytester) -> None:
    """Verify ``pytest_databases.docker.yugabyte`` imports cleanly without PostgreSQL Python drivers."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.yugabyte",
        ("psycopg", "asyncpg"),
        expected_attrs=("YugabyteService", "provide_yugabyte_service", "yugabyte_service"),
    )


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_name", "expected"),
    [
        pytest.param("YUGABYTE_PORT", None, "yugabyte_port", None, id="port-unset"),
        pytest.param("YUGABYTE_PORT", "   ", "yugabyte_port", None, id="port-blank"),
        pytest.param("YUGABYTE_PORT", " 15433 ", "yugabyte_port", 15433, id="port-set"),
        pytest.param("YUGABYTE_PORT", "0", "yugabyte_port", ValueError, id="port-zero"),
        pytest.param("YUGABYTE_PORT", "70000", "yugabyte_port", ValueError, id="port-high"),
        pytest.param("YUGABYTE_STARTUP_TIMEOUT", None, "yugabyte_startup_timeout", 120, id="timeout-unset"),
        pytest.param("YUGABYTE_STARTUP_TIMEOUT", "   ", "yugabyte_startup_timeout", 120, id="timeout-blank"),
        pytest.param("YUGABYTE_STARTUP_TIMEOUT", "180", "yugabyte_startup_timeout", 180, id="timeout-valid"),
        pytest.param("YUGABYTE_STARTUP_TIMEOUT", "0", "yugabyte_startup_timeout", ValueError, id="timeout-zero"),
        pytest.param("YUGABYTE_STARTUP_TIMEOUT", "-5", "yugabyte_startup_timeout", ValueError, id="timeout-negative"),
        pytest.param("YUGABYTE_STARTUP_TIMEOUT", "abc", "yugabyte_startup_timeout", ValueError, id="timeout-non-int"),
        pytest.param("YUGABYTE_SHM_SIZE", None, "yugabyte_shm_size", None, id="shm-unset"),
        pytest.param("YUGABYTE_SHM_SIZE", "   ", "yugabyte_shm_size", None, id="shm-blank"),
        pytest.param("YUGABYTE_SHM_SIZE", " 512m ", "yugabyte_shm_size", "512m", id="shm-set"),
        pytest.param("YUGABYTE_MEM_LIMIT", None, "yugabyte_mem_limit", None, id="mem-unset"),
        pytest.param("YUGABYTE_MEM_LIMIT", "   ", "yugabyte_mem_limit", None, id="mem-blank"),
        pytest.param("YUGABYTE_MEM_LIMIT", " 2g ", "yugabyte_mem_limit", "2g", id="mem-set"),
        pytest.param("YUGABYTE_COMMAND", None, "yugabyte_command", None, id="command-unset"),
        pytest.param("YUGABYTE_COMMAND", "   ", "yugabyte_command", None, id="command-blank"),
        pytest.param(
            "YUGABYTE_COMMAND",
            "bin/yugabyted start --background=false --ui=false",
            "yugabyte_command",
            ["bin/yugabyted", "start", "--background=false", "--ui=false"],
            id="command-parsed",
        ),
        pytest.param("YUGABYTE_PLATFORM", None, "yugabyte_platform", None, id="platform-unset"),
        pytest.param("YUGABYTE_PLATFORM", "   ", "yugabyte_platform", None, id="platform-blank"),
        pytest.param("YUGABYTE_PLATFORM", " linux/amd64 ", "yugabyte_platform", "linux/amd64", id="platform-set"),
    ],
)
def test_yugabyte_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    env_var: str,
    raw_value: str | None,
    fixture_name: str,
    expected: object,
) -> None:
    """Verify YugabyteDB tuning fixtures parse env overrides and forward normalized options to DockerService.run."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    fixture_fn = unwrap_fixture(getattr(yugabyte_mod, fixture_name))
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            fixture_fn()
        return
    assert fixture_fn() == expected
    assert unwrap_fixture(yugabyte_mod.yugabyte_tmpfs)() is None
    assert unwrap_fixture(yugabyte_mod.yugabyte_env)() is None

    monkeypatch.setattr(yugabyte_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(yugabyte_mod, "_prepare_yugabyte_database", lambda *_a, **_kw: None)
    monkeypatch.setattr(yugabyte_mod, "_validate_mapped_endpoint", lambda *_a, **_kw: (0, b"1"))
    mock_container = MagicMock()
    mock_container.id = "ybtuning01"
    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    docker_service.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=15433,
        container=mock_container,
    )

    service_gen: Any = unwrap_fixture(yugabyte_mod.yugabyte_service)(
        docker_service,
        "database",
        "software.yugabyte.com/yugabytedb/yugabyte:latest",
        YUGABYTE_USER,
        YUGABYTE_PASSWORD,
        YUGABYTE_DATABASE,
        15433,
        180,
        "512m",
        "2g",
        {"/var/yb": "size=128m"},
        MappingProxyType({"YB_CUSTOM_ENV": "enabled"}),
        ("bin/yugabyted", "start", "--background=false", "--ui=false"),
        "linux/amd64",
    )
    svc = next(service_gen)
    assert svc.port == 15433
    with pytest.raises(StopIteration):
        next(service_gen)

    run_kwargs = docker_service.run.call_args.kwargs
    assert run_kwargs["host_port"] == 15433
    assert run_kwargs["timeout"] == 180
    assert run_kwargs["shm_size"] == "512m"
    assert run_kwargs["mem_limit"] == "2g"
    assert run_kwargs["tmpfs"] == {"/var/yb": "size=128m"}
    assert run_kwargs["platform"] == "linux/amd64"
    assert run_kwargs["command"] == ["bin/yugabyted", "start", "--background=false", "--ui=false"]
    assert isinstance(run_kwargs["env"], dict)
    assert run_kwargs["env"] == {"YB_CUSTOM_ENV": "enabled"}

    with provide_yugabyte_service(
        docker_service,
        isolation_level="database",
        image="yugabyte:latest",
        user=YUGABYTE_USER,
        password=YUGABYTE_PASSWORD,
        database=YUGABYTE_DATABASE,
        command=None,
    ):
        pass
    default_kwargs = docker_service.run.call_args.kwargs
    assert (
        default_kwargs["command"] == f"bin/yugabyted start --background=false --tserver_flags={YUGABYTE_TSERVER_FLAGS}"
    )
    assert default_kwargs["env"] is None


@pytest.mark.parametrize("bad_timeout", [0, -5, True])
def test_provide_yugabyte_service_rejects_invalid_timeout(bad_timeout: Any) -> None:
    """Verify provide_yugabyte_service rejects non-positive or boolean startup timeouts."""
    docker_service = MagicMock()
    with (
        pytest.raises(ValueError, match="timeout must be a positive integer"),
        provide_yugabyte_service(
            docker_service,
            isolation_level="database",
            image="yugabyte:latest",
            user=YUGABYTE_USER,
            password=YUGABYTE_PASSWORD,
            database=YUGABYTE_DATABASE,
            timeout=bad_timeout,
        ),
    ):
        pass
    docker_service.run.assert_not_called()
