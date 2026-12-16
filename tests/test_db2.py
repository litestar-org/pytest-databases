"""Tests for IBM Db2 Community Edition container service fixtures and CLI helpers."""

from __future__ import annotations

import re
import shlex
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock

import filelock
import pytest
from docker.errors import DockerException

from pytest_databases._service import ContainerService
from pytest_databases.docker import db2
from pytest_databases.docker.db2 import (
    DEFAULT_DB2_IMAGE,
    DEFAULT_DB2_IPC_MODE,
    Db2Service,
    activate_db2_database,
    create_worker_database,
    exec_db2_sql,
    validate_db2_database_name,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping
    from pathlib import Path

    from pytest import MonkeyPatch

_DB2_SET_DBM_CFG_LINE = (
    '  su - ${DB2INSTANCE?} -c ". sqllib/db2profile; db2set DB2COMM=TCPIP && '
    'db2 UPDATE DBM CFG USING DFTDBPATH $DATA_DIR IMMEDIATE"\n'
)


def test_plugin_imports_without_db2_clients(pytester: pytest.Pytester) -> None:
    """Ensure the Db2 module imports cleanly when ibm_db packages are absent."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.db2",
        ("ibm_db", "ibm_db_dbi", "ibm_db_sa"),
        expected_attrs=("Db2Service", "provide_db2_service", "db2_service"),
    )


def test_validate_db2_database_name_enforces_eight_char_limit() -> None:
    """Verify validate_db2_database_name accepts valid 1-8 char names and rejects invalid ones."""
    assert validate_db2_database_name("pytestdb") == "pytestdb"
    assert validate_db2_database_name("ptdb_0") == "ptdb_0"

    with pytest.raises(ValueError, match="at most 8 characters"):
        validate_db2_database_name("pytest_databases")

    with pytest.raises(ValueError, match="must start with a letter"):
        validate_db2_database_name("1db")


def test_db2_service_metadata_and_exec_helpers() -> None:
    """Verify Db2Service dsn, connection_config, exec_sql, and create_worker_database."""
    container = MagicMock()
    container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")

    service = Db2Service(
        container=container,
        host="127.0.0.1",
        port=50000,
        db_name="pytestdb",
        username="db2inst1",
        password="pytest_db2_pwd",
    )
    assert service.dsn == (
        "DATABASE=pytestdb;HOSTNAME=127.0.0.1;PORT=50000;PROTOCOL=TCPIP;UID=db2inst1;PWD=pytest_db2_pwd;"
    )
    assert service.connection_config == {
        "database": "pytestdb",
        "hostname": "127.0.0.1",
        "port": 50000,
        "protocol": "TCPIP",
        "user": "db2inst1",
        "password": "pytest_db2_pwd",
    }

    output = service.exec_sql("SELECT 1 FROM SYSIBM.SYSDUMMY1")
    assert output == "1"
    args, _ = container.exec_run.call_args
    assert args[0][:3] == ["su", "-", "db2inst1"]
    assert "SELECT 1 FROM SYSIBM.SYSDUMMY1" in args[0][4]

    service.create_worker_database("ptdb_1")
    create_args, _ = container.exec_run.call_args
    assert "db2 create database ptdb_1" in create_args[0][4]

    container.exec_run.return_value = MagicMock(exit_code=4, output=b"SQL1032N")
    with pytest.raises(RuntimeError, match="Db2 SQL command failed"):
        exec_db2_sql(container, "SELECT 1 FROM SYSIBM.SYSDUMMY1", db_name="pytestdb")

    with pytest.raises(RuntimeError, match="Failed to create Db2 database"):
        create_worker_database(container, "ptdb_2")


def test_db2_contract_fixtures(monkeypatch: MonkeyPatch) -> None:
    """Verify default values of Db2 session configuration fixtures."""
    for var in (
        "PYTEST_XDIST_WORKER",
        "DB2_IMAGE",
        "DB2_DBNAME",
        "DB2_USER",
        "DB2_PASSWORD",
        "DB2_STARTUP_TIMEOUT",
        "DB2_PORT",
        "DB2_IPC_MODE",
        "DB2_ACTIVATE_DATABASE",
        "DB2_SHM_SIZE",
        "DB2_MEM_LIMIT",
        "DB2_PLATFORM",
    ):
        monkeypatch.delenv(var, raising=False)

    isolation_level = unwrap_fixture(db2.xdist_db2_isolation_level)()
    assert isolation_level == "database"
    assert DEFAULT_DB2_IMAGE == "icr.io/db2_community/db2:12.1.6.0"
    assert unwrap_fixture(db2.db2_image)() == "icr.io/db2_community/db2:12.1.6.0"
    assert unwrap_fixture(db2.db2_dbname)(isolation_level) == "pytestdb"
    assert unwrap_fixture(db2.db2_username)() == "db2inst1"
    assert unwrap_fixture(db2.db2_password)() == "pytest_db2_pwd"
    assert unwrap_fixture(db2.db2_startup_timeout)() == 600
    assert unwrap_fixture(db2.db2_activate_database)() is True
    assert unwrap_fixture(db2.db2_port)() is None
    assert unwrap_fixture(db2.db2_ipc_mode)() == DEFAULT_DB2_IPC_MODE
    assert unwrap_fixture(db2.db2_volumes)() is None
    assert unwrap_fixture(db2.db2_shm_size)() is None
    assert unwrap_fixture(db2.db2_mem_limit)() is None
    assert unwrap_fixture(db2.db2_tmpfs)() is None
    assert unwrap_fixture(db2.db2_env)() is None
    assert unwrap_fixture(db2.db2_platform)() is None
    assert "db2_command" not in db2.__all__
    assert not hasattr(db2, "db2_command")


@pytest.mark.parametrize(
    ("env_value", "expected_ipc"),
    [(None, "host"), ("", None), ("shareable", "shareable")],
)
def test_db2_ipc_mode_fixture_env_overrides(
    monkeypatch: MonkeyPatch,
    env_value: str | None,
    expected_ipc: str | None,
) -> None:
    """Verify db2_ipc_mode honors DB2_IPC_MODE and maps empty strings to None."""
    if env_value is None:
        monkeypatch.delenv("DB2_IPC_MODE", raising=False)
    else:
        monkeypatch.setenv("DB2_IPC_MODE", env_value)
    assert unwrap_fixture(db2.db2_ipc_mode)() == expected_ipc


@pytest.mark.parametrize(
    ("worker_num", "isolation_level", "expected_name", "expected_transient", "ipc_mode", "volumes"),
    [
        (None, "server", "db2", False, DEFAULT_DB2_IPC_MODE, None),
        (2, "database", "db2", False, None, {"/host/db2": {"bind": "/database", "mode": "rw"}}),
        (2, "server", "db2_2", True, "shareable", ["db2data:/database"]),
    ],
)
def test_db2_service_runtime_options(
    monkeypatch: MonkeyPatch,
    worker_num: int | None,
    isolation_level: XdistIsolationLevel,
    expected_name: str,
    expected_transient: bool,
    ipc_mode: str | None,
    volumes: dict[str, dict[str, str]] | list[str] | None,
) -> None:
    """Verify privileged mode, IPC/volume forwarding, and container naming/transient options."""
    captured_kwargs: dict[str, object] = {}
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"          1\n")

    @contextmanager
    def fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        captured_kwargs.update(kwargs)
        svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)
        check_fn = kwargs["check"]
        assert callable(check_fn)
        assert check_fn(svc) is True
        yield svc

    container_service = MagicMock()
    container_service.run.side_effect = fake_run
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)
    db_name = "ptdb_2" if isolation_level == "database" and worker_num is not None else "pytestdb"
    with db2.provide_db2_service(
        container_service=container_service,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname=db_name,
        db2_username="db2inst1",
        db2_password="pytest_db2_pwd",
        db2_startup_timeout=600,
        xdist_db2_isolation_level=isolation_level,
        ipc_mode=ipc_mode,
        volumes=volumes,
    ) as service:
        assert service.db_name == db_name
    assert captured_kwargs["privileged"] is True
    assert captured_kwargs["ipc_mode"] == (ipc_mode or None)
    assert captured_kwargs["volumes"] == volumes
    assert captured_kwargs["wait_for_log"] == "Setup has completed"
    assert captured_kwargs["name"] == expected_name
    assert captured_kwargs["transient"] is expected_transient

    check_fn = captured_kwargs["check"]
    assert callable(check_fn)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: False)
    assert check_fn(ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)) is False


@pytest.mark.parametrize("enable_4k_device_support", [True, False])
def test_db2_service_4k_device_support_setup_command(monkeypatch: MonkeyPatch, enable_4k_device_support: bool) -> None:
    """Verify the setup script is patched to set the 4K registry variables before ``db2start`` only when enabled."""
    captured_kwargs: dict[str, object] = {}
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")

    @contextmanager
    def fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        captured_kwargs.update(kwargs)
        yield ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)

    container_service = MagicMock()
    container_service.run.side_effect = fake_run
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)
    with db2.provide_db2_service(
        container_service=container_service,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname="pytestdb",
        db2_username="db2inst1",
        db2_password="pytest_db2_pwd",
        db2_startup_timeout=600,
        xdist_db2_isolation_level="database",
        enable_4k_device_support=enable_4k_device_support,
    ):
        pass

    if not enable_4k_device_support:
        assert captured_kwargs["entrypoint"] is None
        assert captured_kwargs["command"] is None
        return
    assert captured_kwargs["entrypoint"] == ["/bin/bash", "-c"]
    command = captured_kwargs["command"]
    assert isinstance(command, list)
    assert len(command) == 1
    sed_part, exec_part = command[0].split(" && exec ", 1)
    assert exec_part == "/var/db2_setup/lib/setup_db2_instance.sh"
    sed_args = shlex.split(sed_part)
    assert sed_args[:2] == ["sed", "-i"]
    assert sed_args[3] == "/var/db2_setup/include/db2_common_functions"
    _, pattern, replacement, _ = sed_args[2].split("/")
    patched = _DB2_SET_DBM_CFG_LINE.replace(pattern, replacement.replace(r"\&", "&"))
    assert patched == _DB2_SET_DBM_CFG_LINE.replace(
        "db2set DB2COMM=TCPIP && ",
        "db2set DB2COMM=TCPIP && db2set DB2_4K_DEVICE_SUPPORT=ON && db2set DB2_DIRECT_IO=NO && ",
    )


@pytest.mark.parametrize(
    ("enable_4k_device_support", "first_error", "expect_recreate"),
    [
        (True, b"SQL1013N  The database alias name or database name PYTESTDB could not be found.", True),
        (True, b"SQL0293N  Error accessing a table space container.", True),
        (True, b'SQL0204N  "SYSIBM.SYSDUMMY1" is an undefined name. SQLSTATE=42705', True),
        (True, b"SQL1032N  No start database manager command was issued.", False),
        (False, b"SQL1013N  The database alias name or database name PYTESTDB could not be found.", False),
    ],
)
def test_db2_service_recreates_missing_database_once(
    monkeypatch: MonkeyPatch, enable_4k_device_support: bool, first_error: bytes, expect_recreate: bool
) -> None:
    """Verify a database missing after setup is created once with the 4K registry settings and an instance restart."""
    scripts: list[str] = []
    error_count = 3 if expect_recreate and enable_4k_device_support else 2
    responses = iter([MagicMock(exit_code=4, output=first_error) for _ in range(error_count)])

    def exec_run(cmd: list[str]) -> MagicMock:
        scripts.append(cmd[4])
        if "db2stop force" in cmd[4]:
            return MagicMock(exit_code=0, output=b"DB20000I")
        return next(responses, MagicMock(exit_code=0, output=b"1\n"))

    mock_container = MagicMock()
    mock_container.exec_run.side_effect = exec_run

    @contextmanager
    def fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)
        check_fn = kwargs["check"]
        assert callable(check_fn)
        results = [check_fn(svc) for _ in range(3)]
        assert results == [False, False, True]
        yield svc

    container_service = MagicMock()
    container_service.run.side_effect = fake_run
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)
    with db2.provide_db2_service(
        container_service=container_service,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname="pytestdb",
        db2_username="db2inst1",
        db2_password="pytest_db2_pwd",
        db2_startup_timeout=600,
        xdist_db2_isolation_level="database",
        enable_4k_device_support=enable_4k_device_support,
    ):
        pass

    recreate_scripts = [script for script in scripts if "db2stop force" in script]
    if not expect_recreate:
        assert recreate_scripts == []
        return
    assert len(recreate_scripts) == 1
    assert "flock -w 300 9" in recreate_scripts[0]
    assert f"/{'tmp'}/pytest_databases_db2_init.lock" in recreate_scripts[0]
    assert (
        "db2set DB2_4K_DEVICE_SUPPORT=ON && db2set DB2_DIRECT_IO=NO && db2stop force && db2start "
        "&& db2 create database pytestdb" in recreate_scripts[0]
    )


@pytest.mark.parametrize(("env_value", "expected"), [(None, True), ("off", False), ("0", False), ("on", True)])
def test_db2_4k_device_support_fixture(monkeypatch: MonkeyPatch, env_value: str | None, expected: bool) -> None:
    """Verify ``db2_4k_device_support`` is on by default and can be disabled through ``DB2_4K_DEVICE_SUPPORT``."""
    if env_value is None:
        monkeypatch.delenv("DB2_4K_DEVICE_SUPPORT", raising=False)
    else:
        monkeypatch.setenv("DB2_4K_DEVICE_SUPPORT", env_value)
    assert unwrap_fixture(db2.db2_4k_device_support)() is expected


def test_db2_service_live_database_isolation(pytester: pytest.Pytester) -> None:
    """Start Db2 for two xdist workers and query each worker's own database through the in-container CLP."""
    pytester.makepyfile("""
    from pytest_databases.docker.db2 import Db2Service
    from pytest_databases.helpers import get_xdist_worker_num

    pytest_plugins = ["pytest_databases.docker.db2"]


    def _assert_worker_database(db2_service: Db2Service) -> None:
        assert db2_service.db_name == f"ptdb_{get_xdist_worker_num()}"
        assert db2_service.exec_sql("SELECT 1 FROM SYSIBM.SYSDUMMY1") == "1"
        assert db2_service.exec_sql("SELECT CURRENT SERVER FROM SYSIBM.SYSDUMMY1") == db2_service.db_name.upper()
        registry = db2_service.container.exec_run(["su", "-", db2_service.username, "-c", "db2set -all"]).output
        assert b"DB2_4K_DEVICE_SUPPORT=ON" in registry
        db2_service.exec_sql("CREATE TABLE t (id INTEGER)")
        db2_service.exec_sql("INSERT INTO t VALUES (42)")
        assert db2_service.exec_sql("SELECT id FROM t") == "42"


    def test_one(db2_service: Db2Service) -> None:
        _assert_worker_database(db2_service)


    def test_two(db2_service: Db2Service) -> None:
        _assert_worker_database(db2_service)
    """)
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", timeout=1200)
    result.assert_outcomes(passed=2)


@pytest.mark.parametrize(
    ("exit_code", "output", "raises"),
    [
        (0, b"          1\n", False),
        (1, b"SQL0100W  No row was found for FETCH, UPDATE or DELETE.\n", False),
        (2, b"SQL0347W  The recursive common table expression may contain an infinite loop.\n", False),
        (4, b'SQL0204N  "DB2INST1.MISSING" is an undefined name.\n', True),
        (8, b"DB21034E  The command was processed as an SQL statement.\n", True),
    ],
)
def test_exec_db2_sql_clp_exit_codes(exit_code: int, output: bytes, raises: bool) -> None:
    """Verify CLP exit codes 0-2 succeed with their message text returned and codes of 4 or more raise."""
    container = MagicMock()
    container.exec_run.return_value = MagicMock(exit_code=exit_code, output=output)
    if raises:
        with pytest.raises(RuntimeError, match=f"exit {exit_code}"):
            exec_db2_sql(container, "SELECT * FROM missing", db_name="pytestdb")
    else:
        assert exec_db2_sql(container, "SELECT * FROM missing", db_name="pytestdb") == output.decode().strip()
    script = container.exec_run.call_args.args[0][4]
    assert "db2 connect reset" in script
    assert 'exit "$rc"' in script


@pytest.mark.parametrize(
    ("directory_listing", "expect_create"),
    [
        (" Database name                        = PTDB_10\n", True),
        (" Database name                        = PTDB_1\n", False),
        (" Database alias                       = PTDB_1\n", True),
    ],
)
def test_create_worker_database_matches_exact_name(directory_listing: str, expect_create: bool) -> None:
    """Verify the database directory match is anchored, so ``PTDB_1`` is not found inside ``PTDB_10``."""
    container = MagicMock()
    container.exec_run.return_value = MagicMock(exit_code=0, output=b"")
    create_worker_database(container, "ptdb_1")
    script = container.exec_run.call_args.args[0][4]
    assert "flock -w 300 9" in script
    assert f"/{'tmp'}/pytest_databases_db2_init.lock" in script
    grep_pattern = script.split("grep -Eiq ", 1)[1].split(" || ", 1)[0].strip("'")
    found = any(
        re.search(grep_pattern.replace("[[:space:]]", r"\s"), line, re.IGNORECASE)
        for line in directory_listing.splitlines()
    )
    assert found is not expect_create


def test_db2_all_fixtures_inprocess(monkeypatch: MonkeyPatch, pytester: pytest.Pytester) -> None:
    """Verify Db2 config and service fixtures execute in-process with mocked provider."""
    for var in (
        "PYTEST_XDIST_WORKER",
        "DB2_IMAGE",
        "DB2_DBNAME",
        "DB2_USER",
        "DB2_PASSWORD",
        "DB2_STARTUP_TIMEOUT",
        "DB2_PORT",
        "DB2_IPC_MODE",
        "DB2_ACTIVATE_DATABASE",
        "DB2_4K_DEVICE_SUPPORT",
        "DB2_SHM_SIZE",
        "DB2_MEM_LIMIT",
        "DB2_PLATFORM",
    ):
        monkeypatch.delenv(var, raising=False)

    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest
    from pytest_databases.docker import db2 as db2_mod
    from pytest_databases.docker.db2 import db2_dbname

    pytest_plugins = ["pytest_databases.docker.db2"]

    @pytest.fixture(scope="session")
    def container_service() -> MagicMock:
        return MagicMock()

    def test_fixtures(request: pytest.FixtureRequest) -> None:
        mock_svc = MagicMock()

        @contextmanager
        def fake_svc(*args, **kwargs):
            yield mock_svc

        assert "db2_command" not in db2_mod.__all__
        with patch("pytest_databases.docker.db2.provide_db2_service", side_effect=fake_svc):
            assert request.getfixturevalue("xdist_db2_isolation_level") == "database"
            assert request.getfixturevalue("db2_4k_device_support") is True
            assert request.getfixturevalue("db2_activate_database") is True
            assert request.getfixturevalue("db2_port") is None
            assert request.getfixturevalue("db2_ipc_mode") == "host"
            assert request.getfixturevalue("db2_volumes") is None
            assert request.getfixturevalue("db2_shm_size") is None
            assert request.getfixturevalue("db2_mem_limit") is None
            assert request.getfixturevalue("db2_tmpfs") is None
            assert request.getfixturevalue("db2_env") is None
            assert request.getfixturevalue("db2_platform") is None
            assert request.getfixturevalue("db2_image")
            assert request.getfixturevalue("db2_username") == "db2inst1"
            assert request.getfixturevalue("db2_password") == "pytest_db2_pwd"
            assert request.getfixturevalue("db2_dbname") == "pytestdb"
            assert request.getfixturevalue("db2_startup_timeout") == 600
            assert request.getfixturevalue("db2_service") is mock_svc

        with patch("pytest_databases.docker.db2.get_xdist_worker_num", return_value=1):
            fn = getattr(db2_dbname, "__wrapped__", db2_dbname)
            assert fn("database") == "ptdb_1"
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("env_overrides", "tmpfs_override", "extra_env", "expected_shm", "expected_mem", "expected_platform"),
    [
        pytest.param({}, None, None, None, None, None, id="defaults-none"),
        pytest.param(
            {"DB2_SHM_SIZE": "   ", "DB2_MEM_LIMIT": "", "DB2_PLATFORM": " "},
            None,
            None,
            None,
            None,
            None,
            id="blank-env",
        ),
        pytest.param(
            {"DB2_SHM_SIZE": " 1g ", "DB2_MEM_LIMIT": " 4g ", "DB2_PLATFORM": " linux/amd64 "},
            {"/run": "size=64m"},
            MappingProxyType({"CUSTOM_VAR": "custom", "ARCHIVE_LOGS": "true"}),
            "1g",
            "4g",
            "linux/amd64",
            id="env-and-overrides",
        ),
    ],
)
def test_db2_tuning_fixtures_and_forwarding(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
    env_overrides: dict[str, str],
    tmpfs_override: dict[str, str] | None,
    extra_env: Mapping[str, str] | None,
    expected_shm: str | None,
    expected_mem: str | None,
    expected_platform: str | None,
) -> None:
    """Verify Db2 tuning env parsing and forwarding from db2_service into container_service.run."""
    for var in ("DB2_SHM_SIZE", "DB2_MEM_LIMIT", "DB2_PLATFORM"):
        monkeypatch.delenv(var, raising=False)
    for key, value in env_overrides.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)

    resolved_shm = unwrap_fixture(db2.db2_shm_size)()
    resolved_mem = unwrap_fixture(db2.db2_mem_limit)()
    resolved_platform = unwrap_fixture(db2.db2_platform)()
    assert resolved_shm == expected_shm
    assert resolved_mem == expected_mem
    assert resolved_platform == expected_platform
    assert unwrap_fixture(db2.db2_tmpfs)() is None
    assert unwrap_fixture(db2.db2_env)() is None

    mock_container = MagicMock()
    mock_container.id = "db2tuningcid01"
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    captured_kwargs: dict[str, object] = {}

    @contextmanager
    def _fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        captured_kwargs.update(kwargs)
        yield ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)

    container_service = MagicMock()
    container_service.temp_dir = tmp_path
    container_service.run.side_effect = _fake_run

    service_gen = unwrap_fixture(db2.db2_service)(
        container_service,
        DEFAULT_DB2_IMAGE,
        "pytestdb",
        "db2inst1",
        "pw",
        600,
        "database",
        True,
        False,
        None,
        DEFAULT_DB2_IPC_MODE,
        None,
        resolved_shm,
        resolved_mem,
        tmpfs_override,
        extra_env,
        resolved_platform,
    )
    svc = next(service_gen)
    assert svc.db_name == "pytestdb"
    with pytest.raises(StopIteration):
        next(service_gen)

    assert captured_kwargs["shm_size"] == expected_shm
    assert captured_kwargs["mem_limit"] == expected_mem
    assert captured_kwargs["tmpfs"] == tmpfs_override
    assert captured_kwargs["platform"] == expected_platform
    assert captured_kwargs["entrypoint"] == ["/bin/bash", "-c"]
    cmd = captured_kwargs["command"]
    assert isinstance(cmd, list)
    assert "DB2_4K_DEVICE_SUPPORT" in cmd[0]
    captured_env = captured_kwargs["env"]
    assert type(captured_env) is dict
    if extra_env is not None:
        assert captured_env["CUSTOM_VAR"] == "custom"
        assert captured_env["ARCHIVE_LOGS"] == "true"
    else:
        assert captured_env["ARCHIVE_LOGS"] == "false"


@pytest.mark.parametrize(
    ("exit_code", "output", "expect_error"),
    [
        (0, b"DB20000I  The ACTIVATE DATABASE command completed successfully.\n", False),
        (2, b"SQL1490W  Activate database is successful, however, there is already a connection.\n", False),
        (4, b"SQL1490W  Database is already active.\n", False),
        (4, b"SQL1013N  The database alias name or database name could not be found.\n", True),
        (None, b"", True),
    ],
)
def test_activate_db2_database_exit_codes(exit_code: int | None, output: bytes, expect_error: bool) -> None:
    """Verify activate_db2_database accepts idempotent SQL1490W warnings and raises on CLP errors."""
    container = MagicMock()
    container.exec_run.return_value = MagicMock(exit_code=exit_code, output=output)
    svc = Db2Service(
        container=container,
        host="127.0.0.1",
        port=50000,
        db_name="pytestdb",
        username="db2inst1",
        password="pw",
    )
    if expect_error:
        with pytest.raises(RuntimeError, match="Failed to activate Db2 database"):
            activate_db2_database(container, "pytestdb")
        return
    result = svc.activate_database()
    assert result == output.decode().strip()
    assert "db2 activate database pytestdb" in container.exec_run.call_args.args[0][4]


def test_provide_db2_service_registry_vars_resources_and_init_sql(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify provide_db2_service wires registry_vars, resources, platform, activation toggle, and init_sql."""
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(db2.tempfile, "tempdir", str(tmp_path))

    executed_scripts: list[str] = []
    mock_container = MagicMock()
    mock_container.id = "db2cid987654321"

    def _exec(cmd: list[str]) -> MagicMock:
        executed_scripts.append(cmd[4])
        return MagicMock(exit_code=0, output=b"1\n")

    mock_container.exec_run.side_effect = _exec
    captured_kwargs: dict[str, object] = {}

    @contextmanager
    def fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        captured_kwargs.update(kwargs)
        yield ServiceContainer(container=mock_container, host="127.0.0.1", port=50123)

    cs = MagicMock()
    cs.temp_dir = tmp_path
    cs.run.side_effect = fake_run

    sql_path = tmp_path / "seed.sql"
    sql_path.write_text("CREATE TABLE seed_t (id INT)", encoding="utf-8")

    with db2.provide_db2_service(
        container_service=cs,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname="pytestdb",
        db2_username="db2inst1",
        db2_password="pw",
        db2_startup_timeout=300,
        xdist_db2_isolation_level="database",
        enable_4k_device_support=False,
        activate_database=True,
        host_port=50123,
        env={"ARCHIVE_LOGS": "true", "CUSTOM_FLAG": "yes"},
        registry_vars={"DB2_COMPATIBILITY_VECTOR": "ORA", "DB2_DEFERRED_PREPARE_SEMANTICS": "YES"},
        shm_size="1g",
        mem_limit="4g",
        platform="linux/amd64",
        init_sql=[sql_path, "INSERT INTO seed_t VALUES (1)"],
    ) as svc:
        assert svc.port == 50123

    assert captured_kwargs["host_port"] == 50123
    assert captured_kwargs["shm_size"] == "1g"
    assert captured_kwargs["mem_limit"] == "4g"
    assert captured_kwargs["platform"] == "linux/amd64"
    env_dict = captured_kwargs["env"]
    assert isinstance(env_dict, dict)
    assert env_dict["ARCHIVE_LOGS"] == "true"
    assert env_dict["CUSTOM_FLAG"] == "yes"
    cmd_list = captured_kwargs["command"]
    assert isinstance(cmd_list, list)
    assert "DB2_COMPATIBILITY_VECTOR=ORA" in cmd_list[0]
    assert "DB2_4K_DEVICE_SUPPORT" not in cmd_list[0]
    assert any("db2 activate database pytestdb" in s for s in executed_scripts)
    assert sum("CREATE TABLE seed_t" in s for s in executed_scripts) == 1

    with db2.provide_db2_service(
        container_service=cs,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname="pytestdb",
        db2_username="db2inst1",
        db2_password="pw",
        db2_startup_timeout=300,
        xdist_db2_isolation_level="database",
        enable_4k_device_support=False,
        activate_database=False,
        init_sql=[sql_path, "INSERT INTO seed_t VALUES (1)"],
    ):
        pass
    assert sum("CREATE TABLE seed_t" in s for s in executed_scripts) == 1


@pytest.mark.parametrize(
    "bad_registry",
    [
        {"1BAD": "ON"},
        {"BAD-KEY": "ON"},
        {"DB2_WORKLOAD": ""},
        {"DB2_WORKLOAD": "ANALYTICS;id"},
        {"DB2_WORKLOAD": "has space"},
        {"DB2_WORKLOAD": "bad$(whoami)"},
    ],
)
def test_provide_db2_service_rejects_invalid_registry_vars(
    monkeypatch: MonkeyPatch,
    bad_registry: dict[str, str],
) -> None:
    """Verify provide_db2_service rejects unsafe or malformed Db2 registry variable names and values."""
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    cs = MagicMock()
    with (
        pytest.raises(ValueError, match="Invalid Db2 registry variable"),
        db2.provide_db2_service(
            container_service=cs,
            db2_image=DEFAULT_DB2_IMAGE,
            db2_dbname="pytestdb",
            db2_username="db2inst1",
            db2_password="pw",
            db2_startup_timeout=60,
            xdist_db2_isolation_level="database",
            registry_vars=bad_registry,
        ),
    ):
        pass
    cs.run.assert_not_called()


def test_db2_4k_fallback_skips_restart_when_peer_worker_recovers(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify peer worker re-probes inside FileLock and skips duplicate db2stop force recovery."""
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)

    mock_session = MagicMock()
    mock_session.config.rootpath = tmp_path
    container_service = ContainerService(cast("Any", MagicMock()), tmp_path, mock_session, owner_id="db2owner1234")

    mock_container = MagicMock()
    mock_container.id = "db2cid01"
    state_lock = threading.Lock()
    recreated = False
    recreate_count = 0
    entered_first = threading.Event()
    release_first = threading.Event()

    def _exec_run(cmd: list[str]) -> MagicMock:
        nonlocal recreated, recreate_count
        script = cmd[4]
        if "db2stop force" in script:
            entered_first.set()
            assert release_first.wait(timeout=5.0)
            with state_lock:
                recreated = True
                recreate_count += 1
            return MagicMock(exit_code=0, output=b"DB20000I")
        with state_lock:
            is_ready = recreated
        if is_ready:
            return MagicMock(exit_code=0, output=b"1\n")
        return MagicMock(exit_code=4, output=b"SQL0204N  SQLSTATE=42705")

    mock_container.exec_run.side_effect = _exec_run
    captured_checks: list[object] = []

    @contextmanager
    def _fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        captured_checks.append(kwargs["check"])
        yield ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)

    monkeypatch.setattr(container_service, "run", _fake_run)
    for _ in range(2):
        with db2.provide_db2_service(
            container_service=container_service,
            db2_image=DEFAULT_DB2_IMAGE,
            db2_dbname="pytestdb",
            db2_username="db2inst1",
            db2_password="pw",
            db2_startup_timeout=300,
            xdist_db2_isolation_level="database",
            activate_database=False,
        ):
            pass

    svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)
    results: list[bool] = []
    results_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def _invoke(check_fn: object) -> None:
        assert callable(check_fn)
        barrier.wait(timeout=5)
        outcome = bool(check_fn(svc))
        with results_lock:
            results.append(outcome)

    expected_lock_path = tmp_path / "db2cid01_db2_init.lock"
    threads = [threading.Thread(target=_invoke, args=(fn,)) for fn in captured_checks]
    for thread in threads:
        thread.start()
    try:
        assert entered_first.wait(timeout=5.0)
        with pytest.raises(filelock.Timeout), filelock.FileLock(str(expected_lock_path), timeout=0).acquire():
            pass
    finally:
        release_first.set()
    for thread in threads:
        thread.join(timeout=5.0)
        assert not thread.is_alive()

    assert recreate_count == 1
    assert sorted(results) == [False, True]
    assert expected_lock_path.is_file()


def test_db2_create_worker_database_serializes_concurrent_workers(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify Db2Service.create_worker_database and xdist finalization serialize catalog writes via FileLock."""
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)

    mock_session = MagicMock()
    mock_session.config.rootpath = tmp_path
    container_service = ContainerService(cast("Any", MagicMock()), tmp_path, mock_session, owner_id="db2owner5678")

    mock_container = MagicMock()
    mock_container.id = "db2cid02"
    state_lock = threading.Lock()
    active_creates = 0
    max_active_creates = 0
    entered_first = threading.Event()
    release_first = threading.Event()

    def _exec_run(cmd: list[str]) -> MagicMock:
        nonlocal active_creates, max_active_creates
        script = cmd[4]
        if "db2 create database" in script:
            with state_lock:
                active_creates += 1
                max_active_creates = max(max_active_creates, active_creates)
            try:
                entered_first.set()
                assert release_first.wait(timeout=5.0)
            finally:
                with state_lock:
                    active_creates -= 1
            return MagicMock(exit_code=0, output=b"DB20000I")
        return MagicMock(exit_code=0, output=b"1\n")

    mock_container.exec_run.side_effect = _exec_run

    @contextmanager
    def _fake_run(**_kwargs: object) -> Generator[ServiceContainer, None, None]:
        yield ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)

    monkeypatch.setattr(container_service, "run", _fake_run)

    expected_lock_path = tmp_path / "db2cid02_db2_init.lock"
    with (
        db2.provide_db2_service(
            container_service=container_service,
            db2_image=DEFAULT_DB2_IMAGE,
            db2_dbname="pytestdb",
            db2_username="db2inst1",
            db2_password="pw",
            db2_startup_timeout=300,
            xdist_db2_isolation_level="database",
        ) as svc,
        ThreadPoolExecutor(max_workers=3) as pool,
    ):
        futures = [pool.submit(svc.create_worker_database, f"ptdb_{idx}") for idx in range(3)]
        try:
            assert entered_first.wait(timeout=5.0)
            with pytest.raises(filelock.Timeout), filelock.FileLock(str(expected_lock_path), timeout=0).acquire():
                pass
        finally:
            release_first.set()
        for future in futures:
            future.result()

    assert max_active_creates == 1
    assert expected_lock_path.is_file()

    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: 1)
    with db2.provide_db2_service(
        container_service=container_service,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname="ptdb_1",
        db2_username="db2inst1",
        db2_password="pw",
        db2_startup_timeout=300,
        xdist_db2_isolation_level="database",
    ) as worker_svc:
        assert worker_svc.db_name == "ptdb_1"


@pytest.mark.parametrize(
    ("clp_output", "container_logs", "expected_marker"),
    [
        (b"SQL1042C  An unexpected system error occurred.\n", b"", "SQL1042C"),
        (b"SQL5005C  System Error. SQLSTATE=57019\n", b"", "SQL5005C"),
        (b"DB21034E  Fatal failure SQLSTATE=57019\n", b"", "57019"),
        (
            b"SQL1032N  No start database manager command was issued. SQLSTATE=57019\n",
            b"ADM0503C  Instance stopped SQL1042C\n",
            "SQL1042C",
        ),
    ],
)
def test_db2_check_fails_fast_on_fatal_startup_errors(
    monkeypatch: MonkeyPatch,
    clp_output: bytes,
    container_logs: bytes,
    expected_marker: str,
) -> None:
    """Verify check() re-raises fatal SQL1042C/57019 failures immediately without attempting 4Kn restart."""
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)

    scripts: list[str] = []
    mock_container = MagicMock()
    mock_container.logs.return_value = container_logs

    def _exec_run(cmd: list[str]) -> MagicMock:
        scripts.append(cmd[4])
        return MagicMock(exit_code=4, output=clp_output)

    mock_container.exec_run.side_effect = _exec_run

    @contextmanager
    def _fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        check_fn = kwargs["check"]
        assert callable(check_fn)
        svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)
        with pytest.raises(RuntimeError, match=expected_marker) as exc_info:
            check_fn(svc)
        assert "pytestdb" in str(exc_info.value)
        yield svc

    container_service = MagicMock()
    container_service.run.side_effect = _fake_run
    with db2.provide_db2_service(
        container_service=container_service,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname="pytestdb",
        db2_username="db2inst1",
        db2_password="pw",
        db2_startup_timeout=300,
        xdist_db2_isolation_level="database",
        activate_database=False,
    ):
        pass
    assert not any("db2stop force" in script for script in scripts)


@pytest.mark.parametrize(
    "transient_output",
    [
        b"SQL1032N  No start database manager command was issued.  SQLSTATE=57019\n",
        b"SQL1035N  The database is currently in use.  SQLSTATE=57019\n",
    ],
)
def test_db2_check_allows_transient_57019_during_startup(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    transient_output: bytes,
) -> None:
    """Verify transient SQL1032N/SQL1035N with SQLSTATE=57019 return False from check() instead of aborting."""
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)
    mock_container = MagicMock()
    mock_container.id = "db2-transient-cid"
    mock_container.logs.return_value = b""
    mock_container.exec_run.side_effect = [
        MagicMock(exit_code=4, output=transient_output),
        MagicMock(exit_code=0, output=b"1\n"),
    ]

    @contextmanager
    def _fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        check_fn = kwargs["check"]
        assert callable(check_fn)
        svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)
        assert check_fn(svc) is False
        assert check_fn(svc) is True
        yield svc

    container_service = MagicMock()
    container_service.temp_dir = tmp_path
    container_service.run.side_effect = _fake_run
    with db2.provide_db2_service(
        container_service=container_service,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname="pytestdb",
        db2_username="db2inst1",
        db2_password="pw",
        db2_startup_timeout=300,
        xdist_db2_isolation_level="database",
        activate_database=False,
    ):
        pass


@pytest.mark.parametrize(
    ("worker_num", "isolation_level", "db2_dbname", "expected_name", "expected_initial_db", "expect_worker_create"),
    [
        (0, "database", "ptdb_0", "db2", "ptdb_0", False),
        (1, "database", "ptdb_1", "db2", "ptdb_0", True),
        (None, "database", "pytestdb", "db2", "pytestdb", False),
        (2, "server", "customdb", "db2_2", "customdb", False),
    ],
    ids=[
        "xdist_gw0_database_mode_seeds_ptdb_0",
        "xdist_gw1_database_mode_probes_ptdb_0_creates_ptdb_1",
        "single_process_uses_db2_dbname",
        "xdist_server_mode_uses_db2_dbname",
    ],
)
def test_db2_xdist_database_mode_seeds_ptdb_0_directly(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    worker_num: int | None,
    isolation_level: XdistIsolationLevel,
    db2_dbname: str,
    expected_name: str,
    expected_initial_db: str,
    expect_worker_create: bool,
) -> None:
    """Verify xdist database mode seeds DBNAME=ptdb_0 directly while preserving single-process and server modes."""
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)

    executed_scripts: list[str] = []
    mock_container = MagicMock()
    mock_container.id = "db2xdistcid01"

    def _exec_run(cmd: list[str]) -> MagicMock:
        executed_scripts.append(cmd[4])
        return MagicMock(exit_code=0, output=b"1\n")

    mock_container.exec_run.side_effect = _exec_run
    captured_kwargs: dict[str, object] = {}

    @contextmanager
    def _fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        captured_kwargs.update(kwargs)
        svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)
        check_fn = kwargs["check"]
        assert callable(check_fn)
        assert check_fn(svc) is True
        yield svc

    container_service = MagicMock()
    container_service.temp_dir = tmp_path
    container_service.run.side_effect = _fake_run

    with db2.provide_db2_service(
        container_service=container_service,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname=db2_dbname,
        db2_username="db2inst1",
        db2_password="pw",
        db2_startup_timeout=300,
        xdist_db2_isolation_level=isolation_level,
        activate_database=False,
    ) as svc:
        assert svc.db_name == db2_dbname

    captured_env = captured_kwargs["env"]
    assert isinstance(captured_env, dict)
    assert captured_env["DBNAME"] == expected_initial_db
    assert captured_kwargs["name"] == expected_name
    assert any(
        f"db2 connect to {shlex.quote(expected_initial_db)}" in script and "SELECT 1 FROM SYSIBM.SYSDUMMY1" in script
        for script in executed_scripts
    )
    create_scripts = [script for script in executed_scripts if "db2 create database" in script]
    if expect_worker_create:
        assert len(create_scripts) == 1
        assert f"db2 create database {shlex.quote(db2_dbname)}" in create_scripts[0]
    else:
        assert create_scripts == []


@pytest.mark.parametrize(
    ("log_exception", "clp_output", "expected_exception"),
    [
        (DockerException("daemon unavailable"), b"SQL1042C  An unexpected system error occurred.\n", RuntimeError),
        (OSError("broken pipe"), b"SQL1042C  An unexpected system error occurred.\n", RuntimeError),
        (
            DockerException("daemon unavailable"),
            b"SQL1032N  No start database manager command was issued. SQLSTATE=57019\n",
            None,
        ),
        (OSError("broken pipe"), b"SQL1032N  No start database manager command was issued. SQLSTATE=57019\n", None),
        (TypeError("unexpected bug"), b"SQL1042C  An unexpected system error occurred.\n", TypeError),
    ],
    ids=[
        "docker_exception_suppressed_on_fatal_clp",
        "os_error_suppressed_on_fatal_clp",
        "docker_exception_suppressed_on_transient_57019",
        "os_error_suppressed_on_transient_57019",
        "type_error_not_suppressed",
    ],
)
def test_db2_fatal_log_check_suppresses_docker_and_os_errors_only(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    log_exception: Exception,
    clp_output: bytes,
    expected_exception: type[Exception] | None,
) -> None:
    """Verify container.logs suppresses only DockerException and OSError while fatal CLP markers still raise."""
    monkeypatch.setattr(db2, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(db2, "tcp_port_open", lambda *_args, **_kwargs: True)

    mock_container = MagicMock()
    mock_container.id = "db2logcid01"
    mock_container.logs.side_effect = log_exception
    mock_container.exec_run.return_value = MagicMock(exit_code=4, output=clp_output)

    @contextmanager
    def _fake_run(**kwargs: object) -> Generator[ServiceContainer, None, None]:
        check_fn = kwargs["check"]
        assert callable(check_fn)
        svc = ServiceContainer(container=mock_container, host="127.0.0.1", port=50000)
        if expected_exception is None:
            assert check_fn(svc) is False
        else:
            with pytest.raises(expected_exception) as exc_info:
                check_fn(svc)
            if expected_exception is RuntimeError:
                assert "SQL1042C" in str(exc_info.value)
        yield svc

    container_service = MagicMock()
    container_service.temp_dir = tmp_path
    container_service.run.side_effect = _fake_run

    with db2.provide_db2_service(
        container_service=container_service,
        db2_image=DEFAULT_DB2_IMAGE,
        db2_dbname="pytestdb",
        db2_username="db2inst1",
        db2_password="pw",
        db2_startup_timeout=300,
        xdist_db2_isolation_level="database",
        activate_database=False,
    ):
        pass
