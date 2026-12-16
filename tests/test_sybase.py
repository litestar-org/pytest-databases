"""Unit tests for SAP Sybase ASE container fixtures and CLI helpers."""

from __future__ import annotations

import configparser
import tempfile
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from docker.errors import DockerException

import pytest_databases.docker.sybase as sybase_mod
from pytest_databases._service import ServiceReadinessTimeoutError
from pytest_databases.docker.sybase import (
    DEFAULT_SYBASE_FREETDS_SECTION,
    DEFAULT_SYBASE_IMAGE,
    SYBASE_DATABASE,
    SYBASE_PASSWORD,
    SYBASE_USER,
    SybaseService,
    _is_sybase_ready,
    _resolve_sybase_database,
    _sybase_startup_timeout_error,
    configure_sybase_monitoring,
    create_worker_database,
    exec_isql,
    provide_sybase_service,
    sybase_freetds_alias,
    validate_sybase_database_name,
)
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from pytest_databases.types import XdistIsolationLevel

ISQL_SELECT_OUTPUT = b"        4242 \n\n(1 row affected)\n"
ISQL_SERVER_ERROR = (
    b"Msg 208, Level 16, State 1:\n"
    b"Server 'MYSYBASE', Line 1:\n"
    b"nosuch not found. Specify owner.objectname or use sp_help to check whether the object exists.\n"
)
ISQL_CREATE_DATABASE_ERROR = (
    b"CREATE DATABASE: allocating 512 logical pages (8.0 megabytes) on disk 'master'.\n"
    b"Msg 1810, Level 16, State 1:\n"
    b"Server 'MYSYBASE', Line 3:\n"
    b"CREATE DATABASE failed because of incorrectly specified or unavailable space.\n"
)
ISQL_LOCALIZATION_ERROR = (
    b"\n\nThe context allocation routine failed when it tried to load localization files!!\n"
    b"Cannot access the sybase home directory, please check environment variable SYBASE or ~sybase\n"
)


def test_plugin_imports_without_sybase_clients(pytester: pytest.Pytester) -> None:
    """Verify sybase module loads without requiring pymssql or other drivers."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.sybase",
        ("pymssql", "_mssql"),
        expected_attrs=("SybaseService",),
    )


def test_sybase_service_dataclass_properties() -> None:
    """Verify SybaseService properties generate expected connection dicts and DSN."""
    fake_container = MagicMock()
    service = SybaseService(
        container=fake_container,
        host="127.0.0.1",
        port=5000,
        user="sa",
        password="myPassword",
        database="testdb",
    )
    assert service.connection_config == {
        "server": "127.0.0.1",
        "port": 5000,
        "user": "sa",
        "password": "myPassword",
        "database": "testdb",
        "autocommit": True,
    }
    assert "DRIVER={FreeTDS}" in service.dsn
    assert "TDS_Version=5.0" in service.dsn
    assert "SERVER=127.0.0.1" in service.dsn
    assert "PORT=5000" in service.dsn


def test_sybase_validate_database_name() -> None:
    """Verify Sybase database name validation rules."""
    assert validate_sybase_database_name("valid_db") == "valid_db"
    assert validate_sybase_database_name("a" * 30) == "a" * 30


@pytest.mark.parametrize("name", ["1_starts_with_number", "a" * 31, "invalid-hyphen", "trailing_newline\n"])
def test_sybase_validate_database_name_rejects(name: str) -> None:
    """Verify invalid identifiers, including over-long and newline-terminated names, are rejected."""
    with pytest.raises(ValueError, match="Invalid Sybase database name"):
        validate_sybase_database_name(name)


def test_sybase_exec_isql_command_construction() -> None:
    """Verify exec_isql sources the image environment and runs isql against the local port with server errors."""
    fake_container = MagicMock()
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=ISQL_SELECT_OUTPUT)

    exit_code, output = exec_isql(fake_container, "SELECT 4242", database="master", user="sa", password="myPassword")

    assert (exit_code, output) == (0, ISQL_SELECT_OUTPUT)
    command = fake_container.exec_run.call_args.args[0]
    assert command[:2] == ["sh", "-c"]
    script = command[2]
    assert ". /opt/sybase/SYBASE.sh" in script
    assert "-S 127.0.0.1:5000 -U sa -P myPassword -D master -w 2048 --retserverror -b" in script
    assert "printf '%s\\n' 'SELECT 4242\ngo' | $bin" in script
    assert "<<'EOF'" not in script
    assert "sqsh" not in script

    exec_isql(fake_container, "SELECT 'EOF'\nEOF\n; id")
    eof_script = fake_container.exec_run.call_args.args[0][2]
    assert "<<'EOF'" not in eof_script
    assert "printf '%s\\n'" in eof_script


@pytest.mark.parametrize(
    ("exit_code", "output", "expected_code"),
    [
        (0, ISQL_SELECT_OUTPUT, 0),
        (0, ISQL_SERVER_ERROR, 1),
        (0, ISQL_LOCALIZATION_ERROR, 1),
        (0, b"Msg 5701, Level 10, State 1:\nChanged database context to 'master'.\n", 0),
        (2, ISQL_SERVER_ERROR + b"Msg\t208\n", 2),
        (255, b"CT-LIBRARY error:\n\tct_connect(): protocol specific layer: external error.\n", 255),
    ],
)
def test_sybase_exec_isql_reports_server_errors(exit_code: int, output: bytes, expected_code: int) -> None:
    """Verify a zero isql exit code is replaced when the output holds a severity 11+ or client library error."""
    fake_container = MagicMock()
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=exit_code, output=output)

    assert exec_isql(fake_container, "SELECT 1") == (expected_code, output)


def test_sybase_create_worker_database() -> None:
    """Verify create_worker_database creates a device next to the master device and a database on it."""
    fake_container = MagicMock()
    fake_container.exec_run.side_effect = [
        SimpleNamespace(exit_code=0, output=b" /opt/sybase/data/master.dat \n\n(1 row affected)\n"),
        SimpleNamespace(exit_code=0, output=b"CREATE DATABASE: allocating 3072 logical pages (48.0 megabytes).\n"),
    ]

    create_worker_database(fake_container, "worker_db")

    script = fake_container.exec_run.call_args_list[1].args[0][2]
    assert (
        "DISK INIT name = '\"'\"'worker_db_dev'\"'\"', physname = '\"'\"'/opt/sybase/data/worker_db.dat'\"'\"', size = '\"'\"'48M'\"'\"'"
        in script
    )
    assert "CREATE DATABASE worker_db ON worker_db_dev = '\"'\"'48M'\"'\"'" in script
    assert "WHERE name = '\"'\"'worker_db'\"'\"')" in script

    long_db = "a" * 30
    fake_container.exec_run.side_effect = [
        SimpleNamespace(exit_code=0, output=b" /opt/sybase/data/master.dat \n"),
        SimpleNamespace(exit_code=0, output=b""),
    ]
    create_worker_database(fake_container, long_db)
    long_script = fake_container.exec_run.call_args_list[3].args[0][2]
    expected_device = f"{'a' * 26}_dev"
    assert len(expected_device) == 30
    assert expected_device in long_script
    assert f"{long_db}_dev" not in long_script


def test_sybase_create_worker_database_failure() -> None:
    """Verify a server error that isql reports with exit code 0 makes create_worker_database raise."""
    fake_container = MagicMock()
    fake_container.exec_run.side_effect = [
        SimpleNamespace(exit_code=0, output=b" /opt/sybase/data/master.dat \n\n(1 row affected)\n"),
        SimpleNamespace(exit_code=0, output=ISQL_CREATE_DATABASE_ERROR),
    ]

    with pytest.raises(RuntimeError, match=r"(?s)Failed to create Sybase database 'failed_db' \(exit 1\).*Msg 1810"):
        create_worker_database(fake_container, "failed_db")


def test_sybase_create_worker_database_retries_when_model_in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify create_worker_database retries when SAP ASE reports model is locked (Msg 1807)."""
    monkeypatch.setattr(sybase_mod.time, "sleep", lambda _delay: None)
    fake_container = MagicMock()
    fake_container.id = "abcdef1234567890"
    model_busy = b"Msg 1807, Level 17, State 1:\nMODEL database in use, cannot create new database.\n"
    fake_container.exec_run.side_effect = [
        SimpleNamespace(exit_code=0, output=b" /opt/sybase/data/master.dat \n\n(1 row affected)\n"),
        SimpleNamespace(exit_code=0, output=model_busy),
        SimpleNamespace(exit_code=0, output=b"CREATE DATABASE: allocating 3072 logical pages (48.0 megabytes).\n"),
    ]

    create_worker_database(fake_container, "worker_db")

    assert fake_container.exec_run.call_count == 3


def test_sybase_create_worker_database_without_master_device() -> None:
    """Verify create_worker_database raises when the master device path cannot be read."""
    fake_container = MagicMock()
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=ISQL_LOCALIZATION_ERROR)

    with pytest.raises(RuntimeError, match="Failed to locate the Sybase master device"):
        create_worker_database(fake_container, "worker_db")


@pytest.mark.parametrize(
    ("exit_code", "output", "ready"),
    [
        (0, ISQL_SELECT_OUTPUT, True),
        (0, b"", False),
        (1, ISQL_SERVER_ERROR, False),
        (0, b"Msg 911, Level 11, State 2:\nServer 'MYSYBASE', Line 1:\n", False),
        (0, b"        14242 \n\n(1 row affected)\n", False),
        (2, ISQL_SELECT_OUTPUT, False),
    ],
)
def test_sybase_readiness_requires_exact_row(exit_code: int, output: bytes, ready: bool) -> None:
    """Verify readiness needs a zero exit code and an output line that is exactly the probe value."""
    assert _is_sybase_ready(exit_code, output) is ready


@pytest.mark.parametrize(
    ("database", "worker_num", "isolation", "expected"),
    [
        ("master", None, "database", "master"),
        ("appdb", None, "database", "appdb"),
        ("master", 0, "database", "pytestdb_0"),
        ("master", 11, "database", "pytestdb_11"),
        ("appdb", 1, "database", "appdb_1"),
        ("master", 1, "server", "master"),
        ("appdb", 1, "server", "appdb"),
    ],
)
def test_sybase_resolve_database(
    database: str, worker_num: int | None, isolation: XdistIsolationLevel, expected: str
) -> None:
    """Verify each xdist worker gets its own database derived from ``sybase_database`` under database isolation."""
    assert _resolve_sybase_database(database, worker_num, isolation) == expected


def test_sybase_resolve_database_rejects_long_worker_name() -> None:
    """Verify the worker suffix is validated against the 30-character ASE identifier limit."""
    with pytest.raises(ValueError, match="at most 30 characters"):
        _resolve_sybase_database("a" * 28, 10, "database")


@pytest.mark.parametrize(
    ("worker_num", "isolation", "name", "transient", "created"),
    [
        (None, "database", "sybase", False, None),
        (2, "database", "sybase", False, "pytestdb_2"),
        (2, "server", "sybase_2", True, None),
    ],
)
def test_provide_sybase_service_lifecycle(
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int | None,
    isolation: XdistIsolationLevel,
    name: str,
    transient: bool,
    created: str | None,
) -> None:
    """Verify container naming, transience, worker database creation, and the readiness check."""
    fake_container = MagicMock()
    fake_container.logs.return_value = b"=============== SYBASE INITIALIZED =========================="
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=ISQL_SELECT_OUTPUT)
    fake_service = SimpleNamespace(host="127.0.0.1", port=5000, container=fake_container)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    container_service = MagicMock()
    container_service.run.return_value = run_ctx
    created_databases: list[str] = []

    monkeypatch.setattr(sybase_mod, "tcp_port_open", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(sybase_mod, "get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr(
        sybase_mod, "create_worker_database", lambda _container, db_name, **_kwargs: created_databases.append(db_name)
    )

    with provide_sybase_service(
        container_service=container_service,
        sybase_image=DEFAULT_SYBASE_IMAGE,
        sybase_user=SYBASE_USER,
        sybase_password=SYBASE_PASSWORD,
        sybase_database=SYBASE_DATABASE,
        sybase_startup_timeout=60,
        xdist_sybase_isolation_level=isolation,
    ) as service:
        assert (service.host, service.port, service.user) == ("127.0.0.1", 5000, "sa")
        assert service.database == (created or "master")

    kwargs = container_service.run.call_args.kwargs
    assert kwargs["container_port"] == 5000
    assert kwargs["name"] == name
    assert kwargs["transient"] is transient
    assert created_databases == ([created] if created else [])

    check_fn = kwargs["check"]
    assert check_fn(fake_service) is True
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=ISQL_SERVER_ERROR)
    assert check_fn(fake_service) is False
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=ISQL_SELECT_OUTPUT)
    fake_container.logs.return_value = b"Starting Sybase ASE..."
    assert check_fn(fake_service) is False
    monkeypatch.setattr(sybase_mod, "tcp_port_open", lambda *_args, **_kwargs: False)
    assert check_fn(fake_service) is False


def test_provide_sybase_service_timeout_diagnostics(monkeypatch: pytest.MonkeyPatch) -> None:
    """Timeout errors from Sybase readiness polling include container diagnostics."""
    fake_container = MagicMock()
    fake_container.logs.return_value = b"=============== SYBASE INITIALIZED =========================="
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"dataserver\nMYSYBASE failed")
    fake_service = SimpleNamespace(host="127.0.0.1", port=5000, container=fake_container)

    def _fail_enter(*_args: object) -> object:
        kwargs = container_service.run.call_args.kwargs
        kwargs["check"](fake_service)
        msg = "Service 'pytest_databases_sybase' failed to come online"
        raise ValueError(msg)

    run_ctx = MagicMock()
    run_ctx.__enter__.side_effect = _fail_enter
    container_service = MagicMock()
    container_service.run.return_value = run_ctx

    monkeypatch.setattr(sybase_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(sybase_mod, "tcp_port_open", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(sybase_mod, "exec_isql", lambda *_args, **_kwargs: (1, b""))

    with (
        pytest.raises(ValueError, match="Last Sybase readiness stage: isql") as exc_info,
        provide_sybase_service(
            container_service=container_service,
            sybase_image=DEFAULT_SYBASE_IMAGE,
            sybase_user=SYBASE_USER,
            sybase_password=SYBASE_PASSWORD,
            sybase_database=SYBASE_DATABASE,
            sybase_startup_timeout=5,
            xdist_sybase_isolation_level="database",
        ),
    ):
        pass

    message = str(exc_info.value)
    assert "=============== SYBASE INITIALIZED ==========================" in message
    assert "MYSYBASE failed" in message


def test_sybase_service_live(pytester: pytest.Pytester) -> None:
    """Start Sybase ASE without xdist and run SQL through the in-container isql."""
    pytester.makepyfile("""
    from pytest_databases.docker.sybase import SybaseService

    pytest_plugins = ["pytest_databases.docker.sybase"]


    def test_query(sybase_service: SybaseService) -> None:
        assert sybase_service.database == "master"
        code, output = sybase_service.exec_sql("SELECT 6 * 7")
        assert code == 0
        assert "42" in output.decode().split()
        code, output = sybase_service.exec_sql("SELECT * FROM missing_table")
        assert code != 0
        assert b"Msg 208, Level 16" in output
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", timeout=900)
    result.assert_outcomes(passed=1)


def test_sybase_service_live_database_isolation(pytester: pytest.Pytester) -> None:
    """Start one Sybase ASE container for two xdist workers and check each worker uses its own database."""
    pytester.makepyfile("""
    from pytest_databases.docker.sybase import SybaseService
    from pytest_databases.helpers import get_xdist_worker_num

    pytest_plugins = ["pytest_databases.docker.sybase"]


    def _assert_worker_database(sybase_service: SybaseService) -> None:
        expected = f"pytestdb_{get_xdist_worker_num()}"
        assert sybase_service.database == expected
        code, output = sybase_service.exec_sql("SELECT db_name()")
        assert code == 0, output
        assert expected in output.decode().split()
        code, output = sybase_service.exec_sql(
            "CREATE TABLE worker_rows (id int)\\ngo\\nINSERT INTO worker_rows VALUES (42)\\ngo\\n"
            "SELECT count(*) FROM worker_rows"
        )
        assert code == 0, output
        assert "1" in output.decode().split()


    def test_one(sybase_service: SybaseService) -> None:
        _assert_worker_database(sybase_service)


    def test_two(sybase_service: SybaseService) -> None:
        _assert_worker_database(sybase_service)
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", timeout=900)
    result.assert_outcomes(passed=2)


def test_sybase_all_fixtures_inprocess(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Sybase config and service fixtures execute in-process with mocked provider."""
    for env_var in (
        "SYBASE_IMAGE",
        "SYBASE_USER",
        "SYBASE_PASSWORD",
        "SYBASE_DATABASE",
        "SYBASE_STARTUP_TIMEOUT",
        "SYBASE_ENABLE_MONITORING",
        "SYBASE_PORT",
        "SYBASE_SHM_SIZE",
        "SYBASE_MEM_LIMIT",
        "SYBASE_COMMAND",
        "SYBASE_PLATFORM",
    ):
        monkeypatch.delenv(env_var, raising=False)
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest
    from pytest_databases.docker import sybase as sybase_mod

    pytest_plugins = ["pytest_databases.docker.sybase"]

    @pytest.fixture(scope="session")
    def container_service() -> MagicMock:
        return MagicMock()

    def test_fixtures(request: pytest.FixtureRequest) -> None:
        mock_svc = MagicMock()
        captured_kwargs: dict[str, object] = {}

        @contextmanager
        def fake_svc(*args, **kwargs):
            captured_kwargs.update(kwargs)
            yield mock_svc

        nullable_defaults = {
            "sybase_port",
            "sybase_shm_size",
            "sybase_mem_limit",
            "sybase_tmpfs",
            "sybase_env",
            "sybase_command",
            "sybase_platform",
        }
        skip_exports = {
            "SybaseService",
            "configure_sybase_monitoring",
            "create_worker_database",
            "exec_isql",
            "provide_sybase_service",
            "sybase_freetds_alias",
            "validate_sybase_database_name",
        }
        with patch("pytest_databases.docker.sybase.provide_sybase_service", side_effect=fake_svc):
            for name in sybase_mod.__all__:
                if name.isupper() or name in skip_exports:
                    continue
                value = request.getfixturevalue(name)
                if name in nullable_defaults:
                    assert value is None
                elif name == "sybase_startup_timeout":
                    assert value == 300
                elif name == "sybase_enable_monitoring":
                    assert value is False
                elif name == "sybase_service":
                    assert value is mock_svc
                else:
                    assert value is not None
            assert captured_kwargs["shm_size"] is None
            assert captured_kwargs["mem_limit"] is None
            assert captured_kwargs["tmpfs"] is None
            assert captured_kwargs["env"] is None
            assert captured_kwargs["command"] is None
            assert captured_kwargs["platform"] is None
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize("grant_to", [None, "sa", "app_monitor"])
def test_configure_sybase_monitoring_and_grant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    grant_to: str | None,
) -> None:
    """Verify configure_sybase_monitoring runs MDA sp_configure once per container and grants mon_role to non-sa."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    scripts: list[str] = []
    fake_container = MagicMock()
    fake_container.id = "sybasecid123456"

    def _exec(cmd: list[str]) -> SimpleNamespace:
        scripts.append(cmd[2])
        return SimpleNamespace(exit_code=0, output=b"Configuration option changed.\n")

    fake_container.exec_run.side_effect = _exec

    configure_sybase_monitoring(fake_container, grant_to=grant_to)
    configure_sybase_monitoring(fake_container, grant_to=grant_to)

    mda_calls = [s for s in scripts if "enable monitoring" in s]
    grant_calls = [s for s in scripts if "grant role mon_role" in s]
    assert len(mda_calls) == 1
    assert "per object statistics active" in mda_calls[0]
    assert "statement statistics active" in mda_calls[0]
    assert "sql text pipe max messages" in mda_calls[0]
    if grant_to == "app_monitor":
        assert len(grant_calls) == 1
        assert "grant role mon_role to app_monitor" in grant_calls[0]
    else:
        assert grant_calls == []


def test_provide_sybase_service_monitoring_port_env_and_init_sql(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify provide_sybase_service wires enable_monitoring, host_port, env, init_sql, and exec_sql overrides."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(sybase_mod, "tcp_port_open", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(sybase_mod, "get_xdist_worker_num", lambda: None)

    scripts: list[str] = []
    fake_container = MagicMock()
    fake_container.id = "sybasecid999888"
    fake_container.logs.return_value = b"=============== SYBASE INITIALIZED =========================="

    def _exec(cmd: list[str]) -> SimpleNamespace:
        scripts.append(cmd[2])
        return SimpleNamespace(exit_code=0, output=ISQL_SELECT_OUTPUT)

    fake_container.exec_run.side_effect = _exec
    fake_service = SimpleNamespace(host="127.0.0.1", port=15000, container=fake_container)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    container_service = MagicMock()
    container_service.run.return_value = run_ctx

    init_file = tmp_path / "init_sybase.sql"
    init_file.write_text("CREATE TABLE mda_probe (id int)\ngo\n", encoding="utf-8")

    with provide_sybase_service(
        container_service=container_service,
        sybase_image=DEFAULT_SYBASE_IMAGE,
        sybase_user="sa",
        sybase_password=SYBASE_PASSWORD,
        sybase_database=SYBASE_DATABASE,
        sybase_startup_timeout=60,
        xdist_sybase_isolation_level="database",
        enable_monitoring=True,
        host_port=15000,
        env={"CUSTOM_ASE_ENV": "enabled"},
        init_sql=[init_file, "INSERT INTO mda_probe VALUES (1)"],
    ) as svc:
        assert svc.port == 15000
        code, _ = svc.exec_sql("SELECT 4242", user="monitor_u", password="mpw")
        assert code == 0

    run_kwargs = container_service.run.call_args.kwargs
    assert run_kwargs["host_port"] == 15000
    assert run_kwargs["env"]["CUSTOM_ASE_ENV"] == "enabled"
    assert any("enable monitoring" in s for s in scripts)
    assert any("CREATE TABLE mda_probe" in s for s in scripts)
    assert any("-U monitor_u -P mpw" in s for s in scripts)


def test_configure_sybase_monitoring_raises_on_isql_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify configure_sybase_monitoring surfaces server errors instead of masking them."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    fake_container = MagicMock()
    fake_container.id = "sybaseerr123456"
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=ISQL_SERVER_ERROR)
    with pytest.raises(RuntimeError, match="Failed to enable Sybase MDA monitoring"):
        configure_sybase_monitoring(fake_container)


@pytest.mark.parametrize(
    "bad_section",
    ["", "   ", "global", "GLOBAL", "[bad]", "bad[1]", "bad]2", "line\nbreak", "line\rbreak", "null\x00char"],
)
def test_sybase_write_freetds_conf_rejects_invalid_section_names(
    tmp_path: Path,
    bad_section: str,
) -> None:
    """Verify write_freetds_conf rejects empty, global, bracketed, and control-character headers."""
    service = SybaseService(
        container=MagicMock(),
        host="127.0.0.1",
        port=5000,
        user="sa",
        password="myPassword",
        database="master",
    )
    with pytest.raises(ValueError, match="Invalid FreeTDS section name"):
        service.write_freetds_conf(tmp_path / "conf", section_name=bad_section)


def test_sybase_write_freetds_conf_merges_preserving_global_and_existing_sections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify write_freetds_conf preserves [global] TDS 7.4 and existing sections from FREETDSCONF and target."""
    prior_conf = tmp_path / "prior" / "freetds.conf"
    prior_conf.parent.mkdir(parents=True)
    prior_conf.write_text(
        "[global]\n\ttds version = 7.4\n\n[MSSQL_EXISTING]\n\thost = sqlserver.local\n\tport = 1433\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FREETDSCONF", str(prior_conf))

    target_dir = tmp_path / "nested" / "freetds"
    target_dir.mkdir(parents=True)
    (target_dir / "freetds.conf").write_text("[TARGET_ONLY]\nhost = other.local\nport = 5001\n", encoding="utf-8")

    service = SybaseService(
        container=MagicMock(),
        host="127.0.0.1",
        port=45123,
        user="sa",
        password="myPassword",
        database="master",
    )
    conf_path, alias = service.write_freetds_conf(target_dir, section_name="  CUSTOM_SYBASE  ")

    assert alias == "CUSTOM_SYBASE"
    assert conf_path == target_dir / "freetds.conf"
    assert "sybase_freetds_alias" in sybase_mod.__all__
    assert "DEFAULT_SYBASE_FREETDS_SECTION" in sybase_mod.__all__

    parsed = configparser.ConfigParser(interpolation=None)
    parsed.read(conf_path, encoding="utf-8")
    assert parsed["global"]["tds version"] == "7.4"
    assert parsed["MSSQL_EXISTING"]["host"] == "sqlserver.local"
    assert parsed["TARGET_ONLY"]["port"] == "5001"
    assert dict(parsed["CUSTOM_SYBASE"]) == {
        "host": "127.0.0.1",
        "port": "45123",
        "tds version": "5.0",
        "client charset": "UTF-8",
    }


@pytest.mark.parametrize(
    ("worker_num", "prior_env", "expected_alias"),
    [
        (None, None, DEFAULT_SYBASE_FREETDS_SECTION),
        (2, "original_freetds.conf", f"{DEFAULT_SYBASE_FREETDS_SECTION}_2"),
    ],
)
def test_sybase_freetds_alias_fixture_lifecycle_and_env_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int | None,
    prior_env: str | None,
    expected_alias: str,
) -> None:
    """Verify sybase_freetds_alias configures FREETDSCONF and restores prior env state on teardown."""
    monkeypatch.setattr(sybase_mod, "get_xdist_worker_num", lambda: worker_num)
    if prior_env is None:
        monkeypatch.delenv("FREETDSCONF", raising=False)
    else:
        prior_file = tmp_path / prior_env
        prior_file.write_text("[global]\ntds version = 7.4\n", encoding="utf-8")
        monkeypatch.setenv("FREETDSCONF", str(prior_file))
        prior_env = str(prior_file)

    service = SybaseService(
        container=MagicMock(),
        host="127.0.0.1",
        port=45999,
        user="sa",
        password="myPassword",
        database="master",
    )
    fake_tmp_factory = MagicMock()
    fake_tmp_factory.mktemp.return_value = tmp_path / "alias_conf"

    gen: Any = unwrap_fixture(sybase_freetds_alias)(service, fake_tmp_factory)
    yielded_alias = next(gen)
    assert yielded_alias == expected_alias
    conf_path = Path(sybase_mod.os.environ["FREETDSCONF"])
    assert conf_path == tmp_path / "alias_conf" / "freetds.conf"
    parsed = configparser.ConfigParser(interpolation=None)
    parsed.read(conf_path, encoding="utf-8")
    assert parsed[expected_alias]["tds version"] == "5.0"

    with pytest.raises(StopIteration):
        next(gen)
    assert sybase_mod.os.environ.get("FREETDSCONF") == prior_env


def test_write_freetds_conf_preserves_sections_when_prior_conf_has_duplicate_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify write_freetds_conf parses duplicate keys in existing FREETDSCONF without dropping later sections."""
    prior_file = tmp_path / "existing_freetds.conf"
    prior_file.write_text(
        "[global]\ntds version = 7.4\ntds version = 7.3\n\n[MSSQL_PROD]\nhost = 10.0.0.5\nport = 1433\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("FREETDSCONF", str(prior_file))
    service = SybaseService(
        container=MagicMock(),
        host="127.0.0.1",
        port=45000,
        user="sa",
        password="pw",
        database="master",
    )
    conf_path, alias = service.write_freetds_conf(tmp_path / "merged")
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.read(conf_path, encoding="utf-8")
    assert parser.has_section("MSSQL_PROD")
    assert parser["MSSQL_PROD"]["port"] == "1433"
    assert parser[alias]["tds version"] == "5.0"


@pytest.mark.parametrize(
    ("sybase_user", "as_str", "expected_done_count"),
    [
        ("sa", False, 2),
        ("app_sa", True, 3),
    ],
)
def test_sybase_propagates_session_lock_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sybase_user: str,
    as_str: bool,
    expected_done_count: int,
) -> None:
    """Verify Sybase helpers and SybaseService.create_worker_database place locks and markers in temp_dir."""
    monkeypatch.setattr(sybase_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(sybase_mod, "tcp_port_open", lambda *_args, **_kwargs: True)

    session_dir = tmp_path / f"sybase_{sybase_user}"
    fake_container = MagicMock()
    fake_container.id = "sybaselock01"
    fake_container.logs.return_value = b"=============== SYBASE INITIALIZED =========================="

    def _exec(cmd: list[str]) -> SimpleNamespace:
        script = cmd[2]
        if "SELECT 4242" in script:
            return SimpleNamespace(exit_code=0, output=ISQL_SELECT_OUTPUT)
        if "master.dbo.sysdevices" in script:
            return SimpleNamespace(exit_code=0, output=b"/opt/sybase/data/master.dat\n")
        return SimpleNamespace(exit_code=0, output=b"ok\n")

    fake_container.exec_run.side_effect = _exec
    fake_service = SimpleNamespace(host="127.0.0.1", port=5000, container=fake_container)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    container_service = MagicMock()
    container_service.temp_dir = str(session_dir) if as_str else session_dir
    container_service.run.return_value = run_ctx

    with provide_sybase_service(
        container_service=container_service,
        sybase_image=DEFAULT_SYBASE_IMAGE,
        sybase_user=sybase_user,
        sybase_password=SYBASE_PASSWORD,
        sybase_database="appdb",
        sybase_startup_timeout=30,
        xdist_sybase_isolation_level="database",
        enable_monitoring=True,
        init_sql="SELECT 1",
    ) as svc:
        worker_lock = session_dir / "pytest-databases-sybase-sybaselock01.lock"
        done_markers = list(session_dir.glob("pytest-databases-init-*.done"))
        assert worker_lock.exists()
        assert len(done_markers) == expected_done_count

        worker_lock.unlink()
        svc.create_worker_database("extra_db")
        assert worker_lock.exists()


@pytest.mark.parametrize("exc_cls", [ServiceReadinessTimeoutError, ValueError])
def test_sybase_timeout_diagnostics_preserves_type_and_suppresses_docker_os_errors(
    exc_cls: type[ValueError],
) -> None:
    """Verify _sybase_startup_timeout_error preserves exception type and suppresses DockerException and OSError."""
    fake_container = MagicMock()
    fake_container.logs.side_effect = DockerException("no logs")
    fake_container.exec_run.side_effect = OSError("dead")

    err = _sybase_startup_timeout_error(exc_cls("timed out"), fake_container, "isql")
    assert type(err) is exc_cls
    assert isinstance(err, ValueError)
    assert isinstance(err, TimeoutError) is (exc_cls is ServiceReadinessTimeoutError)
    assert "timed out" in str(err)
    assert "Last Sybase readiness stage: isql" in str(err)


@pytest.mark.parametrize("failing_method", ["logs", "exec_run"])
def test_sybase_timeout_diagnostics_propagates_unrelated_errors(failing_method: str) -> None:
    """Verify _sybase_startup_timeout_error does not swallow non-Docker/non-OS exceptions."""
    fake_container = MagicMock()
    fake_container.logs.return_value = b""
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"")
    getattr(fake_container, failing_method).side_effect = RuntimeError("unexpected failure")

    with pytest.raises(RuntimeError, match="unexpected failure"):
        _sybase_startup_timeout_error(ServiceReadinessTimeoutError("timed out"), fake_container, "isql")


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_name", "expected"),
    [
        pytest.param("SYBASE_SHM_SIZE", None, "sybase_shm_size", None, id="shm-unset"),
        pytest.param("SYBASE_SHM_SIZE", "   ", "sybase_shm_size", None, id="shm-blank"),
        pytest.param("SYBASE_SHM_SIZE", " 512m ", "sybase_shm_size", "512m", id="shm-set"),
        pytest.param("SYBASE_MEM_LIMIT", None, "sybase_mem_limit", None, id="mem-unset"),
        pytest.param("SYBASE_MEM_LIMIT", "   ", "sybase_mem_limit", None, id="mem-blank"),
        pytest.param("SYBASE_MEM_LIMIT", " 2g ", "sybase_mem_limit", "2g", id="mem-set"),
        pytest.param("SYBASE_COMMAND", None, "sybase_command", None, id="command-unset"),
        pytest.param("SYBASE_COMMAND", "   ", "sybase_command", None, id="command-blank"),
        pytest.param(
            "SYBASE_COMMAND",
            'start-ase --flag "two words"',
            "sybase_command",
            ["start-ase", "--flag", "two words"],
            id="command-parsed",
        ),
        pytest.param("SYBASE_PLATFORM", None, "sybase_platform", None, id="platform-unset"),
        pytest.param("SYBASE_PLATFORM", "   ", "sybase_platform", None, id="platform-blank"),
        pytest.param("SYBASE_PLATFORM", " linux/amd64 ", "sybase_platform", "linux/amd64", id="platform-set"),
    ],
)
def test_sybase_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_name: str,
    expected: object,
) -> None:
    """Verify Sybase tuning fixtures parse env overrides and forward normalized options to ContainerService.run."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    assert unwrap_fixture(getattr(sybase_mod, fixture_name))() == expected
    assert unwrap_fixture(sybase_mod.sybase_tmpfs)() is None
    assert unwrap_fixture(sybase_mod.sybase_env)() is None

    monkeypatch.setattr(sybase_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(sybase_mod, "tcp_port_open", lambda *_args, **_kwargs: True)
    fake_container = MagicMock()
    fake_container.logs.return_value = b"=============== SYBASE INITIALIZED =========================="
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=ISQL_SELECT_OUTPUT)
    fake_service = SimpleNamespace(host="127.0.0.1", port=15001, container=fake_container)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    container_service = MagicMock()
    container_service.run.return_value = run_ctx

    service_gen: Any = unwrap_fixture(sybase_mod.sybase_service)(
        container_service,
        DEFAULT_SYBASE_IMAGE,
        SYBASE_USER,
        SYBASE_PASSWORD,
        SYBASE_DATABASE,
        90,
        False,
        15001,
        256 * 1024 * 1024,
        "2g",
        {"/opt/sybase/data": "size=64m"},
        MappingProxyType({"SYBASE_EXTRA": "yes"}),
        ("sh", "-c", "start-ase"),
        "linux/amd64",
        "database",
    )
    svc = next(service_gen)
    assert svc.port == 15001
    with pytest.raises(StopIteration):
        next(service_gen)

    run_kwargs = container_service.run.call_args.kwargs
    assert run_kwargs["host_port"] == 15001
    assert run_kwargs["shm_size"] == 256 * 1024 * 1024
    assert run_kwargs["mem_limit"] == "2g"
    assert run_kwargs["tmpfs"] == {"/opt/sybase/data": "size=64m"}
    assert run_kwargs["command"] == ["sh", "-c", "start-ase"]
    assert run_kwargs["platform"] == "linux/amd64"
    assert isinstance(run_kwargs["env"], dict)
    assert run_kwargs["env"] == {
        "SYBASE_PASSWORD": SYBASE_PASSWORD,
        "SA_PASSWORD": SYBASE_PASSWORD,
        "SYBASE_EXTRA": "yes",
    }
