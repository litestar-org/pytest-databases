"""Tests for Microsoft SQL Server container service fixtures."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock

import pytest
from docker.errors import APIError

from pytest_databases.docker import mssql
from pytest_databases.docker.mssql import (
    DEFAULT_MSSQL_STARTUP_TIMEOUT,
    MSSQLService,
    _prepare_database,
    exec_sqlcmd,
    mssql_2022_image,
    mssql_2022_service,
    mssql_2025_image,
    mssql_2025_service,
    mssql_command,
    mssql_env,
    mssql_init_sql,
    mssql_mem_limit,
    mssql_platform,
    mssql_service,
    mssql_shm_size,
    mssql_startup_timeout,
    mssql_tmpfs,
    provide_mssql_service,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import PLATFORM_PROCESSOR, assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence
    from pathlib import Path

    from pytest_databases.types import XdistIsolationLevel


def test_plugin_imports_without_pymssql(pytester: pytest.Pytester) -> None:
    """Verify mssql plugin imports cleanly without pymssql installed."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.mssql",
        ("pymssql", "pyodbc"),
        expected_attrs=("MSSQLService", "provide_mssql_service", "mssql_service"),
    )


def test_mssql_sqlcmd_fallback_and_images() -> None:
    """Verify exec_sqlcmd falls back across sqlcmd binary locations and image fixtures exist."""
    assert unwrap_fixture(mssql_2022_image)() == "mcr.microsoft.com/mssql/server:2022-latest"
    assert unwrap_fixture(mssql_2025_image)() == "mcr.microsoft.com/mssql/server:2025-latest"

    mock_container = MagicMock()
    mock_container.exec_run.side_effect = [
        MagicMock(exit_code=127, output=b"executable file not found"),
        MagicMock(exit_code=0, output=b"1\n"),
    ]
    exit_code, output = exec_sqlcmd(mock_container, "SELECT 1")
    assert exit_code == 0
    assert output == b"1\n"
    assert mock_container.exec_run.call_count == 2
    first_call = mock_container.exec_run.call_args_list[0]
    first_cmd = first_call.args[0]
    second_cmd = mock_container.exec_run.call_args_list[1].args[0]
    assert first_cmd[0] == "/opt/mssql-tools18/bin/sqlcmd"
    assert second_cmd[0] == "/opt/mssql-tools/bin/sqlcmd"
    assert "-P" not in first_cmd
    assert first_call.kwargs["environment"] == {"SQLCMDPASSWORD": mssql.MSSQL_PASSWORD}


@pytest.mark.parametrize(
    ("image", "expected_name"),
    [
        ("mcr.microsoft.com/mssql/server:2022-latest", "mssql-2022"),
        ("mcr.microsoft.com/mssql/server:2019-latest", "mssql"),
    ],
)
def test_mssql_service_reuses_2022_container_for_default_image(
    monkeypatch: pytest.MonkeyPatch,
    image: str,
    expected_name: str,
) -> None:
    """Verify mssql_service shares the mssql_2022_service container only when it runs the 2022 image."""
    captured: dict[str, object] = {}

    @contextmanager
    def fake_provide(**kwargs: object) -> Generator[str, None, None]:
        captured.update(kwargs)
        yield "service"

    monkeypatch.setattr(mssql, "provide_mssql_service", fake_provide)
    fixture_gen = unwrap_fixture(mssql_service)(
        MagicMock(),
        "database",
        image,
        "mcr.microsoft.com/mssql/server:2022-latest",
        "sa",
        "secret",
        "db",
        None,
        DEFAULT_MSSQL_STARTUP_TIMEOUT,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )

    assert next(fixture_gen) == "service"
    assert captured["name"] == expected_name
    assert captured["image"] == image


@pytest.fixture(scope="module")
def mssql_test_helpers() -> str:
    """Return shared SQL Server sqlcmd test helper code.

    Returns:
        Helper Python source code string.
    """
    return """
    def run_mssql(service, sql, database=None):
        prefix = "" if sql.lstrip().upper().startswith(("ALTER", "CREATE", "DROP")) else "SET NOCOUNT ON; "
        result = service.container.exec_run([
            "/opt/mssql-tools18/bin/sqlcmd",
            "-C",
            "-b",
            "-S",
            "localhost,1433",
            "-U",
            service.user,
            "-P",
            service.password,
            "-d",
            database or service.database,
            "-h",
            "-1",
            "-W",
            "-Q",
            f"{prefix}{sql}",
        ])
        assert result.exit_code == 0, result.output.decode(errors="replace")
        return [line.strip() for line in result.output.decode().splitlines() if line.strip()]
    """


@pytest.mark.skipif(PLATFORM_PROCESSOR == "arm", reason="SQL Server container image is not supported on ARM")
@pytest.mark.parametrize(
    ("service_fixtures", "verify_shared_container"),
    [
        pytest.param(("mssql_service", "mssql_2022_service"), True, id="mssql-2022"),
        pytest.param(("mssql_2025_service",), False, id="mssql-2025"),
    ],
)
def test_service_fixture(
    pytester: pytest.Pytester,
    mssql_test_helpers: str,
    service_fixtures: tuple[str, ...],
    verify_shared_container: bool,
) -> None:
    """Verify each SQL Server service fixture starts and executes T-SQL queries with custom credentials."""
    params = ", ".join(service_fixtures)
    primary = service_fixtures[0]
    shared_check = (
        "\n        assert mssql_service.container.id == mssql_2022_service.container.id"
        if verify_shared_container
        else ""
    )
    pytester.makepyfile(f"""
    import pytest

    pytest_plugins = ["pytest_databases.docker.mssql"]

    @pytest.fixture(scope="session")
    def mssql_user():
        return "custom_mssql_user"

    @pytest.fixture(scope="session")
    def mssql_password():
        return "Custom-secret1"

    @pytest.fixture(scope="session")
    def mssql_database():
        return "custom_mssql_database"

    {mssql_test_helpers}

    def test({params}):{shared_check}
        service = {primary}
        assert service.user == "custom_mssql_user"
        assert service.password == "Custom-secret1"
        assert service.database == "custom_mssql_database"
        assert run_mssql(service, "SELECT 1 AS is_available") == ["1"]
        run_mssql(service, "CREATE TABLE simple_table (the_value int)")
        run_mssql(service, "INSERT INTO simple_table VALUES (1)")
        assert run_mssql(service, "SELECT the_value FROM simple_table") == ["1"]
        run_mssql(service, "DROP TABLE simple_table")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


@pytest.mark.skipif(PLATFORM_PROCESSOR == "arm", reason="SQL Server container image is not supported on ARM")
def test_xdist_isolate_database(pytester: pytest.Pytester, mssql_test_helpers: str) -> None:
    """Verify mssql_service isolates databases per pytest-xdist worker."""
    pytester.makepyfile(f"""
    pytest_plugins = ["pytest_databases.docker.mssql"]

    {mssql_test_helpers}

    def test_1(mssql_service):
        run_mssql(mssql_service, "CREATE TABLE simple_table (the_value int)")

    def test_2(mssql_service):
        run_mssql(mssql_service, "CREATE TABLE simple_table (the_value int)")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "-vv")
    result.assert_outcomes(passed=2)


@pytest.mark.skipif(PLATFORM_PROCESSOR == "arm", reason="SQL Server container image is not supported on ARM")
def test_xdist_isolate_server(pytester: pytest.Pytester, mssql_test_helpers: str) -> None:
    """Verify mssql_service isolates server containers per pytest-xdist worker."""
    pytester.makepyfile(f"""
    import pytest

    pytest_plugins = ["pytest_databases.docker.mssql"]

    @pytest.fixture(scope="session")
    def xdist_mssql_isolation_level():
        return "server"

    {mssql_test_helpers}

    def test_1(mssql_service):
        run_mssql(mssql_service, "CREATE DATABASE db_test", database="master")

    def test_2(mssql_service):
        run_mssql(mssql_service, "CREATE DATABASE db_test", database="master")
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "-vv")
    result.assert_outcomes(passed=2)


@pytest.mark.parametrize(
    ("worker_num", "isolation_level", "user", "expected_name", "expected_db"),
    [
        (None, "database", "sa", "mssql", "db"),
        (1, "database", "custom_user", "mssql", "db_1"),
        (2, "server", "sa", "mssql_2", "db"),
    ],
)
def test_provide_mssql_service_and_prepare_database_branches(
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int | None,
    isolation_level: XdistIsolationLevel,
    user: str,
    expected_name: str,
    expected_db: str,
) -> None:
    """Verify provide_mssql_service xdist modes, custom user creation, and retry exhaustion."""
    monkeypatch.setattr("pytest_databases.docker.mssql.time.sleep", lambda _s: None)
    monkeypatch.setattr("pytest_databases.docker.mssql.get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr("pytest_databases.docker.mssql.tcp_port_open", lambda _h, _p: True)
    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    svc_container = ServiceContainer(host="127.0.0.1", port=1433, container=mock_container)
    mock_docker.run.return_value.__enter__.return_value = svc_container

    with provide_mssql_service(
        docker_service=mock_docker,
        xdist_mssql_isolation_level=isolation_level,
        image="mcr.microsoft.com/mssql/server:2022-latest",
        name="mssql",
        mssql_user=user,
        mssql_password="Secret-password1",
        mssql_database="db",
    ) as service:
        assert isinstance(service, MSSQLService)
        assert service.database == expected_db

    check = mock_docker.run.call_args.kwargs["check"]
    assert mock_docker.run.call_args.kwargs["name"] == expected_name
    assert check(svc_container) is True
    monkeypatch.setattr("pytest_databases.docker.mssql.tcp_port_open", lambda _h, _p: False)
    exec_calls_before = mock_container.exec_run.call_count
    assert check(svc_container) is False
    assert mock_container.exec_run.call_count == exec_calls_before
    monkeypatch.setattr("pytest_databases.docker.mssql.tcp_port_open", lambda _h, _p: True)
    mock_container.exec_run.side_effect = APIError("boom")
    assert check(svc_container) is False

    mock_container.exec_run.side_effect = None
    mock_container.exec_run.return_value = MagicMock(exit_code=1, output=b"not ready")
    with pytest.raises(RuntimeError, match="could not be prepared"):
        _prepare_database(
            mock_container,
            database="db",
            user="sa",
            password="Secret-password1",
        )

    mock_container.exec_run.side_effect = [
        MagicMock(exit_code=0, output=b""),
        MagicMock(exit_code=1, output=b"login err"),
    ] * 15
    with pytest.raises(RuntimeError, match="could not be prepared"):
        _prepare_database(
            mock_container,
            database="db",
            user="custom_user",
            password="Secret-password1",
        )


def test_mssql_all_fixtures_inprocess(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise all MSSQL session fixtures in-process with a mocked provide_mssql_service."""
    for env_var in (
        "MSSQL_IMAGE",
        "MSSQL_VERSION",
        "MSSQL_USER",
        "MSSQL_PASSWORD",
        "MSSQL_DATABASE",
        "MSSQL_PORT",
        "MSSQL_STARTUP_TIMEOUT",
        "MSSQL_SHM_SIZE",
        "MSSQL_MEM_LIMIT",
        "MSSQL_COMMAND",
        "MSSQL_PLATFORM",
    ):
        monkeypatch.delenv(env_var, raising=False)
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest
    from pytest_databases.docker import mssql as mssql_mod
    from pytest_databases.docker.mssql import DEFAULT_MSSQL_STARTUP_TIMEOUT, MSSQLService

    pytest_plugins = ["pytest_databases.docker.mssql"]

    @pytest.fixture(scope="session")
    def docker_service():
        return MagicMock()

    @contextmanager
    def _fake_provide(**kwargs):
        yield MSSQLService(
            host="127.0.0.1",
            port=1433,
            container=MagicMock(),
            database=kwargs["mssql_database"],
            user=kwargs["mssql_user"],
            password=kwargs["mssql_password"],
        )

    def test_all(request):
        none_by_default = {
            "mssql_port",
            "mssql_shm_size",
            "mssql_mem_limit",
            "mssql_tmpfs",
            "mssql_env",
            "mssql_command",
            "mssql_platform",
            "mssql_init_sql",
        }
        assert DEFAULT_MSSQL_STARTUP_TIMEOUT == 180
        with patch.object(mssql_mod, "provide_mssql_service", _fake_provide):
            for name in mssql_mod.__all__:
                if name.isupper() or name in {"MSSQLService", "ensure_mssql_login", "provide_mssql_service", "exec_sqlcmd"}:
                    continue
                val = request.getfixturevalue(name)
                if name == "mssql_startup_timeout":
                    assert val == 180
                elif name in none_by_default:
                    assert val is None
                else:
                    assert val is not None
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_exec_sqlcmd_go_batches_sql_file_and_mssql_options(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify multi-batch GO staging, sql_file upload/cleanup, empty password handling, and service options."""
    monkeypatch.setattr(mssql, "get_xdist_worker_num", lambda: None)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(mssql.tempfile, "tempdir", str(tmp_path))

    mock_container = MagicMock()
    mock_container.id = "mssqlcid123456"
    mock_container.put_archive.return_value = True
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")

    script = tmp_path / "batches.sql"
    script.write_text("CREATE VIEW v AS SELECT 1 AS c;\nGO\nSELECT c FROM v;\n", encoding="utf-8")

    code, out = exec_sqlcmd(mock_container, sql_file=script, database="appdb", password="", query_timeout=15)
    assert (code, out) == (0, b"1\n")
    mock_container.put_archive.assert_called_once()
    sqlcmd_call = mock_container.exec_run.call_args_list[0]
    cleanup_call = mock_container.exec_run.call_args_list[1]
    assert "-P" in sqlcmd_call.args[0]
    assert "-t" in sqlcmd_call.args[0] and "15" in sqlcmd_call.args[0]
    assert "-i" in sqlcmd_call.args[0]
    assert sqlcmd_call.kwargs["environment"] is None
    assert cleanup_call.args[0][:2] == ["rm", "-f"]

    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=21433,
        container=mock_container,
    )
    with provide_mssql_service(
        docker_service=mock_docker,
        xdist_mssql_isolation_level="database",
        image="mcr.microsoft.com/mssql/server:2022-latest",
        name="mssql-2022",
        mssql_user="sa",
        mssql_password="Secret-password1",
        mssql_database="telemetry",
        host_port=21433,
        env={"MSSQL_AGENT_ENABLED": "true", "MSSQL_PID": "Standard"},
        mem_limit="4g",
        shm_size="512m",
        init_sql="ALTER DATABASE [telemetry] SET QUERY_STORE = ON;\nGO\nSELECT 1;",
    ) as svc:
        assert svc.port == 21433
        assert svc.exec_sql("SELECT 1") == (0, b"1\n")

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["env"]["MSSQL_AGENT_ENABLED"] == "true"
    assert run_kwargs["env"]["MSSQL_PID"] == "Standard"
    assert run_kwargs["mem_limit"] == "4g"
    assert run_kwargs["shm_size"] == "512m"

    with pytest.raises(ValueError, match="exactly one"):
        exec_sqlcmd(mock_container)
    with pytest.raises(ValueError, match="exactly one"):
        exec_sqlcmd(mock_container, "SELECT 1", sql_file=script)
    with pytest.raises(ValueError, match="query_timeout"):
        exec_sqlcmd(mock_container, "SELECT 1", query_timeout=-1)


def test_mssql_login_url_connection_config_and_version_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``ensure_mssql_login``, ``MSSQLService`` URL/config helpers, and ``MSSQL_VERSION`` image selection."""
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"")
    service = MSSQLService(
        container=mock_container,
        host="127.0.0.1",
        port=11433,
        user="sa",
        password="Super-secret1",
        database="appdb",
    )
    assert service.connection_config == {
        "host": "127.0.0.1",
        "port": 11433,
        "user": "sa",
        "password": "Super-secret1",
        "database": "appdb",
    }
    assert (
        service.url() == "mssql+pyodbc://sa:Super-secret1@127.0.0.1:11433/appdb"
        "?driver=ODBC%20Driver%2018%20for%20SQL%20Server&encrypt=no&TrustServerCertificate=yes"
    )
    assert (
        service.url("mssql+pyodbc", driver="ODBC Driver 17 for SQL Server", query={"encrypt": "yes"})
        == "mssql+pyodbc://sa:Super-secret1@127.0.0.1:11433/appdb"
        "?driver=ODBC%20Driver%2017%20for%20SQL%20Server&encrypt=yes&TrustServerCertificate=yes"
    )

    service.ensure_login("app_writer", "WriterPass!1", role="db_datawriter")
    assert mock_container.exec_run.call_count == 2
    login_cmd = mock_container.exec_run.call_args_list[0].args[0]
    role_cmd = mock_container.exec_run.call_args_list[1].args[0]
    assert "CREATE LOGIN [app_writer]" in login_cmd[-1]
    assert "ALTER ROLE [db_datawriter] ADD MEMBER [app_writer]" in role_cmd[-1]

    with pytest.raises(ValueError, match="login user must be non-empty"):
        mssql.ensure_mssql_login(mock_container, "", "pw")

    monkeypatch.delenv("MSSQL_IMAGE", raising=False)
    monkeypatch.delenv("MSSQL_VERSION", raising=False)
    img22 = unwrap_fixture(mssql_2022_image)()
    img25 = unwrap_fixture(mssql_2025_image)()
    assert unwrap_fixture(mssql.mssql_image)(img22, img25) == img22
    monkeypatch.setenv("MSSQL_VERSION", "2025")
    assert unwrap_fixture(mssql.mssql_image)(img22, img25) == img25
    monkeypatch.setenv("MSSQL_VERSION", "2022")
    assert unwrap_fixture(mssql.mssql_image)(img22, img25) == img22
    monkeypatch.setenv("MSSQL_IMAGE", "custom/mssql:2025-custom")
    assert unwrap_fixture(mssql.mssql_image)(img22, img25) == "custom/mssql:2025-custom"


def test_exec_sqlcmd_caches_discovered_binary_per_container(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify exec_sqlcmd caches discovered sqlcmd binary per container ID and evicts stale entries."""
    monkeypatch.setattr(mssql, "_SQLCMD_CACHE", {})

    container_a = MagicMock()
    container_a.id = "mssql-container-aaa111"
    container_a.exec_run.side_effect = [
        MagicMock(exit_code=127, output=b"executable file not found"),
        MagicMock(exit_code=0, output=b"1\n"),
    ]
    assert exec_sqlcmd(container_a, "SELECT 1") == (0, b"1\n")
    assert container_a.exec_run.call_count == 2
    assert container_a.exec_run.call_args_list[0].args[0][0] == "/opt/mssql-tools18/bin/sqlcmd"
    assert container_a.exec_run.call_args_list[1].args[0][0] == "/opt/mssql-tools/bin/sqlcmd"

    container_a.exec_run.reset_mock()
    container_a.exec_run.side_effect = [MagicMock(exit_code=0, output=b"2\n")]
    assert exec_sqlcmd(container_a, "SELECT 2") == (0, b"2\n")
    assert container_a.exec_run.call_count == 1
    assert container_a.exec_run.call_args_list[0].args[0][0] == "/opt/mssql-tools/bin/sqlcmd"

    container_b = MagicMock()
    container_b.id = "mssql-container-bbb222"
    container_b.exec_run.return_value = MagicMock(exit_code=0, output=b"3\n")
    assert exec_sqlcmd(container_b, "SELECT 3") == (0, b"3\n")
    assert container_b.exec_run.call_count == 1
    assert container_b.exec_run.call_args_list[0].args[0][0] == "/opt/mssql-tools18/bin/sqlcmd"

    container_a.exec_run.reset_mock()
    container_a.exec_run.side_effect = [
        MagicMock(exit_code=127, output=b"no such file"),
        MagicMock(exit_code=127, output=b"executable file not found"),
        MagicMock(exit_code=0, output=b"4\n"),
    ]
    assert exec_sqlcmd(container_a, "SELECT 4") == (0, b"4\n")
    assert container_a.exec_run.call_count == 3
    assert container_a.exec_run.call_args_list[0].args[0][0] == "/opt/mssql-tools/bin/sqlcmd"
    assert container_a.exec_run.call_args_list[1].args[0][0] == "/opt/mssql-tools18/bin/sqlcmd"
    assert container_a.exec_run.call_args_list[2].args[0][0] == "sqlcmd"

    container_a.exec_run.reset_mock()
    container_a.exec_run.side_effect = [MagicMock(exit_code=0, output=b"5\n")]
    assert exec_sqlcmd(container_a, "SELECT 5") == (0, b"5\n")
    assert container_a.exec_run.call_count == 1
    assert container_a.exec_run.call_args_list[0].args[0][0] == "sqlcmd"


@pytest.mark.parametrize(
    ("container_id", "should_cache"),
    [
        pytest.param("  mssql-trimmed-id  ", True, id="trimmed-string-id"),
        pytest.param("   ", False, id="blank-string-id"),
        pytest.param(MagicMock(), False, id="mock-non-string-id"),
    ],
)
def test_exec_sqlcmd_cache_key_filtering_and_bound(
    monkeypatch: pytest.MonkeyPatch,
    container_id: object,
    should_cache: bool,
) -> None:
    """Verify _SQLCMD_CACHE skips non-string/blank IDs and bounds entries at _SQLCMD_CACHE_MAX_ENTRIES."""
    monkeypatch.setattr(mssql, "_SQLCMD_CACHE", {})
    container = MagicMock()
    container.id = container_id
    container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")

    assert exec_sqlcmd(container, "SELECT 1") == (0, b"1\n")
    assert bool(mssql._SQLCMD_CACHE) is should_cache

    monkeypatch.setattr(mssql, "_SQLCMD_CACHE", {})
    monkeypatch.setattr(mssql, "_SQLCMD_CACHE_MAX_ENTRIES", 2)
    for idx in range(3):
        bounded_container = MagicMock()
        bounded_container.id = f"cid-{idx}"
        bounded_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
        exec_sqlcmd(bounded_container, "SELECT 1")
    assert list(mssql._SQLCMD_CACHE) == ["cid-1", "cid-2"]


def test_mssql_propagates_session_lock_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify provide_mssql_service writes database lock and init marker files under docker_service.temp_dir."""
    monkeypatch.setattr(mssql, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mssql, "_SQLCMD_CACHE", {})
    mock_container = MagicMock()
    mock_container.id = "mssqlcid123456"
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    mock_docker = MagicMock()
    mock_docker.temp_dir = tmp_path
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=1433,
        container=mock_container,
    )

    with provide_mssql_service(
        docker_service=mock_docker,
        xdist_mssql_isolation_level="database",
        image="mcr.microsoft.com/mssql/server:2022-latest",
        name="mssql",
        mssql_user="sa",
        mssql_password="Secret-password1",
        mssql_database="appdb",
        init_sql="SELECT 1;",
    ):
        pass

    assert (tmp_path / "pytest-databases-mssql-mssqlcid1234.lock").exists()
    assert len(list(tmp_path.glob("pytest-databases-init-*.done"))) == 1


@pytest.mark.parametrize(
    ("fixture_fn", "env_var", "env_value", "expected"),
    [
        (mssql_startup_timeout, "MSSQL_STARTUP_TIMEOUT", None, 180),
        (mssql_startup_timeout, "MSSQL_STARTUP_TIMEOUT", "  ", 180),
        (mssql_startup_timeout, "MSSQL_STARTUP_TIMEOUT", " 240 ", 240),
        (mssql_startup_timeout, "MSSQL_STARTUP_TIMEOUT", "0", ValueError),
        (mssql_startup_timeout, "MSSQL_STARTUP_TIMEOUT", "-5", ValueError),
        (mssql_startup_timeout, "MSSQL_STARTUP_TIMEOUT", "invalid", ValueError),
        (mssql_shm_size, "MSSQL_SHM_SIZE", None, None),
        (mssql_shm_size, "MSSQL_SHM_SIZE", " 512m ", "512m"),
        (mssql_mem_limit, "MSSQL_MEM_LIMIT", None, None),
        (mssql_mem_limit, "MSSQL_MEM_LIMIT", " 4g ", "4g"),
        (mssql_platform, "MSSQL_PLATFORM", None, None),
        (mssql_platform, "MSSQL_PLATFORM", " linux/amd64 ", "linux/amd64"),
        (mssql_command, "MSSQL_COMMAND", None, None),
        (mssql_command, "MSSQL_COMMAND", "   ", None),
        (
            mssql_command,
            "MSSQL_COMMAND",
            '/opt/mssql/bin/sqlservr --accept-eula "y"',
            ["/opt/mssql/bin/sqlservr", "--accept-eula", "y"],
        ),
    ],
)
def test_mssql_tuning_env_fixtures(
    monkeypatch: pytest.MonkeyPatch,
    fixture_fn: object,
    env_var: str,
    env_value: str | None,
    expected: object,
) -> None:
    """Verify MSSQL tuning fixtures parse environment variables and validate timeout values."""
    if env_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, env_value)
    fn = unwrap_fixture(fixture_fn)
    if expected is ValueError:
        with pytest.raises(ValueError):
            fn()
    else:
        assert fn() == expected


@pytest.mark.parametrize("bad_timeout", [0, -1, True, False, "180", 1.5])
def test_provide_mssql_service_rejects_invalid_timeout(bad_timeout: object) -> None:
    """Verify provide_mssql_service validates timeout as a positive non-bool int before starting."""
    mock_docker = MagicMock()
    with (
        pytest.raises(ValueError, match="timeout must be a positive integer"),
        provide_mssql_service(
            docker_service=mock_docker,
            xdist_mssql_isolation_level="database",
            image="mcr.microsoft.com/mssql/server:2022-latest",
            name="mssql",
            mssql_user="sa",
            mssql_password="Secret-password1",
            mssql_database="db",
            timeout=cast("int", bad_timeout),
        ),
    ):
        pass
    mock_docker.run.assert_not_called()


@pytest.mark.parametrize(
    ("service_fixture", "expected_name"),
    [
        ("mssql_2022_service", "mssql-2022"),
        ("mssql_2025_service", "mssql-2025"),
        ("mssql_service", "mssql-2022"),
    ],
)
@pytest.mark.parametrize(
    ("command_value", "expected_command"),
    [
        (("/opt/mssql/bin/sqlservr", "--flag"), ["/opt/mssql/bin/sqlservr", "--flag"]),
        ("/opt/mssql/bin/sqlservr", "/opt/mssql/bin/sqlservr"),
        (None, None),
    ],
)
def test_mssql_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    service_fixture: str,
    expected_name: str,
    command_value: str | Sequence[str] | None,
    expected_command: str | list[str] | None,
) -> None:
    """Verify MSSQL service fixtures forward tuning, platform, command, env, and init_sql options."""
    monkeypatch.setattr(mssql, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mssql, "tcp_port_open", lambda _h, _p: True)
    monkeypatch.setattr(mssql, "_SQLCMD_CACHE", {})

    mock_container = MagicMock()
    mock_container.id = "mssqlcid_tuning_1"
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    mock_docker = MagicMock()
    mock_docker.temp_dir = tmp_path
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=1433,
        container=mock_container,
    )

    assert unwrap_fixture(mssql_tmpfs)() is None
    assert unwrap_fixture(mssql_env)() is None
    assert unwrap_fixture(mssql_init_sql)() is None

    env_override: Mapping[str, str] = {"MSSQL_AGENT_ENABLED": "true", "MSSQL_SA_PASSWORD": "Override-Password1"}
    tmpfs_override = {"/var/opt/mssql/tmp": "size=64m"}
    init_sql_override = ("SELECT 1;",)

    if service_fixture == "mssql_2022_service":
        gen = unwrap_fixture(mssql_2022_service)(
            docker_service=mock_docker,
            xdist_mssql_isolation_level="database",
            mssql_2022_image="mcr.microsoft.com/mssql/server:2022-latest",
            mssql_user="sa",
            mssql_password="Secret-password1",
            mssql_database="appdb",
            mssql_port=11433,
            mssql_startup_timeout=240,
            mssql_shm_size="512m",
            mssql_mem_limit="4g",
            mssql_tmpfs=tmpfs_override,
            mssql_env=env_override,
            mssql_command=command_value,
            mssql_platform="linux/amd64",
            mssql_init_sql=init_sql_override,
        )
    elif service_fixture == "mssql_2025_service":
        gen = unwrap_fixture(mssql_2025_service)(
            docker_service=mock_docker,
            xdist_mssql_isolation_level="database",
            mssql_2025_image="mcr.microsoft.com/mssql/server:2025-latest",
            mssql_user="sa",
            mssql_password="Secret-password1",
            mssql_database="appdb",
            mssql_port=11433,
            mssql_startup_timeout=240,
            mssql_shm_size="512m",
            mssql_mem_limit="4g",
            mssql_tmpfs=tmpfs_override,
            mssql_env=env_override,
            mssql_command=command_value,
            mssql_platform="linux/amd64",
            mssql_init_sql=init_sql_override,
        )
    else:
        gen = unwrap_fixture(mssql_service)(
            docker_service=mock_docker,
            xdist_mssql_isolation_level="database",
            mssql_image="mcr.microsoft.com/mssql/server:2022-latest",
            mssql_2022_image="mcr.microsoft.com/mssql/server:2022-latest",
            mssql_user="sa",
            mssql_password="Secret-password1",
            mssql_database="appdb",
            mssql_port=11433,
            mssql_startup_timeout=240,
            mssql_shm_size="512m",
            mssql_mem_limit="4g",
            mssql_tmpfs=tmpfs_override,
            mssql_env=env_override,
            mssql_command=command_value,
            mssql_platform="linux/amd64",
            mssql_init_sql=init_sql_override,
        )

    service = next(gen)
    assert isinstance(service, MSSQLService)
    with pytest.raises(StopIteration):
        next(gen)

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["name"] == expected_name
    assert run_kwargs["host_port"] == 11433
    assert run_kwargs["timeout"] == 240
    assert run_kwargs["shm_size"] == "512m"
    assert run_kwargs["mem_limit"] == "4g"
    assert run_kwargs["tmpfs"] == tmpfs_override
    assert run_kwargs["command"] == expected_command
    assert run_kwargs["platform"] == "linux/amd64"
    assert type(run_kwargs["env"]) is dict
    assert run_kwargs["env"]["MSSQL_AGENT_ENABLED"] == "true"
    assert run_kwargs["env"]["MSSQL_SA_PASSWORD"] == "Override-Password1"
    exec_envs = [call.kwargs.get("environment") for call in mock_container.exec_run.call_args_list]
    assert any(env == {"SQLCMDPASSWORD": "Override-Password1"} for env in exec_envs)
    init_cmds = [call.args[0][-1] for call in mock_container.exec_run.call_args_list]
    assert "SELECT 1;" in init_cmds
