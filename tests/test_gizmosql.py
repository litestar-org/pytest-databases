"""Tests for GizmoSQL container service fixtures."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from pytest_databases.docker import gizmosql as gizmosql_mod
from pytest_databases.docker.gizmosql import (
    DEFAULT_GIZMOSQL_STARTUP_TIMEOUT,
    GizmoSQLService,
    exec_gizmosql,
    gizmosql_duckdb_port,
    gizmosql_duckdb_service,
    gizmosql_env,
    gizmosql_mem_limit,
    gizmosql_platform,
    gizmosql_port,
    gizmosql_sqlite_port,
    gizmosql_sqlite_service,
    gizmosql_startup_timeout,
    gizmosql_tmpfs,
    provide_deprecated_gizmosql_connection,
    provide_gizmosql_service,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from pytest import Pytester

    from pytest_databases.types import XdistIsolationLevel


def test_plugin_imports_without_adbc_driver_flightsql(pytester: Pytester) -> None:
    """Verify the GizmoSQL plugin imports cleanly without optional Flight SQL client libraries."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.gizmosql",
        ("adbc_driver_flightsql", "pyarrow"),
        expected_attrs=("GizmoSQLService", "provide_gizmosql_service", "gizmosql_service"),
    )


def test_gizmosql_service_properties_and_exec() -> None:
    container = MagicMock()
    container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    service = GizmoSQLService(
        host="127.0.0.1",
        port=31337,
        container=container,
        username="gizmosql_username",
        password="gizmosql_password",
        backend="sqlite",
    )
    assert service.uri == "grpc+tls://127.0.0.1:31337"
    assert service.backend == "sqlite"
    assert service.connection_kwargs == {
        "username": "gizmosql_username",
        "password": "gizmosql_password",
        "adbc.flight.sql.client_option.tls_skip_verify": "true",
    }
    code, out = exec_gizmosql(container, "SELECT 1", user="gizmosql_username", password="gizmosql_password")
    assert code == 0
    assert out == b"1\n"


@pytest.mark.parametrize(
    ("worker_num", "isolation_level", "expected_name"),
    [
        pytest.param(None, "database", "gizmosql-sqlite", id="no-xdist"),
        pytest.param(0, "database", "gizmosql-sqlite_0", id="database-gw0"),
        pytest.param(3, "database", "gizmosql-sqlite_3", id="database-gw3"),
        pytest.param(3, "server", "gizmosql-sqlite_3", id="server-gw3"),
    ],
)
def test_provide_gizmosql_service_container_per_worker(
    worker_num: int | None,
    isolation_level: XdistIsolationLevel,
    expected_name: str,
) -> None:
    container = MagicMock()
    docker_service = MagicMock()
    docker_service.run.return_value.__enter__.return_value = MagicMock(
        host="127.0.0.1",
        port=31337,
        container=container,
    )
    with (
        patch("pytest_databases.docker.gizmosql.get_xdist_worker_num", return_value=worker_num),
        provide_gizmosql_service(
            docker_service=docker_service,
            isolation_level=isolation_level,
            image="gizmodata/gizmosql:latest",
            username="u",
            password="p",
            backend="sqlite",
        ) as svc,
    ):
        assert svc.backend == "sqlite"
    run_kwargs = docker_service.run.call_args.kwargs
    assert run_kwargs["name"] == expected_name
    assert run_kwargs["env"]["DATABASE_BACKEND"] == "sqlite"
    assert run_kwargs["transient"] is (isolation_level == "server")


@pytest.mark.parametrize(
    ("exit_code", "output", "expected"),
    [
        pytest.param(0, b"probe\n4242\n", True, id="exact-value"),
        pytest.param(0, b"| probe |\n| 4242  |\n", True, id="table-format"),
        pytest.param(0, b"connected to localhost:31337\n", False, id="banner-with-1"),
        pytest.param(0, b"42420\n", False, id="partial-value"),
        pytest.param(1, b"4242\n", False, id="non-zero-exit"),
    ],
)
def test_provide_gizmosql_service_readiness_matches_exact_value(
    monkeypatch: pytest.MonkeyPatch, exit_code: int, output: bytes, expected: bool
) -> None:
    container = MagicMock()
    container.exec_run.return_value = MagicMock(exit_code=exit_code, output=output)
    docker_service = MagicMock()
    docker_service.run.return_value.__enter__.return_value = MagicMock(
        host="127.0.0.1",
        port=31337,
        container=container,
    )
    with provide_gizmosql_service(
        docker_service=docker_service,
        isolation_level="database",
        image="gizmodata/gizmosql:latest",
        username="u",
        password="p",
        backend="duckdb",
    ) as svc:
        check = docker_service.run.call_args.kwargs["check"]
        monkeypatch.setattr("pytest_databases.docker.gizmosql.tcp_port_open", lambda _host, _port: False)
        assert check(svc) is False
        container.exec_run.assert_not_called()
        monkeypatch.setattr("pytest_databases.docker.gizmosql.tcp_port_open", lambda _host, _port: True)
        assert check(svc) is expected
    command = container.exec_run.call_args.args[0]
    assert command[command.index("--command") + 1] == "SELECT 4242 AS probe"


def test_deprecated_gizmosql_connection_emits_warning() -> None:
    service = GizmoSQLService(
        host="127.0.0.1",
        port=31337,
        container=MagicMock(),
        username="u",
        password="p",
    )
    fake_conn = MagicMock()
    fake_flightsql = MagicMock()
    fake_flightsql.connect.return_value.__enter__.return_value = fake_conn
    with (
        patch("importlib.import_module", return_value=fake_flightsql),
        pytest.deprecated_call(match="gizmosql_connection"),
    ):
        gen = provide_deprecated_gizmosql_connection(service)
        assert next(gen) is fake_conn
        fake_flightsql.connect.assert_called_once_with(
            uri="grpc+tls://127.0.0.1:31337",
            db_kwargs=service.connection_kwargs,
            autocommit=True,
        )
        with pytest.raises(StopIteration):
            next(gen)


GIZMOSQL_TEST_HELPERS = """
from pytest_databases.docker.gizmosql import exec_gizmosql

def run_gizmosql(service, sql):
    exit_code, output = exec_gizmosql(
        service.container,
        sql,
        user=service.username,
        password=service.password,
    )
    decoded = output.decode(errors="replace").strip()
    assert exit_code == 0, decoded
    return decoded
"""


def test_backend_specific_service_fixtures(pytester: Pytester) -> None:
    """Verify default, DuckDB, and SQLite GizmoSQL fixtures, credentials, and SQL execution."""
    pytester.makepyfile(f"""
from pytest_databases.docker.gizmosql import GizmoSQLService

pytest_plugins = ["pytest_databases.docker.gizmosql"]

{GIZMOSQL_TEST_HELPERS}

def configured_backend(service: GizmoSQLService) -> str:
    prefix = "DATABASE_BACKEND="
    return next(value.removeprefix(prefix) for value in service.container.attrs["Config"]["Env"] if value.startswith(prefix))


def test_backend_specific_services(
    gizmosql_service: GizmoSQLService,
    gizmosql_duckdb_service: GizmoSQLService,
    gizmosql_sqlite_service: GizmoSQLService,
) -> None:
    assert gizmosql_service is gizmosql_duckdb_service
    assert gizmosql_duckdb_service.container.id != gizmosql_sqlite_service.container.id
    assert "gizmosql-duckdb" in gizmosql_duckdb_service.container.name
    assert "gizmosql-sqlite" in gizmosql_sqlite_service.container.name
    assert gizmosql_duckdb_service.backend == "duckdb"
    assert gizmosql_sqlite_service.backend == "sqlite"
    assert configured_backend(gizmosql_duckdb_service) == "duckdb"
    assert configured_backend(gizmosql_sqlite_service) == "sqlite"
    assert "1" in run_gizmosql(gizmosql_duckdb_service, "SELECT 1")
    assert "1" in run_gizmosql(gizmosql_sqlite_service, "SELECT 1")


def test_service_fixture(gizmosql_service: GizmoSQLService) -> None:
    assert gizmosql_service.host is not None
    assert gizmosql_service.port > 0
    assert gizmosql_service.username == "gizmosql_username"
    assert gizmosql_service.password == "gizmosql_password"
    output = run_gizmosql(gizmosql_service, "SELECT 1")
    assert "1" in output


def test_service_ddl_dml(gizmosql_service: GizmoSQLService) -> None:
    \"\"\"Verify combined DDL and DML visibility under Flight SQL semantics.\"\"\"
    run_gizmosql(
        gizmosql_service,
        "CREATE TABLE test_table (id INTEGER, name VARCHAR); INSERT INTO test_table VALUES (1, 'test');",
    )
    output = run_gizmosql(gizmosql_service, "SELECT id, name FROM test_table")
    assert "1" in output
    assert "test" in output
""")

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=3)


@pytest.fixture(
    params=[
        pytest.param("gizmosql_duckdb_service", id="duckdb"),
        pytest.param("gizmosql_sqlite_service", id="sqlite"),
    ]
)
def gizmosql_backend_service(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.mark.parametrize(
    "isolation_override",
    [
        pytest.param("", id="default-isolation"),
        pytest.param(
            """
@pytest.fixture(scope="session")
def xdist_gizmosql_isolation_level():
    return "server"
""",
            id="server-isolation",
        ),
    ],
)
def test_xdist_container_per_worker(pytester: Pytester, gizmosql_backend_service: str, isolation_override: str) -> None:
    """Each xdist worker gets its own container per backend, whatever the isolation level."""
    pytester.makepyfile(f"""
import os

import pytest
from pytest_databases.docker.gizmosql import GizmoSQLService

pytest_plugins = ["pytest_databases.docker.gizmosql"]

{isolation_override}
{GIZMOSQL_TEST_HELPERS}

def assert_worker_container(service: GizmoSQLService) -> None:
    worker_num = int(os.environ["PYTEST_XDIST_WORKER"].removeprefix("gw"))
    assert f"gizmosql-{{service.backend}}_{{worker_num}}_" in service.container.name
    assert "4242" in run_gizmosql(service, "SELECT 4242")


def test_one({gizmosql_backend_service}: GizmoSQLService) -> None:
    assert_worker_container({gizmosql_backend_service})


def test_two({gizmosql_backend_service}: GizmoSQLService) -> None:
    assert_worker_container({gizmosql_backend_service})
""")

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)


def test_gizmosql_service_honors_image_fixture_override(pytester: Pytester) -> None:
    """Verify overriding the gizmosql_image fixture passes the custom image tag to docker_service.run."""
    pytester.makeconftest("""
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest

from pytest_databases.types import ServiceContainer

pytest_plugins = ["pytest_databases.docker.gizmosql"]


class RecordingDockerService:
    def __init__(self):
        self.images = []

    @contextmanager
    def run(self, *, image, **kwargs):
        self.images.append(image)
        yield ServiceContainer(host="127.0.0.1", port=31337, container=MagicMock())


@pytest.fixture(scope="session")
def docker_service():
    return RecordingDockerService()


@pytest.fixture(scope="session")
def gizmosql_image():
    return "registry.example.com/custom/gizmosql:1.2.3"
""")
    pytester.makepyfile("""
def test_override(gizmosql_service, gizmosql_sqlite_service, docker_service):
    assert docker_service.images == [
        "registry.example.com/custom/gizmosql:1.2.3",
        "registry.example.com/custom/gizmosql:1.2.3",
    ]
    assert gizmosql_service.username == "gizmosql_username"
    assert gizmosql_service.password == "gizmosql_password"
""")

    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_exec_gizmosql_retries_on_sigabrt() -> None:
    """Verify exec_gizmosql retries when gizmosql_client exits with 134 (SIGABRT)."""
    container = MagicMock()
    container.exec_run.side_effect = [
        MagicMock(exit_code=134, output=b"terminate called"),
        MagicMock(exit_code=0, output=b"1\n"),
    ]
    with patch("pytest_databases.docker.gizmosql.time.sleep"):
        code, output = exec_gizmosql(container, "SELECT 1;", user="u", password="p")
    assert code == 0
    assert output == b"1\n"
    assert container.exec_run.call_count == 2


def test_gizmosql_all_fixtures_inprocess(pytester: Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify GizmoSQL config and service fixtures execute in-process with mocked provider."""
    for env_var in (
        "GIZMOSQL_PORT",
        "GIZMOSQL_DUCKDB_PORT",
        "GIZMOSQL_SQLITE_PORT",
        "GIZMOSQL_STARTUP_TIMEOUT",
        "GIZMOSQL_MEM_LIMIT",
        "GIZMOSQL_PLATFORM",
    ):
        monkeypatch.delenv(env_var, raising=False)
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest

    pytest_plugins = ["pytest_databases.docker.gizmosql"]

    @pytest.fixture(scope="session")
    def docker_service() -> MagicMock:
        return MagicMock()

    def test_fixtures(request: pytest.FixtureRequest) -> None:
        mock_svc = MagicMock()
        captured_calls = []

        @contextmanager
        def fake_svc(*args, **kwargs):
            captured_calls.append(kwargs)
            yield mock_svc

        def fake_conn(*args, **kwargs):
            yield "conn"

        with (
            patch("pytest_databases.docker.gizmosql.provide_gizmosql_service", side_effect=fake_svc),
            patch("pytest_databases.docker.gizmosql.provide_deprecated_gizmosql_connection", side_effect=fake_conn),
        ):
            assert request.getfixturevalue("xdist_gizmosql_isolation_level") == "database"
            assert request.getfixturevalue("gizmosql_image") == "gizmodata/gizmosql:latest"
            assert request.getfixturevalue("gizmosql_username") == "gizmosql_username"
            assert request.getfixturevalue("gizmosql_password") == "gizmosql_password"
            assert request.getfixturevalue("gizmosql_port") is None
            assert request.getfixturevalue("gizmosql_duckdb_port") is None
            assert request.getfixturevalue("gizmosql_sqlite_port") is None
            assert request.getfixturevalue("gizmosql_startup_timeout") == 90
            assert request.getfixturevalue("gizmosql_tmpfs") is None
            assert request.getfixturevalue("gizmosql_mem_limit") is None
            assert request.getfixturevalue("gizmosql_env") is None
            assert request.getfixturevalue("gizmosql_platform") is None
            assert request.getfixturevalue("gizmosql_duckdb_service") is mock_svc
            assert request.getfixturevalue("gizmosql_sqlite_service") is mock_svc
            assert request.getfixturevalue("gizmosql_service") is mock_svc
            assert request.getfixturevalue("gizmosql_connection") == "conn"
        assert len(captured_calls) == 2
        assert all(call_kwargs["host_port"] is None for call_kwargs in captured_calls)
        assert all(call_kwargs["timeout"] == 90 for call_kwargs in captured_calls)
        assert all(call_kwargs["tmpfs"] is None for call_kwargs in captured_calls)
        assert all(call_kwargs["mem_limit"] is None for call_kwargs in captured_calls)
        assert all(call_kwargs["env"] is None for call_kwargs in captured_calls)
        assert all(call_kwargs["platform"] is None for call_kwargs in captured_calls)
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_fn", "expected"),
    [
        pytest.param("GIZMOSQL_PORT", None, gizmosql_port, None, id="port-unset"),
        pytest.param("GIZMOSQL_PORT", "   ", gizmosql_port, None, id="port-blank"),
        pytest.param("GIZMOSQL_PORT", " 31338 ", gizmosql_port, 31338, id="port-set"),
        pytest.param("GIZMOSQL_PORT", "0", gizmosql_port, ValueError, id="port-zero"),
        pytest.param("GIZMOSQL_PORT", "abc", gizmosql_port, ValueError, id="port-nonint"),
        pytest.param("GIZMOSQL_SQLITE_PORT", None, gizmosql_sqlite_port, None, id="sqlite-port-unset"),
        pytest.param("GIZMOSQL_SQLITE_PORT", "   ", gizmosql_sqlite_port, None, id="sqlite-port-blank"),
        pytest.param("GIZMOSQL_SQLITE_PORT", " 31340 ", gizmosql_sqlite_port, 31340, id="sqlite-port-set"),
        pytest.param("GIZMOSQL_SQLITE_PORT", "0", gizmosql_sqlite_port, ValueError, id="sqlite-port-zero"),
        pytest.param("GIZMOSQL_SQLITE_PORT", "70000", gizmosql_sqlite_port, ValueError, id="sqlite-port-high"),
        pytest.param("GIZMOSQL_SQLITE_PORT", "abc", gizmosql_sqlite_port, ValueError, id="sqlite-port-nonint"),
        pytest.param(
            "GIZMOSQL_STARTUP_TIMEOUT",
            None,
            gizmosql_startup_timeout,
            DEFAULT_GIZMOSQL_STARTUP_TIMEOUT,
            id="timeout-unset",
        ),
        pytest.param(
            "GIZMOSQL_STARTUP_TIMEOUT",
            "   ",
            gizmosql_startup_timeout,
            DEFAULT_GIZMOSQL_STARTUP_TIMEOUT,
            id="timeout-blank",
        ),
        pytest.param("GIZMOSQL_STARTUP_TIMEOUT", "150", gizmosql_startup_timeout, 150, id="timeout-set"),
        pytest.param("GIZMOSQL_STARTUP_TIMEOUT", "0", gizmosql_startup_timeout, ValueError, id="timeout-zero"),
        pytest.param("GIZMOSQL_STARTUP_TIMEOUT", "-2", gizmosql_startup_timeout, ValueError, id="timeout-negative"),
        pytest.param("GIZMOSQL_STARTUP_TIMEOUT", "bad", gizmosql_startup_timeout, ValueError, id="timeout-nonint"),
        pytest.param("GIZMOSQL_MEM_LIMIT", None, gizmosql_mem_limit, None, id="mem-unset"),
        pytest.param("GIZMOSQL_MEM_LIMIT", "   ", gizmosql_mem_limit, None, id="mem-blank"),
        pytest.param("GIZMOSQL_MEM_LIMIT", " 1g ", gizmosql_mem_limit, "1g", id="mem-set"),
        pytest.param("GIZMOSQL_PLATFORM", None, gizmosql_platform, None, id="platform-unset"),
        pytest.param("GIZMOSQL_PLATFORM", "   ", gizmosql_platform, None, id="platform-blank"),
        pytest.param("GIZMOSQL_PLATFORM", " linux/arm64 ", gizmosql_platform, "linux/arm64", id="platform-set"),
    ],
)
def test_gizmosql_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_fn: Any,
    expected: object,
) -> None:
    """Verify GizmoSQL tuning fixtures parse env overrides and check defaults."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    unwrapped = unwrap_fixture(fixture_fn)
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            unwrapped()
        return
    assert unwrapped() == expected
    assert unwrap_fixture(gizmosql_tmpfs)() is None
    assert unwrap_fixture(gizmosql_env)() is None


@pytest.mark.parametrize(
    ("service_fixture", "expected_backend"),
    [
        pytest.param(gizmosql_duckdb_service, "duckdb", id="duckdb"),
        pytest.param(gizmosql_sqlite_service, "sqlite", id="sqlite"),
    ],
)
def test_gizmosql_service_fixtures_forward_tuning_options(
    monkeypatch: pytest.MonkeyPatch,
    service_fixture: Any,
    expected_backend: str,
) -> None:
    """Verify DuckDB and SQLite GizmoSQL service fixtures forward normalized tuning options to DockerService.run."""
    monkeypatch.setattr(gizmosql_mod, "get_xdist_worker_num", lambda: None)
    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=31338,
        container=MagicMock(),
    )

    service_gen: Any = unwrap_fixture(service_fixture)(
        mock_docker,
        "database",
        "gizmodata/gizmosql:latest",
        "u",
        "p",
        31338,
        150,
        {"/var/lib/gizmosql": "size=64m"},
        "1g",
        MappingProxyType({"GIZMO_EXTRA": "yes", "GIZMOSQL_USERNAME": "override"}),
        "linux/arm64",
    )
    svc = next(service_gen)
    assert svc.port == 31338
    assert svc.backend == expected_backend
    with pytest.raises(StopIteration):
        next(service_gen)

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["host_port"] == 31338
    assert run_kwargs["timeout"] == 150
    assert run_kwargs["tmpfs"] == {"/var/lib/gizmosql": "size=64m"}
    assert run_kwargs["mem_limit"] == "1g"
    assert run_kwargs["platform"] == "linux/arm64"
    assert isinstance(run_kwargs["env"], dict)
    assert run_kwargs["env"]["DATABASE_BACKEND"] == expected_backend
    assert run_kwargs["env"]["GIZMO_EXTRA"] == "yes"
    assert run_kwargs["env"]["GIZMOSQL_USERNAME"] == "override"


@pytest.mark.parametrize("bad_timeout", [0, -10, True])
def test_provide_gizmosql_service_rejects_invalid_timeout(bad_timeout: Any) -> None:
    """Verify provide_gizmosql_service rejects non-positive or boolean startup timeouts."""
    mock_docker = MagicMock()
    with (
        pytest.raises(ValueError, match="timeout must be a positive integer"),
        provide_gizmosql_service(
            mock_docker,
            "database",
            "gizmodata/gizmosql:latest",
            "u",
            "p",
            "duckdb",
            timeout=bad_timeout,
        ),
    ):
        pass
    mock_docker.run.assert_not_called()


@pytest.mark.parametrize(
    ("raw_duckdb_port", "base_port", "expected"),
    [
        pytest.param(None, None, None, id="both-unset"),
        pytest.param("   ", None, None, id="duckdb-blank-base-unset"),
        pytest.param(None, 31338, 31338, id="fallback-to-gizmosql-port"),
        pytest.param("   ", 31338, 31338, id="blank-fallback-to-gizmosql-port"),
        pytest.param(" 31339 ", None, 31339, id="duckdb-port-set"),
        pytest.param("31339", 31338, 31339, id="duckdb-port-overrides-gizmosql-port"),
        pytest.param("0", 31338, ValueError, id="duckdb-port-zero"),
        pytest.param("70000", None, ValueError, id="duckdb-port-high"),
        pytest.param("bad", None, ValueError, id="duckdb-port-nonint"),
    ],
)
def test_gizmosql_duckdb_port_precedence_and_validation(
    monkeypatch: pytest.MonkeyPatch,
    raw_duckdb_port: str | None,
    base_port: int | None,
    expected: object,
) -> None:
    """Verify ``gizmosql_duckdb_port`` resolves ``GIZMOSQL_DUCKDB_PORT`` with fallback to ``gizmosql_port``."""
    if raw_duckdb_port is None:
        monkeypatch.delenv("GIZMOSQL_DUCKDB_PORT", raising=False)
    else:
        monkeypatch.setenv("GIZMOSQL_DUCKDB_PORT", raw_duckdb_port)
    unwrapped = unwrap_fixture(gizmosql_duckdb_port)
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            unwrapped(base_port)
        return
    assert unwrapped(base_port) == expected


@pytest.mark.parametrize(
    ("env_overrides", "expected_duckdb_port", "expected_sqlite_port"),
    [
        pytest.param({"GIZMOSQL_PORT": "31338"}, 31338, None, id="shared-port-only-pins-duckdb"),
        pytest.param(
            {"GIZMOSQL_PORT": "31338", "GIZMOSQL_DUCKDB_PORT": "31339", "GIZMOSQL_SQLITE_PORT": "31340"},
            31339,
            31340,
            id="backend-specific-ports",
        ),
    ],
)
def test_gizmosql_backend_port_isolation_inprocess(
    pytester: Pytester,
    monkeypatch: pytest.MonkeyPatch,
    env_overrides: dict[str, str],
    expected_duckdb_port: int | None,
    expected_sqlite_port: int | None,
) -> None:
    """Verify pinning ``GIZMOSQL_PORT`` does not collide when both backend services run in one session."""
    for env_var in ("GIZMOSQL_PORT", "GIZMOSQL_DUCKDB_PORT", "GIZMOSQL_SQLITE_PORT"):
        monkeypatch.delenv(env_var, raising=False)
    for env_var, value in env_overrides.items():
        monkeypatch.setenv(env_var, value)
    pytester.makepyfile(f"""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest

    pytest_plugins = ["pytest_databases.docker.gizmosql"]

    @pytest.fixture(scope="session")
    def docker_service() -> MagicMock:
        return MagicMock()

    def test_ports(request: pytest.FixtureRequest) -> None:
        captured = []

        @contextmanager
        def fake_svc(*args, **kwargs):
            captured.append((kwargs["backend"], kwargs["host_port"]))
            yield MagicMock()

        with patch("pytest_databases.docker.gizmosql.provide_gizmosql_service", side_effect=fake_svc):
            request.getfixturevalue("gizmosql_duckdb_service")
            request.getfixturevalue("gizmosql_sqlite_service")

        assert captured == [
            ("duckdb", {expected_duckdb_port!r}),
            ("sqlite", {expected_sqlite_port!r}),
        ]
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)
