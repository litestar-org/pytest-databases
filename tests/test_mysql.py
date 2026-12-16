"""Tests for MySQL container service fixtures."""

from __future__ import annotations

import threading
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import filelock
import pytest
from docker.errors import APIError, NotFound

from pytest_databases import helpers
from pytest_databases._service import ContainerService
from pytest_databases.docker import mysql as mysql_mod
from pytest_databases.docker.mysql import (
    DEFAULT_MYSQL_STARTUP_TIMEOUT,
    MySQLReplicationService,
    MySQLService,
    exec_mysql,
    provide_mysql_replication_service,
    provide_mysql_service,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_legacy_platform_handling, assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

    from pytest_databases.types import XdistIsolationLevel


def test_mysql_performance_schema_and_native_platform() -> None:
    """Verify provide_mysql_service enables performance_schema and forwards a native (None) platform."""
    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=33306,
        container=mock_container,
    )

    with provide_mysql_service(
        docker_service=mock_docker,
        image="mysql:9.7",
        name="mysql-9.7",
        isolation_level="database",
        platform=None,
        user="app",
        password="secret",
        root_password="secret",
        database="db",
    ) as service:
        assert service.port == 33306

    assert mock_docker.run.call_args.kwargs["command"] == "--performance-schema=ON"
    assert mock_docker.run.call_args.kwargs["platform"] is None


def _user_platform() -> str:
    return "linux/arm64"


@pytest.mark.parametrize(
    ("platform_func", "expected_platform", "expected_warnings"),
    [
        (_user_platform, "linux/arm64", 1),
        (mysql_mod.platform, None, 0),
    ],
)
def test_mysql_8_services_honor_legacy_platform_override(
    monkeypatch: pytest.MonkeyPatch,
    platform_func: object,
    expected_platform: str | None,
    expected_warnings: int,
) -> None:
    """Verify MySQL 8+ services run natively unless a user-defined ``platform`` override is visible."""
    captured: dict[str, object] = {}

    @contextmanager
    def fake_provide(**kwargs: object) -> Generator[str, None, None]:
        captured.update(kwargs)
        yield "service"

    monkeypatch.setattr(mysql_mod, "provide_mysql_service", fake_provide)
    request = MagicMock()
    request._fixturemanager.getfixturedefs.return_value = [SimpleNamespace(func=platform_func)]
    request.getfixturevalue.return_value = "linux/arm64"

    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        fixture_gen = unwrap_fixture(mysql_mod.mysql_8_service)(
            request,
            MagicMock(),
            "database",
            "app",
            "pw",
            "pw",
            "db",
            None,
            DEFAULT_MYSQL_STARTUP_TIMEOUT,
            None,
            None,
            None,
            None,
            None,
            None,
        )
        assert next(fixture_gen) == "service"

    deprecations = [w for w in record if issubclass(w.category, DeprecationWarning)]
    assert len(deprecations) == expected_warnings
    if expected_warnings:
        assert "multi-arch" in str(deprecations[0].message)
    assert captured["platform"] == expected_platform


@pytest.mark.parametrize("mode", ["default", "override", "legacy"])
def test_mysql_platform_and_legacy_platform_fixture(pytester: pytest.Pytester, mode: str) -> None:
    """Verify mysql_platform defaults to x86_64, honors a legacy platform override, and the bare shim warns once."""
    assert_legacy_platform_handling(pytester, "pytest_databases.docker.mysql", "mysql_platform", "linux/x86_64", mode)


@pytest.mark.parametrize(
    ("fixture_name", "expected_image", "expected_name"),
    [
        ("mysql_8_service", "mysql:8", "mysql-8"),
        ("mysql_84_service", "mysql:8.4", "mysql-8.4"),
        ("mysql_96_service", "mysql:9.6", "mysql-9.6"),
        ("mysql_97_service", "mysql:9.7", "mysql-9.7"),
        ("mysql_2610_service", "mysql:26.10", "mysql-26.10"),
    ],
)
def test_mysql_modern_service_fixture_contracts(
    monkeypatch: pytest.MonkeyPatch,
    fixture_name: str,
    expected_image: str,
    expected_name: str,
) -> None:
    """Verify modern MySQL versioned fixtures pass expected image, name, and native platform."""
    captured: dict[str, object] = {}

    @contextmanager
    def fake_provide(**kwargs: object) -> Generator[str, None, None]:
        captured.update(kwargs)
        yield "service"

    monkeypatch.setattr(mysql_mod, "provide_mysql_service", fake_provide)
    request = MagicMock()
    request._fixturemanager.getfixturedefs.return_value = [SimpleNamespace(func=mysql_mod.platform)]
    request.getfixturevalue.return_value = "linux/x86_64"

    fixture_gen = unwrap_fixture(getattr(mysql_mod, fixture_name))(
        request,
        MagicMock(),
        "database",
        "app",
        "pw",
        "pw",
        "db",
        None,
        DEFAULT_MYSQL_STARTUP_TIMEOUT,
        None,
        None,
        None,
        None,
        None,
        None,
    )
    assert next(fixture_gen) == "service"
    assert captured["image"] == expected_image
    assert captured["name"] == expected_name
    assert captured["platform"] is None


@pytest.mark.parametrize(
    "service_fixture",
    [
        "mysql_8_service",
        "mysql_84_service",
        "mysql_56_service",
        "mysql_57_service",
        "mysql_97_service",
        "mysql_2610_service",
    ],
)
def test_service_fixture(pytester: pytest.Pytester, service_fixture: str) -> None:
    """Verify mysql_service starts and executes SQL queries."""
    pytester.makepyfile(f"""
    pytest_plugins = ["pytest_databases.docker.mysql"]

    def run_mysql(service, sql):
        result = service.container.exec_run(
            [
                "mysql",
                f"--user={{service.user}}",
                "-D",
                service.db,
                "--batch",
                "--skip-column-names",
                "-e",
                sql,
            ],
            environment={{"MYSQL_PWD": service.password}},
        )
        assert result.exit_code == 0, result.output.decode(errors="replace")
        return result.output.decode().strip()

    def test({service_fixture}):
        assert run_mysql({service_fixture}, "select 1 as is_available") == "1"
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_xdist_isolate_database(pytester: pytest.Pytester) -> None:
    """Verify mysql_service isolates databases per pytest-xdist worker."""
    pytester.makepyfile("""
    pytest_plugins = ["pytest_databases.docker.mysql"]

    def run_mysql(service, sql):
        result = service.container.exec_run(
            [
                "mysql",
                f"--user={service.user}",
                "-D",
                service.db,
                "-e",
                sql,
            ],
            environment={"MYSQL_PWD": service.password},
        )
        assert result.exit_code == 0, result.output.decode(errors="replace")

    def test_1(mysql_56_service):
        run_mysql(mysql_56_service, "CREATE TABLE simple_table as SELECT 1 as the_value;")

    def test_2(mysql_56_service):
        run_mysql(mysql_56_service, "CREATE TABLE simple_table as SELECT 1 as the_value;")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)


def test_xdist_isolate_server(pytester: pytest.Pytester) -> None:
    """Verify mysql_service isolates server containers per pytest-xdist worker."""
    pytester.makepyfile("""
    import pytest
    pytest_plugins = ["pytest_databases.docker.mysql"]

    @pytest.fixture(scope="session")
    def xdist_mysql_isolation_level():
        return "server"

    def run_mysql(service, sql):
        result = service.container.exec_run(
            [
                "mysql",
                f"--user={service.user}",
                "-D",
                service.db,
                "-e",
                sql,
            ],
            environment={"MYSQL_PWD": service.password},
        )
        assert result.exit_code == 0, result.output.decode(errors="replace")

    def test_1(mysql_56_service):
        run_mysql(mysql_56_service, "CREATE DATABASE db_test")

    def test_2(mysql_56_service):
        run_mysql(mysql_56_service, "CREATE DATABASE db_test")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)


@pytest.mark.parametrize(
    ("worker_num", "isolation_level", "database", "expected_name", "expected_db"),
    [
        (None, "database", "custom_db", "mysql-8", "custom_db"),
        (1, "database", "custom_db", "mysql-8", "custom_db_1"),
        (2, "server", "custom_db", "mysql-8_2", "custom_db"),
    ],
)
def test_provide_mysql_service_xdist_and_retry_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int | None,
    isolation_level: XdistIsolationLevel,
    database: str,
    expected_name: str,
    expected_db: str,
) -> None:
    """Verify provide_mysql_service honors custom database names, xdist modes, host-port gating, and retries."""
    monkeypatch.setattr("pytest_databases.docker.mysql.time.sleep", lambda _s: None)
    monkeypatch.setattr("pytest_databases.docker.mysql.get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr("pytest_databases.docker.mysql.tcp_port_open", lambda _h, _p: True)
    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    svc_container = ServiceContainer(host="127.0.0.1", port=33306, container=mock_container)
    mock_docker.run.return_value.__enter__.return_value = svc_container

    with provide_mysql_service(
        docker_service=mock_docker,
        image="mysql:8",
        name="mysql-8",
        isolation_level=isolation_level,
        platform=None,
        user="app",
        password="secret",
        root_password="secret",
        database=database,
    ) as service:
        assert service.db == expected_db

    check = mock_docker.run.call_args.kwargs["check"]
    assert mock_docker.run.call_args.kwargs["name"] == expected_name
    assert check(svc_container) is True
    monkeypatch.setattr("pytest_databases.docker.mysql.tcp_port_open", lambda _h, _p: False)
    assert check(svc_container) is False
    monkeypatch.setattr("pytest_databases.docker.mysql.tcp_port_open", lambda _h, _p: True)
    mock_container.exec_run.side_effect = APIError("not ready")
    assert check(svc_container) is False

    mock_container.exec_run.side_effect = [APIError("transient"), MagicMock(exit_code=1, output=b"err")] * 10
    with (
        pytest.raises(RuntimeError, match="after 15 attempts"),
        provide_mysql_service(
            docker_service=mock_docker,
            image="mysql:8",
            name="mysql-8",
            isolation_level="database",
            platform=None,
            user="app",
            password="secret",
            root_password="secret",
            database=database,
        ),
    ):
        pass

    mock_container.exec_run.side_effect = NotFound("gone")
    with (
        pytest.raises(RuntimeError, match="after 15 attempts"),
        provide_mysql_service(
            docker_service=mock_docker,
            image="mysql:8",
            name="mysql-8",
            isolation_level="database",
            platform=None,
            user="app",
            password="secret",
            root_password="secret",
            database=database,
        ),
    ):
        pass


@pytest.mark.parametrize("mode", ["standalone", "replication-primary", "replication-replica"])
def test_mysql_check_short_circuits_when_tcp_port_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    """Verify MySQL standalone and replication readiness checks return False without calling exec_run when TCP is closed."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda _h, _p: True)

    if mode == "standalone":
        mock_docker = MagicMock()
        mock_docker.temp_dir = tmp_path
        mock_container = MagicMock()
        mock_container.id = None
        mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
        svc_container = ServiceContainer(host="127.0.0.1", port=33306, container=mock_container)
        mock_docker.run.return_value.__enter__.return_value = svc_container

        with provide_mysql_service(
            docker_service=mock_docker,
            image="mysql:26.10",
            name="mysql-26.10",
            isolation_level="database",
            platform=None,
            user="app",
            password="secret",
            root_password="secret",
            database="db",
        ):
            pass

        check = mock_docker.run.call_args.kwargs["check"]
        mock_container.exec_run.reset_mock()
        monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda _h, _p: False)
        assert check(svc_container) is False
        mock_container.exec_run.assert_not_called()

        monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda _h, _p: True)
        assert check(svc_container) is True
        mock_container.exec_run.assert_called_once()
        return

    harness = _make_fake_mysql_replication_harness(tmp_path)
    with provide_mysql_replication_service(
        harness.docker_service,
        image="mysql:26.10",
        name="mysql-repl-check",
    ):
        pass

    if mode == "replication-primary":
        check = harness.run_calls[0]["check"]
        target_raw = harness.primary_raw
        target_container = harness.primary_container
    else:
        check = harness.run_calls[1]["check"]
        target_raw = harness.replica_raw
        target_container = harness.replica_container

    before_calls = len(target_container.calls)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda _h, _p: False)
    assert check(target_raw) is False
    assert len(target_container.calls) == before_calls

    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda _h, _p: True)
    assert check(target_raw) is True
    assert len(target_container.calls) == before_calls + 1


def test_mysql_command_env_init_sql_and_exec_sql(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify command merging, env overrides, host_port, init_sql, and MySQLService.exec_sql."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(helpers.tempfile, "tempdir", str(tmp_path))

    sql_file = tmp_path / "seed.sql"
    sql_file.write_text("SET GLOBAL slow_query_log = 1;", encoding="utf-8")

    executed: list[tuple[list[str], dict[str, str] | None]] = []
    mock_container = MagicMock()
    mock_container.id = "mysqlcid123456"

    def _record_exec(cmd: list[str], environment: dict[str, str] | None = None) -> MagicMock:
        executed.append((cmd, environment))
        return MagicMock(exit_code=0, output=b"1\n")

    mock_container.exec_run.side_effect = _record_exec
    mock_docker = MagicMock()
    mock_docker.temp_dir = tmp_path
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=43306,
        container=mock_container,
    )

    with provide_mysql_service(
        docker_service=mock_docker,
        image="mysql:8.4",
        name="mysql-8.4",
        isolation_level="database",
        platform=None,
        user="app'user",
        password="secret",
        root_password="rootpw",
        database="my-app-db",
        host_port=43306,
        command=["--slow-query-log=1"],
        env={"TZ": "UTC"},
        init_sql=[sql_file, "CREATE TABLE t (id INT);"],
    ) as svc:
        assert svc.db == "my-app-db"
        code, out = svc.exec_sql("SELECT 1")
        assert (code, out) == (0, b"1\n")
        assert executed[-1][1] == {"MYSQL_PWD": "secret"}

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["command"] == ["--performance-schema=ON", "--slow-query-log=1"]
    assert run_kwargs["host_port"] == 43306
    assert run_kwargs["env"]["TZ"] == "UTC"
    assert run_kwargs["env"]["MYSQL_DATABASE"] == "my-app-db"
    assert any("`my-app-db`" in cmd[-1] and "'app''user'" in cmd[-1] for cmd, _ in executed)
    assert any("SET GLOBAL slow_query_log = 1;" in cmd[-1] for cmd, _ in executed)

    with provide_mysql_service(
        docker_service=mock_docker,
        image="mysql:8.4",
        name="mysql-8.4",
        isolation_level="database",
        platform=None,
        user="root",
        password="rootpw",
        root_password="rootpw",
        database="my-app-db",
        command="--performance-schema=OFF --log-bin=mysql-bin",
    ):
        pass
    assert mock_docker.run.call_args.kwargs["command"] == ["--performance-schema=OFF", "--log-bin=mysql-bin"]
    assert "MYSQL_USER" not in mock_docker.run.call_args.kwargs["env"]

    with (
        pytest.raises(ValueError, match="Invalid MySQL database identifier"),
        provide_mysql_service(mock_docker, "mysql:8.4", "mysql", "database", None, "app", "pw", "pw", ""),
    ):
        pass
    with (
        pytest.raises(ValueError, match="user must be non-empty"),
        provide_mysql_service(mock_docker, "mysql:8.4", "mysql", "database", None, "", "pw", "pw", "db"),
    ):
        pass
    mock_container.exec_run.side_effect = APIError("daemon down")
    assert exec_mysql(mock_container, "SELECT 1")[0] == -1


def test_mysql_all_fixtures_inprocess(pytester: pytest.Pytester) -> None:
    """Exercise all MySQL session fixtures in-process with mocked providers."""
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest
    from pytest_databases.docker import mysql as mysql_mod
    from pytest_databases.docker.mysql import MySQLReplicationService, MySQLService

    pytest_plugins = ["pytest_databases.docker.mysql"]

    @pytest.fixture(scope="session")
    def docker_service():
        return MagicMock()

    @contextmanager
    def _fake_provide(**kwargs):
        yield MySQLService(
            host="127.0.0.1",
            port=3306,
            container=MagicMock(),
            container_port=3306,
            db=kwargs["database"],
            user=kwargs["user"],
            password=kwargs["password"],
        )

    @contextmanager
    def _fake_provide_replication(**kwargs):
        primary = MySQLService(
            host="127.0.0.1",
            port=3306,
            container=MagicMock(),
            container_port=3306,
            db=kwargs["database"],
            user=kwargs["user"],
            password=kwargs["password"],
        )
        replica = MySQLService(
            host="127.0.0.1",
            port=3307,
            container=MagicMock(),
            container_port=3306,
            db=kwargs["database"],
            user=kwargs["user"],
            password=kwargs["password"],
        )
        yield MySQLReplicationService(
            primary=primary,
            replica=replica,
            network="pytest_databases_mysql-replication_test",
            replication_user=kwargs.get("replication_user", "replicator"),
            replication_password=kwargs.get("replication_password", "replicator-secret"),
            root_password=kwargs.get("root_password"),
        )

    def test_all(request):
        with (
            patch.object(mysql_mod, "provide_mysql_service", _fake_provide),
            patch.object(mysql_mod, "provide_mysql_replication_service", _fake_provide_replication),
        ):
            for name in mysql_mod.__all__:
                if name in {
                    "DEFAULT_MYSQL_STARTUP_TIMEOUT",
                    "MySQLReplicationService",
                    "MySQLService",
                    "exec_mysql",
                    "platform",
                    "provide_mysql_replication_service",
                    "provide_mysql_service",
                }:
                    continue
                val = request.getfixturevalue(name)
                if name == "mysql_startup_timeout":
                    assert val == 120
                elif name in {
                    "mysql_command",
                    "mysql_env",
                    "mysql_init_sql",
                    "mysql_mem_limit",
                    "mysql_port",
                    "mysql_replication_primary_port",
                    "mysql_replication_replica_port",
                    "mysql_shm_size",
                    "mysql_tmpfs",
                }:
                    assert val is None
                elif name != "mysql_platform":
                    assert val is not None
            with pytest.deprecated_call():
                assert request.getfixturevalue("platform") == "linux/x86_64"
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_provide_mysql_service_serializes_concurrent_grants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify concurrent provide_mysql_service calls serialize GRANT/FLUSH behind ContainerService.temp_dir lock."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda _h, _p: True)

    mock_session = MagicMock()
    mock_session.config.rootpath = tmp_path
    docker_service = ContainerService(cast("Any", MagicMock()), tmp_path, mock_session, owner_id="mysql01")

    state_lock = threading.Lock()
    active_calls = 0
    max_active_calls = 0
    entered_first = threading.Event()
    release_first = threading.Event()
    mock_container = MagicMock()
    mock_container.id = "mysqlcid_xdist"

    def _exec_run(cmd: list[str], environment: dict[str, str] | None = None) -> MagicMock:
        nonlocal active_calls, max_active_calls
        _ = environment
        if "GRANT ALL PRIVILEGES" in cmd[-1]:
            with state_lock:
                active_calls += 1
                max_active_calls = max(max_active_calls, active_calls)
            try:
                entered_first.set()
                assert release_first.wait(timeout=5.0)
            finally:
                with state_lock:
                    active_calls -= 1
        return MagicMock(exit_code=0, output=b"1\n")

    mock_container.exec_run.side_effect = _exec_run

    @contextmanager
    def _fake_run(**_kwargs: object) -> Generator[ServiceContainer, None, None]:
        yield ServiceContainer(host="127.0.0.1", port=3306, container=mock_container)

    monkeypatch.setattr(docker_service, "run", _fake_run)

    def _worker(db_name: str) -> None:
        with provide_mysql_service(
            docker_service=docker_service,
            image="mysql:8.4",
            name="mysql-8.4",
            isolation_level="database",
            platform=None,
            user="app",
            password="secret",
            root_password="root",
            database=db_name,
        ):
            pass

    expected_lock_path = tmp_path / "mysqlcid_xdist_db_init.lock"
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(_worker, f"test_db_{idx}") for idx in range(3)]
        try:
            assert entered_first.wait(timeout=5.0)
            with pytest.raises(filelock.Timeout), filelock.FileLock(str(expected_lock_path), timeout=0).acquire():
                pass
        finally:
            release_first.set()
        for future in futures:
            future.result()

    assert max_active_calls == 1
    assert expected_lock_path.is_file()


@pytest.mark.parametrize("failure_mode", ["grant_error", "retry_exhaustion"])
def test_provide_mysql_service_releases_lock_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    """Verify failed provisioning releases the MySQL xdist init lock so peer workers can proceed."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda _h, _p: True)
    monkeypatch.setattr(mysql_mod.time, "sleep", lambda _s: None)

    mock_session = MagicMock()
    mock_session.config.rootpath = tmp_path
    docker_service = ContainerService(cast("Any", MagicMock()), tmp_path, mock_session, owner_id="mysql02")
    mock_container = MagicMock()
    mock_container.id = "mysqlcid_fail"

    def _failing_exec(cmd: list[str], environment: dict[str, str] | None = None) -> MagicMock:
        _ = environment
        if failure_mode == "grant_error" and "GRANT ALL PRIVILEGES" in cmd[-1]:
            return MagicMock(exit_code=1, output=b"ERROR 1396")
        if failure_mode == "retry_exhaustion" and cmd[-1] == "SELECT 1":
            return MagicMock(exit_code=1, output=b"ERROR 1045")
        return MagicMock(exit_code=0, output=b"1\n")

    @contextmanager
    def _fake_run(**_kwargs: object) -> Generator[ServiceContainer, None, None]:
        yield ServiceContainer(host="127.0.0.1", port=3306, container=mock_container)

    monkeypatch.setattr(docker_service, "run", _fake_run)
    mock_container.exec_run.side_effect = _failing_exec

    with (
        pytest.raises(RuntimeError, match="after 15 attempts"),
        provide_mysql_service(
            docker_service=docker_service,
            image="mysql:8.4",
            name="mysql-8.4",
            isolation_level="database",
            platform=None,
            user="app",
            password="secret",
            root_password="root",
            database="test_db_0",
        ),
    ):
        pass

    mock_container.exec_run.side_effect = None
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    with provide_mysql_service(
        docker_service=docker_service,
        image="mysql:8.4",
        name="mysql-8.4",
        isolation_level="database",
        platform=None,
        user="app",
        password="secret",
        root_password="root",
        database="test_db_1",
    ) as service:
        assert service.db == "test_db_1"


def test_plugin_imports_without_mysql(pytester: pytest.Pytester) -> None:
    """Verify ``pytest_databases.docker.mysql`` imports cleanly without MySQL Python drivers."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.mysql",
        ("pymysql", "mysql", "MySQLdb", "asyncmy"),
        expected_attrs=(
            "MySQLReplicationService",
            "MySQLService",
            "mysql_replication_service",
            "mysql_service",
            "provide_mysql_replication_service",
            "provide_mysql_service",
        ),
    )


def test_mysql_root_password_env_override_tmpfs_and_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify root password derivation, ``extra_env`` overrides, ``tmpfs``, ``mysql_image``, and URL helpers."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda *_a, **_kw: True)
    seen_envs: list[dict[str, str] | None] = []
    mock_container = MagicMock()
    mock_container.id = None

    def _exec(cmd: list[str], environment: dict[str, str] | None = None) -> MagicMock:
        del cmd
        seen_envs.append(environment)
        return MagicMock(exit_code=0, output=b"1\n")

    mock_container.exec_run.side_effect = _exec
    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=13306,
        container=mock_container,
    )

    with provide_mysql_service(
        docker_service=mock_docker,
        image="mysql:8.4",
        name="mysql",
        isolation_level="database",
        platform=None,
        user="root",
        password="wrong-app-password",
        root_password="actual-root-password",
        database="appdb",
        tmpfs={"/var/lib/mysql": "size=256m"},
    ) as svc:
        assert svc.user == "root"
        assert svc.password == "actual-root-password"
        assert svc.database == "appdb"
        assert svc.connection_config == {
            "host": "127.0.0.1",
            "port": 13306,
            "user": "root",
            "password": "actual-root-password",
            "database": "appdb",
        }
        assert svc.uri == "mysql://root:actual-root-password@127.0.0.1:13306/appdb"
        assert (
            svc.url("mysql+pymysql", query={"charset": "utf8mb4"})
            == "mysql+pymysql://root:actual-root-password@127.0.0.1:13306/appdb?charset=utf8mb4"
        )

    assert all(env == {"MYSQL_PWD": "actual-root-password"} for env in seen_envs)
    assert mock_docker.run.call_args.kwargs["tmpfs"] == {"/var/lib/mysql": "size=256m"}

    seen_envs.clear()
    with provide_mysql_service(
        docker_service=mock_docker,
        image="mysql:8.4",
        name="mysql",
        isolation_level="database",
        platform=None,
        user="app",
        password="initial",
        root_password="initial-root",
        database="appdb",
        env={
            "MYSQL_ROOT_PASSWORD": "env-root",
            "MYSQL_USER": "env-user",
            "MYSQL_PASSWORD": "env-password",
        },
    ) as override_svc:
        assert override_svc.user == "env-user"
        assert override_svc.password == "env-password"
    assert {"MYSQL_PWD": "env-root"} in seen_envs
    assert {"MYSQL_PWD": "env-password"} in seen_envs

    monkeypatch.delenv("MYSQL_IMAGE", raising=False)
    monkeypatch.delenv("MYSQL_VERSION", raising=False)
    assert unwrap_fixture(mysql_mod.mysql_image)() == "mysql:8.4"
    monkeypatch.setenv("MYSQL_VERSION", "9.7")
    assert unwrap_fixture(mysql_mod.mysql_image)() == "mysql:9.7"
    monkeypatch.setenv("MYSQL_VERSION", "26.10")
    assert unwrap_fixture(mysql_mod.mysql_image)() == "mysql:26.10"
    monkeypatch.setenv("MYSQL_IMAGE", "custom/mysql:8.4-custom")
    assert unwrap_fixture(mysql_mod.mysql_image)() == "custom/mysql:8.4-custom"


def test_provide_mysql_service_forwards_network_and_container_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_mysql_service`` forwards ``network``, ``network_aliases``, and ``container_port``."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda *_a, **_kw: True)
    mock_container = MagicMock()
    mock_container.id = None
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=33306,
        container=mock_container,
        container_port=3306,
    )

    with provide_mysql_service(
        docker_service=mock_docker,
        image="mysql:8.4",
        name="mysql",
        isolation_level="database",
        platform=None,
        user="app",
        password="secret",
        root_password="root-secret",
        database="appdb",
        network="custom-net",
        network_aliases=["mysql-alias"],
    ) as svc:
        assert svc.container_port == 3306

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["network"] == "custom-net"
    assert run_kwargs["network_aliases"] == ["mysql-alias"]


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        pytest.param({"database": ""}, "Invalid MySQL database identifier", id="empty-database"),
        pytest.param({"database": "x" * 65}, "Invalid MySQL database identifier", id="overlong-database"),
        pytest.param({"database": "bad\x00db"}, "Invalid MySQL database identifier", id="control-char-database"),
        pytest.param({"user": ""}, "user must be non-empty", id="empty-user"),
        pytest.param({"env": {"MYSQL_USER": ""}}, "user must be non-empty", id="empty-env-user"),
        pytest.param({"replication_user": ""}, "Invalid MySQL replication user", id="empty-repl-user"),
        pytest.param({"replication_user": "x" * 33}, "Invalid MySQL replication user", id="overlong-repl-user"),
        pytest.param({"replication_user": "bad\nuser"}, "Invalid MySQL replication user", id="control-repl-user"),
        pytest.param({"replication_password": ""}, "replication_password must be non-empty", id="empty-repl-password"),
        pytest.param({"timeout": 0}, "positive finite number", id="zero-timeout"),
        pytest.param({"timeout": True}, "positive finite number", id="bool-timeout"),
        pytest.param({"pause": 0}, "positive finite number", id="zero-pause"),
        pytest.param({"pause": float("nan")}, "positive finite number", id="nan-pause"),
        pytest.param({"name": ""}, "name must be non-empty", id="empty-name"),
        pytest.param({"name": "___"}, "Invalid network alias", id="invalid-alias-source"),
    ],
)
def test_provide_mysql_replication_service_validation_errors(
    kwargs: dict[str, Any],
    pattern: str,
) -> None:
    """Verify invalid MySQL replication arguments raise ``ValueError`` before touching ``docker_service``."""
    docker_service = MagicMock()
    with (
        pytest.raises(ValueError, match=pattern),
        provide_mysql_replication_service(docker_service, **kwargs),
    ):
        pass
    docker_service.ensure_network.assert_not_called()
    docker_service.run.assert_not_called()


class _FakeMySQLReplicationContainer:
    """Fake container recording ``mysql`` CLI calls for replication unit tests."""

    def __init__(self, cid: str) -> None:
        self.id = cid
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def exec_run(self, cmd: list[str], environment: dict[str, str] | None = None) -> Any:
        self.calls.append((cmd, environment))
        sql = cmd[-1]
        if "gtid_executed" in sql:
            return SimpleNamespace(exit_code=0, output=b"11111111-1111-1111-1111-111111111111:1-2\n")
        if "WAIT_FOR_EXECUTED_GTID_SET" in sql:
            return SimpleNamespace(exit_code=0, output=b"0\n")
        if "performance_schema.replication_connection_status" in sql:
            return SimpleNamespace(exit_code=0, output=b"ON\tON\n")
        if sql == "SELECT 1":
            return SimpleNamespace(exit_code=0, output=b"1\n")
        return SimpleNamespace(exit_code=0, output=b"")


def _make_fake_mysql_replication_harness(tmp_path: Path) -> SimpleNamespace:
    primary_container = _FakeMySQLReplicationContainer("mysql-primary-cid")
    replica_container = _FakeMySQLReplicationContainer("mysql-replica-cid")
    primary_raw = ServiceContainer(
        host="127.0.0.1", port=23306, container=cast("Any", primary_container), container_port=3306
    )
    replica_raw = ServiceContainer(
        host="127.0.0.1", port=23307, container=cast("Any", replica_container), container_port=3306
    )
    run_calls: list[dict[str, Any]] = []
    lifecycle_events: list[str] = []

    def fake_run(**kwargs: Any) -> Any:
        run_calls.append(kwargs)
        role = "primary" if len(run_calls) % 2 == 1 else "replica"
        target_svc = primary_raw if role == "primary" else replica_raw

        @contextmanager
        def _ctx() -> Any:
            lifecycle_events.append(f"enter:{role}")
            try:
                yield target_svc
            finally:
                lifecycle_events.append(f"exit:{role}")

        return _ctx()

    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    docker_service.ensure_network.side_effect = lambda net: f"pytest_databases_{net}_owner"
    docker_service.run.side_effect = fake_run
    return SimpleNamespace(
        docker_service=docker_service,
        primary_container=primary_container,
        replica_container=replica_container,
        primary_raw=primary_raw,
        replica_raw=replica_raw,
        run_calls=run_calls,
        lifecycle_events=lifecycle_events,
    )


def _assert_mysql_replication_sql_order(
    harness: SimpleNamespace,
    *,
    expected_primary_alias: str,
    expected_db: str,
) -> None:
    primary_bootstrap_calls = [
        (cmd, env) for cmd, env in harness.primary_container.calls if "GRANT REPLICATION SLAVE" in cmd[-1]
    ]
    assert len(primary_bootstrap_calls) == 1
    bootstrap_sql = primary_bootstrap_calls[0][0][-1]
    assert "CREATE USER IF NOT EXISTS 'replicator'@'%' IDENTIFIED BY 'replicator-secret'" in bootstrap_sql
    assert "CREATE USER IF NOT EXISTS 'custom_u'@'%' IDENTIFIED BY 'custom_pw'" in bootstrap_sql
    assert "FLUSH PRIVILEGES" in bootstrap_sql

    replica_link_calls = [
        (cmd, env) for cmd, env in harness.replica_container.calls if "CHANGE REPLICATION SOURCE TO" in cmd[-1]
    ]
    assert len(replica_link_calls) == 1
    link_sql = replica_link_calls[0][0][-1]
    assert "STOP REPLICA;" in link_sql
    assert "RESET REPLICA ALL;" in link_sql
    assert f"SOURCE_HOST='{expected_primary_alias}'" in link_sql
    assert "SOURCE_AUTO_POSITION=1" in link_sql
    assert "GET_SOURCE_PUBLIC_KEY=1" in link_sql
    assert "START REPLICA;" in link_sql
    assert "SET GLOBAL read_only = ON;" in link_sql
    assert "SET GLOBAL super_read_only = ON;" in link_sql
    assert link_sql.index("START REPLICA;") < link_sql.index("SET GLOBAL super_read_only = ON;")

    assert any(
        "performance_schema.replication_connection_status" in cmd[-1]
        and "performance_schema.replication_applier_status" in cmd[-1]
        for cmd, _env in harness.replica_container.calls
    )

    gtid_idx = next(i for i, (cmd, _env) in enumerate(harness.primary_container.calls) if "gtid_executed" in cmd[-1])
    assert harness.primary_container.calls[gtid_idx][1] == {"MYSQL_PWD": "custom_root"}
    assert "-D" not in harness.primary_container.calls[gtid_idx][0]

    wait_idx = next(
        i for i, (cmd, _env) in enumerate(harness.replica_container.calls) if "WAIT_FOR_EXECUTED_GTID_SET" in cmd[-1]
    )
    verify_idx = next(
        i
        for i, (cmd, _env) in enumerate(harness.replica_container.calls)
        if cmd[-1] == "SELECT 1" and "--user=custom_u" in cmd
    )
    assert wait_idx < verify_idx
    assert harness.replica_container.calls[wait_idx][1] == {"MYSQL_PWD": "custom_root"}
    assert "-D" not in harness.replica_container.calls[wait_idx][0]
    assert "-D" in harness.replica_container.calls[verify_idx][0]
    assert expected_db in harness.replica_container.calls[verify_idx][0]


@pytest.mark.parametrize(
    ("isolation_level", "worker_env"),
    [
        pytest.param("database", None, id="database-serial"),
        pytest.param("database", "gw0", id="database-xdist"),
        pytest.param("server", None, id="server-serial"),
        pytest.param("server", "gw0", id="server-xdist"),
    ],
)
def test_provide_mysql_replication_service_unit_wiring(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolation_level: XdistIsolationLevel,
    worker_env: str | None,
) -> None:
    """Verify MySQL replication wiring, xdist isolation, GTID SQL, bootstrap locks, and teardown."""
    if worker_env is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker_env)

    probe_ports_open = False
    tcp_probes: list[tuple[str, int]] = []

    def fake_tcp_port_open(host: str, port: int, timeout: float = 2.0) -> bool:
        del timeout
        tcp_probes.append((host, port))
        return probe_ports_open

    monkeypatch.setattr(mysql_mod, "tcp_port_open", fake_tcp_port_open)
    harness = _make_fake_mysql_replication_harness(tmp_path)

    worker_suffix = "_0" if worker_env is not None else ""
    expected_net = f"mysql_repl{worker_suffix}" if isolation_level == "server" else "mysql_repl"
    expected_primary_name = (
        f"mysql_repl-primary{worker_suffix}" if isolation_level == "server" else "mysql_repl-primary"
    )
    expected_replica_name = (
        f"mysql_repl-replica{worker_suffix}" if isolation_level == "server" else "mysql_repl-replica"
    )
    expected_db = f"appdb{worker_suffix}" if isolation_level == "database" else "appdb"

    with provide_mysql_replication_service(
        harness.docker_service,
        name="mysql_repl",
        isolation_level=isolation_level,
        database="appdb",
        primary_host_port=33306,
        replica_host_port=33307,
        env={
            "MYSQL_ROOT_PASSWORD": "custom_root",
            "MYSQL_USER": "custom_u",
            "MYSQL_PASSWORD": "custom_pw",
            "MYSQL_DATABASE": "ignored_db",
            "TZ": "UTC",
        },
        init_sql="CREATE TABLE extra (id INT PRIMARY KEY);",
    ) as repl_svc:
        assert repl_svc.network == f"pytest_databases_{expected_net}_owner"
        assert repl_svc.root_password == "custom_root"
        assert (repl_svc.primary.user, repl_svc.primary.password, repl_svc.primary.db) == (
            "custom_u",
            "custom_pw",
            expected_db,
        )
        assert (repl_svc.replica.user, repl_svc.replica.password, repl_svc.replica.db) == (
            "custom_u",
            "custom_pw",
            expected_db,
        )
        assert repl_svc.primary.container_port == 3306
        assert repl_svc.replica.container_port == 3306

        before_p = len(harness.primary_container.calls)
        before_r = len(harness.replica_container.calls)
        assert harness.run_calls[0]["check"](harness.primary_raw) is False
        assert harness.run_calls[1]["check"](harness.replica_raw) is False
        assert len(harness.primary_container.calls) == before_p
        assert len(harness.replica_container.calls) == before_r

        probe_ports_open = True
        assert harness.run_calls[0]["check"](harness.primary_raw) is True
        assert harness.run_calls[1]["check"](harness.replica_raw) is True
        assert tcp_probes[-2:] == [("127.0.0.1", 23306), ("127.0.0.1", 23307)]

    assert harness.lifecycle_events == ["enter:primary", "enter:replica", "exit:replica", "exit:primary"]
    harness.docker_service.ensure_network.assert_called_once_with(expected_net)

    primary_run, replica_run = harness.run_calls
    assert primary_run["name"] == expected_primary_name
    assert replica_run["name"] == expected_replica_name
    assert primary_run["network_aliases"] == [expected_primary_name.replace("_", "-")]
    assert replica_run["network_aliases"] == [expected_replica_name.replace("_", "-")]
    assert primary_run["transient"] is (isolation_level == "server")
    assert replica_run["transient"] is (isolation_level == "server")
    assert primary_run["host_port"] == (None if isolation_level == "server" and worker_env is not None else 33306)
    assert replica_run["host_port"] == (None if isolation_level == "server" and worker_env is not None else 33307)

    assert primary_run["command"] == [
        "--performance-schema=ON",
        "--server-id=1",
        "--gtid-mode=ON",
        "--enforce-gtid-consistency=ON",
        "--log-bin=mysql-bin",
    ]
    assert replica_run["command"] == [
        "--performance-schema=ON",
        "--server-id=2",
        "--gtid-mode=ON",
        "--enforce-gtid-consistency=ON",
        "--read-only=ON",
    ]
    assert replica_run["env"] == {
        "TZ": "UTC",
        "MYSQL_ROOT_PASSWORD": "custom_root",
        "MYSQL_ROOT_HOST": "%",
        "LANG": "C.UTF-8",
    }

    _assert_mysql_replication_sql_order(
        harness,
        expected_primary_alias=expected_primary_name.replace("_", "-"),
        expected_db=expected_db,
    )

    calls_before_rerun = len(harness.primary_container.calls)
    with provide_mysql_replication_service(
        harness.docker_service,
        name="mysql_repl",
        isolation_level=isolation_level,
        database="appdb",
        env={
            "MYSQL_ROOT_PASSWORD": "custom_root",
            "MYSQL_USER": "custom_u",
            "MYSQL_PASSWORD": "custom_pw",
        },
    ):
        pass
    assert not any(
        "GRANT REPLICATION SLAVE" in cmd[-1] for cmd, _env in harness.primary_container.calls[calls_before_rerun:]
    )

    calls_before_pw_change = len(harness.primary_container.calls)
    with provide_mysql_replication_service(
        harness.docker_service,
        name="mysql_repl",
        isolation_level=isolation_level,
        database="appdb",
        env={
            "MYSQL_ROOT_PASSWORD": "custom_root",
            "MYSQL_USER": "custom_u",
            "MYSQL_PASSWORD": "rotated_pw",
        },
    ):
        pass
    assert any(
        "GRANT REPLICATION SLAVE" in cmd[-1] for cmd, _env in harness.primary_container.calls[calls_before_pw_change:]
    )


def test_provide_mysql_replication_service_thread_timeout_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify replica thread timeout raises ``RuntimeError`` with ``LAST_ERROR_MESSAGE`` diagnostics."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr(mysql_mod.time, "sleep", lambda _s: None)

    harness = _make_fake_mysql_replication_harness(tmp_path)
    ticks = iter([0.0, 0.5, 2.0])
    monkeypatch.setattr(mysql_mod.time, "monotonic", lambda: next(ticks))

    def _timeout_exec(cmd: list[str], environment: dict[str, str] | None = None) -> Any:
        harness.replica_container.calls.append((cmd, environment))
        sql = cmd[-1]
        if "performance_schema.replication_connection_status" in sql and "LAST_ERROR_MESSAGE" in sql:
            return SimpleNamespace(exit_code=0, output=b"connection\tOFF\tauth failed\n")
        if "performance_schema.replication_connection_status" in sql:
            return SimpleNamespace(exit_code=0, output=b"CONNECTING\tON\n")
        return SimpleNamespace(exit_code=0, output=b"")

    harness.replica_container.exec_run = _timeout_exec
    with (
        pytest.raises(RuntimeError, match="LAST_ERROR_MESSAGE"),
        provide_mysql_replication_service(
            harness.docker_service,
            name="mysql-fail-threads",
            timeout=1,
            pause=0.1,
        ),
    ):
        pass


def test_provide_mysql_replication_service_verify_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify replica application user connectivity failure raises ``RuntimeError``."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda *_a, **_kw: True)

    harness = _make_fake_mysql_replication_harness(tmp_path)

    def _verify_fail_exec(cmd: list[str], environment: dict[str, str] | None = None) -> Any:
        harness.replica_container.calls.append((cmd, environment))
        sql = cmd[-1]
        if sql == "SELECT 1" and "--user=app" in cmd:
            return SimpleNamespace(exit_code=1, output=b"ERROR 1045 (28000): Access denied")
        if "WAIT_FOR_EXECUTED_GTID_SET" in sql:
            return SimpleNamespace(exit_code=0, output=b"0\n")
        if "performance_schema.replication_connection_status" in sql:
            return SimpleNamespace(exit_code=0, output=b"ON\tON\n")
        return SimpleNamespace(exit_code=0, output=b"")

    harness.replica_container.exec_run = _verify_fail_exec
    with (
        pytest.raises(RuntimeError, match="could not reach database"),
        provide_mysql_replication_service(
            harness.docker_service,
            name="mysql-fail-verify",
        ),
    ):
        pass


@pytest.mark.parametrize(
    ("platform_func", "expected_platform", "expected_warnings"),
    [
        (_user_platform, "linux/arm64", 1),
        (mysql_mod.platform, None, 0),
    ],
)
def test_mysql_replication_service_fixture_forwards_options(
    monkeypatch: pytest.MonkeyPatch,
    platform_func: object,
    expected_platform: str | None,
    expected_warnings: int,
) -> None:
    """Verify ``mysql_replication_service`` forwards port fixtures and legacy ``platform`` handling."""
    captured: list[dict[str, Any]] = []

    @contextmanager
    def _spy_provide(*args: Any, **kwargs: Any) -> Any:
        del args
        captured.append(kwargs)
        yield MagicMock()

    monkeypatch.setattr(mysql_mod, "provide_mysql_replication_service", _spy_provide)
    request = MagicMock()
    request._fixturemanager.getfixturedefs.return_value = [SimpleNamespace(func=platform_func)]
    request.getfixturevalue.return_value = "linux/arm64"

    fixture_fn = unwrap_fixture(mysql_mod.mysql_replication_service)
    with warnings.catch_warnings(record=True) as record:
        warnings.simplefilter("always")
        gen = fixture_fn(
            request=request,
            docker_service=MagicMock(),
            xdist_mysql_isolation_level="database",
            mysql_image="mysql:8.4",
            mysql_user="app",
            mysql_password="pw",
            mysql_root_password="root-pw",
            mysql_database="db",
            mysql_replication_primary_port=43306,
            mysql_replication_replica_port=43307,
            mysql_startup_timeout=DEFAULT_MYSQL_STARTUP_TIMEOUT,
            mysql_shm_size=None,
            mysql_mem_limit=None,
            mysql_tmpfs=None,
            mysql_env=None,
            mysql_init_sql=None,
        )
        next(gen)
        with pytest.raises(StopIteration):
            next(gen)

    deprecations = [w for w in record if issubclass(w.category, DeprecationWarning)]
    assert len(deprecations) == expected_warnings
    assert len(captured) == 1
    assert captured[0]["image"] == "mysql:8.4"
    assert captured[0]["platform"] == expected_platform
    assert captured[0]["primary_host_port"] == 43306
    assert captured[0]["replica_host_port"] == 43307


@pytest.mark.parametrize(
    ("root_password", "override_user", "override_password", "expected_primary_creds", "expected_replica_creds"),
    [
        pytest.param("root-secret", None, None, ("root", "root-secret"), ("root", "root-secret"), id="root-default"),
        pytest.param(None, None, None, ("p_user", "p_pw"), ("r_user", "r_pw"), id="service-fallback"),
        pytest.param("root-secret", "custom", None, ("custom", ""), ("custom", ""), id="override-user-only"),
        pytest.param("root-secret", "custom", "cpw", ("custom", "cpw"), ("custom", "cpw"), id="override-user-and-pw"),
    ],
)
def test_mysql_replication_service_wait_for_sync_credentials_and_states(
    monkeypatch: pytest.MonkeyPatch,
    root_password: str | None,
    override_user: str | None,
    override_password: str | None,
    expected_primary_creds: tuple[str, str],
    expected_replica_creds: tuple[str, str],
) -> None:
    """Verify ``wait_for_sync`` credential resolution, ``database=None``, and GTID outcomes."""
    calls: list[dict[str, Any]] = []
    responses: list[tuple[int, bytes]] = []

    def _fake_exec_mysql(
        container: Any,
        sql: str,
        *,
        user: str = "root",
        password: str = "",
        database: str | None = None,
        batch: bool = True,
    ) -> tuple[int, bytes]:
        calls.append({
            "container": container,
            "sql": sql,
            "user": user,
            "password": password,
            "database": database,
            "batch": batch,
        })
        return responses.pop(0)

    monkeypatch.setattr(mysql_mod, "exec_mysql", _fake_exec_mysql)
    primary_container = MagicMock()
    replica_container = MagicMock()
    repl = MySQLReplicationService(
        primary=MySQLService(
            host="127.0.0.1",
            port=3306,
            container=primary_container,
            container_port=3306,
            db="appdb",
            user="p_user",
            password="p_pw",
        ),
        replica=MySQLService(
            host="127.0.0.1",
            port=3307,
            container=replica_container,
            container_port=3306,
            db="appdb",
            user="r_user",
            password="r_pw",
        ),
        network="net",
        replication_user="replicator",
        replication_password="secret",
        root_password=root_password,
    )

    responses[:] = [(0, b"uuid1:1-2\n"), (0, b"0\n")]
    repl.wait_for_sync(timeout=10, user=override_user, password=override_password)
    assert len(calls) == 2
    assert calls[0]["container"] is primary_container
    assert calls[0]["sql"] == "SELECT REPLACE(@@GLOBAL.gtid_executed, '\\n', '')"
    assert (calls[0]["user"], calls[0]["password"], calls[0]["database"]) == (*expected_primary_creds, None)
    assert calls[1]["container"] is replica_container
    assert calls[1]["sql"] == "SELECT WAIT_FOR_EXECUTED_GTID_SET('uuid1:1-2', 10.0)"
    assert (calls[1]["user"], calls[1]["password"], calls[1]["database"]) == (*expected_replica_creds, None)

    calls.clear()
    responses[:] = [(0, b"\n")]
    repl.wait_for_sync()
    assert len(calls) == 1

    responses[:] = [(0, b"uuid1:1-2\n"), (0, b"1\n")]
    with pytest.raises(TimeoutError, match="uuid1:1-2"):
        repl.wait_for_sync(timeout=2.5)

    responses[:] = [(1, b"primary err")]
    with pytest.raises(RuntimeError, match="primary err"):
        repl.wait_for_sync()

    responses[:] = [(0, b"uuid1:1-2\n"), (1, b"replica err")]
    with pytest.raises(RuntimeError, match="replica err"):
        repl.wait_for_sync()

    responses[:] = [(0, b"uuid1:1-2\n"), (0, b"2\n")]
    with pytest.raises(RuntimeError, match="Unexpected WAIT_FOR_EXECUTED_GTID_SET"):
        repl.wait_for_sync()


@pytest.mark.parametrize(
    "timeout",
    [
        pytest.param(0, id="zero"),
        pytest.param(-1.0, id="negative"),
        pytest.param(True, id="bool-true"),
        pytest.param(False, id="bool-false"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="inf"),
    ],
)
def test_mysql_replication_wait_for_sync_invalid_timeout(timeout: Any) -> None:
    """Verify ``wait_for_sync`` rejects non-positive, non-finite, or boolean timeouts."""
    svc = MySQLService(
        host="127.0.0.1",
        port=3306,
        container=MagicMock(),
        container_port=3306,
        db="db",
        user="app",
        password="pw",
    )
    repl = MySQLReplicationService(
        primary=svc,
        replica=svc,
        network="net",
        replication_user="replicator",
        replication_password="secret",
        root_password="root",
    )
    with pytest.raises(ValueError, match="positive finite number"):
        repl.wait_for_sync(timeout=timeout)


def test_mysql_replication_live(pytester: pytest.Pytester) -> None:
    """Verify ``mysql_replication_service`` streams writes from primary to ``super_read_only`` replica."""
    pytester.makepyfile("""
    import pytest
    from pytest_databases.docker.mysql import MySQLReplicationService

    pytest_plugins = ["pytest_databases.docker.mysql"]

    @pytest.fixture(scope="session")
    def mysql_image() -> str:
        return "mysql:8"

    def test_streaming_replication(mysql_replication_service: MySQLReplicationService) -> None:
        c_code, c_out = mysql_replication_service.primary.exec_sql(
            "CREATE TABLE repl_items (id INT PRIMARY KEY, label VARCHAR(64)); "
            "INSERT INTO repl_items (id, label) VALUES (1, 'replicated');"
        )
        assert c_code == 0, c_out

        mysql_replication_service.wait_for_sync()

        s_code, s_out = mysql_replication_service.replica.exec_sql(
            "SELECT label FROM repl_items WHERE id = 1"
        )
        assert (s_code, s_out.strip()) == (0, b"replicated")

        w_code, _w_out = mysql_replication_service.replica.exec_sql(
            "INSERT INTO repl_items (id, label) VALUES (2, 'blocked');"
        )
        assert w_code != 0
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_name", "expected"),
    [
        pytest.param("MYSQL_STARTUP_TIMEOUT", None, "mysql_startup_timeout", 120, id="timeout-default"),
        pytest.param("MYSQL_STARTUP_TIMEOUT", "   ", "mysql_startup_timeout", 120, id="timeout-blank"),
        pytest.param("MYSQL_STARTUP_TIMEOUT", "180", "mysql_startup_timeout", 180, id="timeout-override"),
        pytest.param("MYSQL_SHM_SIZE", None, "mysql_shm_size", None, id="shm-default"),
        pytest.param("MYSQL_SHM_SIZE", " 256m ", "mysql_shm_size", "256m", id="shm-override"),
        pytest.param("MYSQL_MEM_LIMIT", None, "mysql_mem_limit", None, id="mem-default"),
        pytest.param("MYSQL_MEM_LIMIT", " 1g ", "mysql_mem_limit", "1g", id="mem-override"),
        pytest.param("MYSQL_COMMAND", None, "mysql_command", None, id="cmd-default"),
        pytest.param(
            "MYSQL_COMMAND",
            "--slow-query-log=1 --max-connections=200",
            "mysql_command",
            ["--slow-query-log=1", "--max-connections=200"],
            id="cmd-override",
        ),
    ],
)
def test_mysql_tuning_env_fixtures(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_name: str,
    expected: object,
) -> None:
    """Verify MySQL tuning fixtures parse environment overrides and fall back to defaults."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    assert unwrap_fixture(getattr(mysql_mod, fixture_name))() == expected


@pytest.mark.parametrize(
    "raw_timeout",
    [
        pytest.param("0", id="zero"),
        pytest.param("-5", id="negative"),
        pytest.param("abc", id="non-int"),
    ],
)
def test_mysql_startup_timeout_rejects_invalid_env(
    monkeypatch: pytest.MonkeyPatch,
    raw_timeout: str,
) -> None:
    """Verify invalid ``MYSQL_STARTUP_TIMEOUT`` values raise ``ValueError``."""
    monkeypatch.setenv("MYSQL_STARTUP_TIMEOUT", raw_timeout)
    with pytest.raises(ValueError):
        unwrap_fixture(mysql_mod.mysql_startup_timeout)()


@pytest.mark.parametrize(
    "bad_timeout",
    [
        pytest.param(0, id="zero"),
        pytest.param(-5, id="negative"),
        pytest.param(True, id="bool-true"),
        pytest.param(False, id="bool-false"),
    ],
)
def test_provide_mysql_service_rejects_invalid_timeout(bad_timeout: Any) -> None:
    """Verify ``provide_mysql_service`` rejects zero, negative, and boolean ``timeout`` values."""
    mock_docker = MagicMock()
    with (
        pytest.raises(ValueError, match="positive integer"),
        provide_mysql_service(
            docker_service=mock_docker,
            image="mysql:8.4",
            name="mysql-8.4",
            isolation_level="database",
            platform=None,
            user="app",
            password="pw",
            root_password="pw",
            database="db",
            timeout=bad_timeout,
        ),
    ):
        pass
    mock_docker.run.assert_not_called()


@pytest.mark.parametrize(
    ("service_fixture", "is_legacy", "is_replication"),
    [
        pytest.param("mysql_service", False, False, id="mysql_service"),
        pytest.param("mysql_56_service", True, False, id="mysql_56_service"),
        pytest.param("mysql_2610_service", False, False, id="mysql_2610_service"),
        pytest.param("mysql_replication_service", False, True, id="mysql_replication_service"),
    ],
)
def test_mysql_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    service_fixture: str,
    is_legacy: bool,
    is_replication: bool,
) -> None:
    """Verify tuning options and ``init_sql`` normalize and forward through providers and versioned fixtures."""
    monkeypatch.setattr(mysql_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mysql_mod, "tcp_port_open", lambda *_a, **_kw: True)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(helpers.tempfile, "tempdir", str(tmp_path))

    mock_container = MagicMock()
    mock_container.id = None
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    mock_docker = MagicMock()
    mock_docker.temp_dir = tmp_path
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=33306,
        container=mock_container,
    )

    readonly_env = MappingProxyType({"TZ": "UTC"})
    with provide_mysql_service(
        docker_service=mock_docker,
        image="mysql:26.10",
        name="mysql-26.10",
        isolation_level="database",
        platform=None,
        user="app",
        password="secret",
        root_password="secret",
        database="db",
        command=("--slow-query-log=1", "--max-connections=100"),
        env=readonly_env,
        shm_size="256m",
        mem_limit="1g",
        tmpfs={"/var/lib/mysql": "size=128m"},
        init_sql="CREATE TABLE tuned (id INT);",
        timeout=240,
    ):
        pass

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["command"] == ["--performance-schema=ON", "--slow-query-log=1", "--max-connections=100"]
    assert type(run_kwargs["env"]) is dict
    assert run_kwargs["env"]["TZ"] == "UTC"
    assert run_kwargs["shm_size"] == "256m"
    assert run_kwargs["mem_limit"] == "1g"
    assert run_kwargs["tmpfs"] == {"/var/lib/mysql": "size=128m"}
    assert run_kwargs["timeout"] == 240
    assert any("CREATE TABLE tuned (id INT);" in call.args[0][-1] for call in mock_container.exec_run.call_args_list)

    harness = _make_fake_mysql_replication_harness(tmp_path)
    with provide_mysql_replication_service(
        harness.docker_service,
        image="mysql:26.10",
        name="mysql-repl-tuned",
        env=readonly_env,
        shm_size="256m",
        mem_limit="1g",
        tmpfs={"/var/lib/mysql": "size=128m"},
        init_sql="CREATE TABLE repl_tuned (id INT);",
        timeout=240,
    ):
        pass
    for call_kwargs in harness.run_calls:
        assert call_kwargs["shm_size"] == "256m"
        assert call_kwargs["mem_limit"] == "1g"
        assert call_kwargs["tmpfs"] == {"/var/lib/mysql": "size=128m"}
        assert call_kwargs["timeout"] == 240
        assert type(call_kwargs["env"]) is dict
        assert call_kwargs["env"]["TZ"] == "UTC"

    captured: dict[str, Any] = {}

    @contextmanager
    def _spy_provide(**kwargs: Any) -> Generator[str, None, None]:
        captured.update(kwargs)
        yield "service"

    monkeypatch.setattr(
        mysql_mod,
        "provide_mysql_replication_service" if is_replication else "provide_mysql_service",
        _spy_provide,
    )
    request = MagicMock()
    request._fixturemanager.getfixturedefs.return_value = [SimpleNamespace(func=mysql_mod.platform)]
    fixture_fn = unwrap_fixture(getattr(mysql_mod, service_fixture))

    if is_replication:
        gen = fixture_fn(
            request,
            MagicMock(),
            "database",
            "mysql:26.10",
            "app",
            "pw",
            "rootpw",
            "db",
            43306,
            43307,
            240,
            "256m",
            "1g",
            {"/var/lib/mysql": "size=128m"},
            readonly_env,
            "SELECT 1;",
        )
        assert next(gen) == "service"
        assert "command" not in captured
    elif is_legacy:
        gen = fixture_fn(
            MagicMock(),
            "database",
            "linux/x86_64",
            "app",
            "pw",
            "rootpw",
            "db",
            None,
            240,
            "256m",
            "1g",
            {"/var/lib/mysql": "size=128m"},
            readonly_env,
            ("--slow-query-log=1",),
            "SELECT 1;",
        )
        assert next(gen) == "service"
        assert captured["command"] == ("--slow-query-log=1",)
    elif service_fixture == "mysql_service":
        gen = fixture_fn(
            request,
            MagicMock(),
            "database",
            "mysql:8.4",
            "app",
            "pw",
            "rootpw",
            "db",
            None,
            240,
            "256m",
            "1g",
            {"/var/lib/mysql": "size=128m"},
            readonly_env,
            ("--slow-query-log=1",),
            "SELECT 1;",
        )
        assert next(gen) == "service"
        assert captured["command"] == ("--slow-query-log=1",)
    else:
        gen = fixture_fn(
            request,
            MagicMock(),
            "database",
            "app",
            "pw",
            "rootpw",
            "db",
            None,
            240,
            "256m",
            "1g",
            {"/var/lib/mysql": "size=128m"},
            readonly_env,
            ("--slow-query-log=1",),
            "SELECT 1;",
        )
        assert next(gen) == "service"
        assert captured["command"] == ("--slow-query-log=1",)

    assert captured["timeout"] == 240
    assert captured["shm_size"] == "256m"
    assert captured["mem_limit"] == "1g"
    assert captured["tmpfs"] == {"/var/lib/mysql": "size=128m"}
    assert captured["env"] is readonly_env
    assert captured["init_sql"] == "SELECT 1;"
