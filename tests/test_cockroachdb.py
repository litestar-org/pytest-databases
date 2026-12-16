"""Tests for CockroachDB container service fixtures."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import APIError

from pytest_databases.docker import cockroachdb
from pytest_databases.docker.cockroachdb import (
    DEFAULT_COCKROACHDB_STARTUP_TIMEOUT,
    CockroachDBService,
    _prepare_database,
    cockroachdb_connection,
    cockroachdb_driver_opts,
    cockroachdb_startup_timeout,
    exec_cockroach_sql,
    provide_cockroachdb_service,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from _pytest.pytester import Pytester


def test_plugin_imports_without_psycopg(pytester: Pytester) -> None:
    """Verify cockroachdb plugin imports cleanly without psycopg installed."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.cockroachdb",
        ("psycopg",),
        expected_attrs=("CockroachDBService", "provide_cockroachdb_service", "cockroachdb_service"),
    )


def test_cockroachdb_deprecated_connection_shim() -> None:
    """Verify cockroachdb_connection emits DeprecationWarning and lazily connects with driver_opts."""
    mock_psycopg = MagicMock()
    mock_conn = MagicMock()
    mock_psycopg.connect.return_value.__enter__.return_value = mock_conn
    service = CockroachDBService(
        host="127.0.0.1",
        port=26257,
        container=MagicMock(),
        database="pytest_databases",
        driver_opts={"sslmode": "disable"},
    )
    assert unwrap_fixture(cockroachdb_driver_opts)() == {"sslmode": "disable"}

    with (
        patch("importlib.import_module", return_value=mock_psycopg) as mock_import,
        pytest.warns(DeprecationWarning, match="cockroachdb_connection") as record,
    ):
        conn_gen = unwrap_fixture(cockroachdb_connection)(service, service.driver_opts)
        assert next(conn_gen) is mock_conn
        with pytest.raises(StopIteration):
            next(conn_gen)

    assert len(record) == 1
    assert record[0].filename == cockroachdb.__file__
    mock_import.assert_called_once_with("psycopg")
    mock_psycopg.connect.assert_called_once_with(
        "postgresql://root@127.0.0.1:26257/pytest_databases?sslmode=disable",
    )


def test_service_fixture(pytester: Pytester) -> None:
    """Verify cockroachdb_service executes SQL via the in-container cockroach CLI."""
    pytester.makepyfile("""
    pytest_plugins = ["pytest_databases.docker.cockroachdb"]

    def run_cockroach(service, sql, database=None):
        result = service.container.exec_run([
            "cockroach",
            "sql",
            "--insecure",
            "--host=localhost:26257",
            f"--database={database or service.database}",
            "--format=tsv",
            "-e",
            sql,
        ])
        assert result.exit_code == 0, result.output.decode(errors="replace")
        return [line.strip() for line in result.output.decode().splitlines() if line.strip()]

    def test(cockroachdb_service):
        assert cockroachdb_service.driver_opts == {"sslmode": "disable"}
        rows = run_cockroach(cockroachdb_service, "SELECT 1")
        assert rows[-1] == "1"
        run_cockroach(cockroachdb_service, "CREATE TABLE IF NOT EXISTS simple_table (the_value INT)")
        run_cockroach(cockroachdb_service, "INSERT INTO simple_table VALUES (1)")
        rows = run_cockroach(cockroachdb_service, "SELECT the_value FROM simple_table")
        assert rows[-1] == "1"
        run_cockroach(cockroachdb_service, "DROP TABLE simple_table")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_xdist_isolate_database(pytester: Pytester) -> None:
    """Verify cockroachdb_service isolates databases per pytest-xdist worker."""
    pytester.makepyfile("""
    pytest_plugins = ["pytest_databases.docker.cockroachdb"]

    def run_cockroach(service, sql):
        result = service.container.exec_run([
            "cockroach",
            "sql",
            "--insecure",
            "--host=localhost:26257",
            f"--database={service.database}",
            "-e",
            sql,
        ])
        assert result.exit_code == 0, result.output.decode(errors="replace")

    def test_one(cockroachdb_service):
        run_cockroach(cockroachdb_service, "CREATE TABLE foo (the_value INT)")

    def test_two(cockroachdb_service):
        run_cockroach(cockroachdb_service, "CREATE TABLE foo (the_value INT)")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "-vv")
    result.assert_outcomes(passed=2)


def test_xdist_isolate_server(pytester: Pytester) -> None:
    """Verify cockroachdb_service isolates server containers per pytest-xdist worker."""
    pytester.makepyfile("""
    import pytest

    pytest_plugins = ["pytest_databases.docker.cockroachdb"]

    @pytest.fixture(scope="session")
    def xdist_cockroachdb_isolation_level():
        return "server"

    def run_cockroach(service, sql, database=None):
        result = service.container.exec_run([
            "cockroach",
            "sql",
            "--insecure",
            "--host=localhost:26257",
            f"--database={database or service.database}",
            "-e",
            sql,
        ])
        assert result.exit_code == 0, result.output.decode(errors="replace")

    def test_one(cockroachdb_service):
        run_cockroach(cockroachdb_service, "CREATE DATABASE db_test", database="defaultdb")

    def test_two(cockroachdb_service):
        run_cockroach(cockroachdb_service, "CREATE DATABASE db_test", database="defaultdb")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "-vv")
    result.assert_outcomes(passed=2)


@pytest.mark.parametrize(
    ("worker_num", "isolation_level", "expected_name", "expected_db"),
    [
        (None, "database", "cockroachdb", "pytest_databases"),
        (1, "database", "cockroachdb", "pytest_databases_1"),
        (2, "server", "cockroachdb_2", "pytest_databases"),
    ],
)
def test_provide_cockroachdb_service_and_helpers(
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int | None,
    isolation_level: str,
    expected_name: str,
    expected_db: str,
) -> None:
    """Verify provide_cockroachdb_service xdist modes, readiness check, and retry exhaustion."""
    monkeypatch.setattr("pytest_databases.docker.cockroachdb.time.sleep", lambda _s: None)
    monkeypatch.setattr("pytest_databases.docker.cockroachdb.get_xdist_worker_num", lambda: worker_num)
    port_states = iter([False, True])
    monkeypatch.setattr(
        "pytest_databases.docker.cockroachdb.tcp_port_open",
        lambda *_a, **_kw: next(port_states, True),
    )
    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    svc_container = ServiceContainer(host="127.0.0.1", port=26257, container=mock_container)
    mock_docker.run.return_value.__enter__.return_value = svc_container

    caller_opts = {"sslmode": "disable", "connect_timeout": "5"}
    with provide_cockroachdb_service(
        docker_service=mock_docker,
        isolation_level=isolation_level,  # type: ignore[arg-type]
        driver_opts=caller_opts,
        image="cockroachdb/cockroach:latest",
    ) as service:
        assert service.database == expected_db
        assert service.user == "root"
        assert service.driver_opts == caller_opts
        assert service.driver_opts is not caller_opts

    check = mock_docker.run.call_args.kwargs["check"]
    assert mock_docker.run.call_args.kwargs["name"] == expected_name
    assert mock_docker.run.call_args.kwargs["pause"] == pytest.approx(0.5)
    assert check(svc_container) is False
    assert check(svc_container) is True

    mock_container.exec_run.side_effect = APIError("boom")
    code, out = exec_cockroach_sql(mock_container, "SELECT 1", database="defaultdb")
    assert code == -1
    assert b"boom" in out

    mock_container.exec_run.side_effect = None
    mock_container.exec_run.return_value = MagicMock(exit_code=1, output=b"not ready")
    with pytest.raises(RuntimeError, match="could not be prepared"):
        _prepare_database(mock_container, "test_db")


@pytest.mark.parametrize(
    ("host", "user", "database", "driver_opts", "expected_dsn", "expected_config"),
    [
        pytest.param(
            "127.0.0.1",
            "root",
            "pytest",
            {"sslmode": "disable"},
            "postgresql://root@127.0.0.1:26257/pytest?sslmode=disable",
            {"host": "127.0.0.1", "port": 26257, "user": "root", "database": "pytest", "sslmode": "disable"},
            id="default",
        ),
        pytest.param(
            "127.0.0.1",
            "root",
            "pytest",
            {},
            "postgresql://root@127.0.0.1:26257/pytest",
            {"host": "127.0.0.1", "port": 26257, "user": "root", "database": "pytest"},
            id="empty-driver-opts",
        ),
        pytest.param(
            "127.0.0.1",
            "root",
            "pytest",
            {"sslmode": "disable", "application_name": "pt test"},
            "postgresql://root@127.0.0.1:26257/pytest?sslmode=disable&application_name=pt+test",
            {
                "host": "127.0.0.1",
                "port": 26257,
                "user": "root",
                "database": "pytest",
                "sslmode": "disable",
                "application_name": "pt test",
            },
            id="multi-driver-opts",
        ),
        pytest.param(
            "::1",
            "root",
            "pytest",
            {"sslmode": "disable"},
            "postgresql://root@[::1]:26257/pytest?sslmode=disable",
            {"host": "::1", "port": 26257, "user": "root", "database": "pytest", "sslmode": "disable"},
            id="ipv6",
        ),
        pytest.param(
            "127.0.0.1",
            "ro user",
            "db/1",
            {"sslmode": "disable"},
            "postgresql://ro%20user@127.0.0.1:26257/db%2F1?sslmode=disable",
            {"host": "127.0.0.1", "port": 26257, "user": "ro user", "database": "db/1", "sslmode": "disable"},
            id="url-encoded-user-db",
        ),
    ],
)
def test_cockroachdb_service_dsn_and_connection_config(
    host: str,
    user: str,
    database: str,
    driver_opts: dict[str, str],
    expected_dsn: str,
    expected_config: dict[str, object],
) -> None:
    """Verify CockroachDBService exposes PostgreSQL-wire dsn and connection_config safely."""
    service = CockroachDBService(
        host=host,
        port=26257,
        container=MagicMock(),
        database=database,
        driver_opts=driver_opts,
        user=user,
    )
    assert service.dsn == expected_dsn
    assert service.connection_config == expected_config


def test_cockroachdb_service_url() -> None:
    """Verify ``CockroachDBService.url`` merges or omits ``driver_opts`` and customizes scheme/query."""
    service = CockroachDBService(
        host="127.0.0.1",
        port=26257,
        container=MagicMock(),
        database="appdb",
        driver_opts={"sslmode": "disable"},
        user="root",
    )
    assert service.url() == "postgresql://root@127.0.0.1:26257/appdb?sslmode=disable"
    assert (
        service.url("cockroachdb+psycopg", query={"application_name": "suite"})
        == "cockroachdb+psycopg://root@127.0.0.1:26257/appdb?sslmode=disable&application_name=suite"
    )
    assert (
        service.url("postgresql+asyncpg", include_driver_opts=False)
        == "postgresql+asyncpg://root@127.0.0.1:26257/appdb"
    )
    assert (
        service.url("postgresql+asyncpg", include_driver_opts=False, query={"ssl": "disable"})
        == "postgresql+asyncpg://root@127.0.0.1:26257/appdb?ssl=disable"
    )


@pytest.mark.parametrize(
    ("sql", "database_override", "expected_db_flag"),
    [
        pytest.param("SELECT 42", None, "--database=pytest_gw1", id="default-database"),
        pytest.param("SHOW DATABASES", "defaultdb", "--database=defaultdb", id="explicit-database"),
    ],
)
def test_cockroachdb_service_exec_sql_and_public_helper(
    sql: str,
    database_override: str | None,
    expected_db_flag: str,
) -> None:
    """Verify CockroachDBService.exec_sql delegates to public exec_cockroach_sql."""
    assert "exec_cockroach_sql" in cockroachdb.__all__

    container = MagicMock()
    container.exec_run.return_value = MagicMock(exit_code=0, output=b"42\n")
    service = CockroachDBService(
        host="127.0.0.1",
        port=26257,
        container=container,
        database="pytest_gw1",
    )

    code, output = service.exec_sql(sql, database=database_override)
    assert (code, output) == (0, b"42\n")
    cmd = container.exec_run.call_args.args[0]
    assert expected_db_flag in cmd
    assert cmd[-1] == sql

    container.exec_run.side_effect = APIError("boom")
    err_code, err_out = service.exec_sql("SELECT 1")
    assert err_code == -1
    assert b"boom" in err_out


def test_cockroachdb_all_fixtures_inprocess(monkeypatch: pytest.MonkeyPatch, pytester: Pytester) -> None:
    """Exercise all CockroachDB session fixtures in-process with a mocked provide_cockroachdb_service."""
    for var in (
        "COCKROACHDB_STARTUP_TIMEOUT",
        "COCKROACHDB_PORT",
        "COCKROACHDB_SHM_SIZE",
        "COCKROACHDB_MEM_LIMIT",
        "COCKROACHDB_COMMAND",
        "COCKROACHDB_PLATFORM",
    ):
        monkeypatch.delenv(var, raising=False)
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest
    from pytest_databases.docker import cockroachdb as crdb_mod
    from pytest_databases.docker.cockroachdb import CockroachDBService

    pytest_plugins = ["pytest_databases.docker.cockroachdb"]

    @pytest.fixture(scope="session")
    def docker_service():
        return MagicMock()

    @contextmanager
    def _fake_provide(**kwargs):
        yield CockroachDBService(
            host="127.0.0.1",
            port=26257,
            container=MagicMock(),
            database="pytest_databases",
            driver_opts=kwargs["driver_opts"],
        )

    def test_all(request):
        none_fixtures = {
            "cockroachdb_command",
            "cockroachdb_env",
            "cockroachdb_mem_limit",
            "cockroachdb_platform",
            "cockroachdb_port",
            "cockroachdb_shm_size",
            "cockroachdb_tmpfs",
        }
        with patch.object(crdb_mod, "provide_cockroachdb_service", _fake_provide):
            for name in crdb_mod.__all__:
                if name.isupper() or name in {
                    "CockroachDBService",
                    "cockroachdb_connection",
                    "exec_cockroach_sql",
                    "provide_cockroachdb_service",
                }:
                    continue
                value = request.getfixturevalue(name)
                if name == "cockroachdb_startup_timeout":
                    assert value == 60
                elif name in none_fixtures:
                    assert value is None
                else:
                    assert value is not None
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("env_value", "expected"),
    [
        pytest.param(None, 60, id="unset"),
        pytest.param("   ", 60, id="blank"),
        pytest.param("120", 120, id="positive-int"),
        pytest.param("0", ValueError, id="zero"),
        pytest.param("-5", ValueError, id="negative"),
        pytest.param("abc", ValueError, id="non-int"),
    ],
)
def test_cockroachdb_startup_timeout_fixture_and_validation(
    monkeypatch: pytest.MonkeyPatch,
    env_value: str | None,
    expected: int | type[ValueError],
) -> None:
    """Verify cockroachdb_startup_timeout honors COCKROACHDB_STARTUP_TIMEOUT and rejects invalid values."""
    assert DEFAULT_COCKROACHDB_STARTUP_TIMEOUT == 60
    if env_value is None:
        monkeypatch.delenv("COCKROACHDB_STARTUP_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("COCKROACHDB_STARTUP_TIMEOUT", env_value)

    if isinstance(expected, type):
        with pytest.raises(expected):
            unwrap_fixture(cockroachdb_startup_timeout)()
    else:
        assert unwrap_fixture(cockroachdb_startup_timeout)() == expected


@pytest.mark.parametrize(
    ("timeout", "should_raise"),
    [
        pytest.param(90, False, id="positive"),
        pytest.param(0, True, id="zero"),
        pytest.param(-1, True, id="negative"),
        pytest.param(True, True, id="bool-true"),
        pytest.param(False, True, id="bool-false"),
    ],
)
def test_provide_cockroachdb_service_timeout_validation(
    monkeypatch: pytest.MonkeyPatch,
    timeout: int,
    should_raise: bool,
) -> None:
    """Verify provide_cockroachdb_service validates timeout and forwards it to docker_service.run."""
    monkeypatch.setattr("pytest_databases.docker.cockroachdb.time.sleep", lambda _s: None)
    monkeypatch.setattr("pytest_databases.docker.cockroachdb.get_xdist_worker_num", lambda: None)
    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=26257,
        container=mock_container,
    )

    if should_raise:
        with (
            pytest.raises(ValueError, match="positive integer"),
            provide_cockroachdb_service(
                docker_service=mock_docker,
                isolation_level="database",
                driver_opts={"sslmode": "disable"},
                image="cockroachdb/cockroach:latest",
                timeout=timeout,
            ),
        ):
            pass
        mock_docker.run.assert_not_called()
    else:
        with provide_cockroachdb_service(
            docker_service=mock_docker,
            isolation_level="database",
            driver_opts={"sslmode": "disable"},
            image="cockroachdb/cockroach:latest",
            timeout=timeout,
        ):
            pass
        assert mock_docker.run.call_args.kwargs["timeout"] == timeout


@pytest.mark.parametrize(
    (
        "env_overrides",
        "command_override",
        "tmpfs_override",
        "env_override",
        "expected_port",
        "expected_shm",
        "expected_mem",
        "expected_cmd",
        "expected_platform",
    ),
    [
        pytest.param(
            {},
            None,
            None,
            None,
            None,
            None,
            None,
            "start-single-node --insecure",
            None,
            id="defaults-none",
        ),
        pytest.param(
            {
                "COCKROACHDB_PORT": " ",
                "COCKROACHDB_SHM_SIZE": " ",
                "COCKROACHDB_MEM_LIMIT": "",
                "COCKROACHDB_COMMAND": "   ",
                "COCKROACHDB_PLATFORM": "",
            },
            None,
            None,
            None,
            None,
            None,
            None,
            "start-single-node --insecure",
            None,
            id="blank-env",
        ),
        pytest.param(
            {
                "COCKROACHDB_PORT": "26258",
                "COCKROACHDB_SHM_SIZE": " 512m ",
                "COCKROACHDB_MEM_LIMIT": " 2g ",
                "COCKROACHDB_COMMAND": 'start-single-node --insecure "--max-sql-memory=25%"',
                "COCKROACHDB_PLATFORM": " linux/amd64 ",
            },
            None,
            {"/cockroach/cockroach-data": "size=256m"},
            MappingProxyType({"COCKROACH_SKIP_ENABLING_DIAGNOSTIC_REPORTING": "true"}),
            26258,
            "512m",
            "2g",
            ["start-single-node", "--insecure", "--max-sql-memory=25%"],
            "linux/amd64",
            id="env-parsed",
        ),
        pytest.param(
            {},
            ("start-single-node", "--insecure", "--max-sql-memory=25%"),
            None,
            None,
            None,
            None,
            None,
            ["start-single-node", "--insecure", "--max-sql-memory=25%"],
            None,
            id="tuple-command-normalized",
        ),
        pytest.param(
            {},
            "start-single-node --insecure --cache=25%",
            None,
            None,
            None,
            None,
            None,
            "start-single-node --insecure --cache=25%",
            None,
            id="str-command-preserved",
        ),
    ],
)
def test_cockroachdb_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    env_overrides: dict[str, str],
    command_override: str | Sequence[str] | None,
    tmpfs_override: dict[str, str] | None,
    env_override: Mapping[str, str] | None,
    expected_port: int | None,
    expected_shm: str | None,
    expected_mem: str | None,
    expected_cmd: str | list[str],
    expected_platform: str | None,
) -> None:
    """Verify CockroachDB tuning env parsing, command normalization, and docker_service.run forwarding."""
    for var in (
        "COCKROACHDB_PORT",
        "COCKROACHDB_SHM_SIZE",
        "COCKROACHDB_MEM_LIMIT",
        "COCKROACHDB_COMMAND",
        "COCKROACHDB_PLATFORM",
    ):
        monkeypatch.delenv(var, raising=False)
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr("pytest_databases.docker.cockroachdb.get_xdist_worker_num", lambda: None)

    resolved_port = unwrap_fixture(cockroachdb.cockroachdb_port)()
    resolved_shm = unwrap_fixture(cockroachdb.cockroachdb_shm_size)()
    resolved_mem = unwrap_fixture(cockroachdb.cockroachdb_mem_limit)()
    resolved_cmd = unwrap_fixture(cockroachdb.cockroachdb_command)()
    resolved_platform = unwrap_fixture(cockroachdb.cockroachdb_platform)()
    assert resolved_port == expected_port
    assert resolved_shm == expected_shm
    assert resolved_mem == expected_mem
    assert resolved_platform == expected_platform
    assert unwrap_fixture(cockroachdb.cockroachdb_tmpfs)() is None
    assert unwrap_fixture(cockroachdb.cockroachdb_env)() is None
    if env_overrides.get("COCKROACHDB_COMMAND", "").strip():
        assert resolved_cmd == expected_cmd
    else:
        assert resolved_cmd is None

    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=expected_port or 26257,
        container=mock_container,
    )

    effective_cmd_arg = command_override if command_override is not None else resolved_cmd
    service_gen = unwrap_fixture(cockroachdb.cockroachdb_service)(
        mock_docker,
        "database",
        {"sslmode": "disable"},
        "cockroachdb/cockroach:latest",
        60,
        resolved_port,
        effective_cmd_arg,
        tmpfs_override,
        resolved_shm,
        resolved_mem,
        env_override,
        resolved_platform,
    )
    svc = next(service_gen)
    assert svc.database == "pytest_databases"
    with pytest.raises(StopIteration):
        next(service_gen)

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["pause"] == pytest.approx(0.5)
    assert run_kwargs["host_port"] == expected_port
    assert run_kwargs["command"] == expected_cmd
    assert type(run_kwargs["command"]) is type(expected_cmd)
    assert run_kwargs["shm_size"] == expected_shm
    assert run_kwargs["mem_limit"] == expected_mem
    assert run_kwargs["tmpfs"] == tmpfs_override
    assert run_kwargs["platform"] == expected_platform
    if env_override is not None:
        assert type(run_kwargs["env"]) is dict
        assert run_kwargs["env"] == dict(env_override)
    else:
        assert run_kwargs["env"] is None
