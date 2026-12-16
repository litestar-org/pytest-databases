"""Tests for PostgreSQL, pgvector, ParadeDB, and AlloyDB Omni container services."""

from __future__ import annotations

import inspect
import socket
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import APIError, NotFound

from pytest_databases import helpers as helpers_mod
from pytest_databases.docker import postgres as postgres_mod
from pytest_databases.docker.postgres import (
    ALLOYDB_OMNI_INIT_SQL,
    ALLOYDB_OMNI_LEGACY_PRELOAD_LIBRARIES,
    ALLOYDB_OMNI_PRELOAD_LIBRARIES,
    PGVECTOR_INIT_SQL,
    PostgresReplicationService,
    PostgresService,
    PostgresTemplateOptions,
    build_alloydb_omni_command,
    build_postgres_command,
    clone_template_database,
    drop_database_force,
    make_connection_string,
    provide_default_postgres_session,
    provide_external_postgres_service,
    provide_postgres_connection,
    provide_postgres_logical_service,
    provide_postgres_replication_service,
    provide_postgres_service,
)
from pytest_databases.helpers import ensure_template, resolve_template_name, tcp_port_open
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_plugin_imports_without, unwrap_fixture

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_databases.types import PostgresXdistIsolationLevel


def test_plugin_imports_without_psycopg(pytester: pytest.Pytester) -> None:
    """Verify ``pytest_databases.docker.postgres`` imports cleanly when ``psycopg`` is absent."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.postgres",
        ("psycopg", "psycopg_pool"),
        expected_attrs=(
            "PostgresService",
            "PostgresReplicationService",
            "provide_postgres_service",
            "provide_postgres_replication_service",
            "postgres_service",
            "postgres_replication_service",
        ),
    )


@pytest.mark.parametrize(
    ("password", "expected"),
    [
        pytest.param(
            "secret",
            "dbname=pytest_databases user=postgres host=127.0.0.1 port=5432 password=secret",
            id="plain",
        ),
        pytest.param("", "dbname=pytest_databases user=postgres host=127.0.0.1 port=5432", id="empty-omitted"),
        pytest.param(
            "it's a \\secret",
            "dbname=pytest_databases user=postgres host=127.0.0.1 port=5432 password='it\\'s a \\\\secret'",
            id="quoted",
        ),
    ],
)
def test_make_connection_string(password: str, expected: str) -> None:
    """Verify ``make_connection_string`` quotes libpq values that need it and omits empty ones."""
    dsn = make_connection_string(
        host="127.0.0.1",
        port=5432,
        user="postgres",
        password=password,
        database="pytest_databases",
    )
    assert dsn == expected


def test_alloydb_omni_gcr_images(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify AlloyDB Omni fixtures use Google Container Registry and default to version 18."""
    monkeypatch.delenv("ALLOYDB_OMNI_IMAGE", raising=False)
    assert unwrap_fixture(postgres_mod.alloydb_omni_image)() == "gcr.io/alloydb-omni/alloydbomni:18"


def test_template_database_helpers_unit() -> None:
    """Verify ``clone_template_database`` and ``drop_database_force`` issue expected ``psql`` commands."""
    calls: list[tuple[list[str], dict[str, str]]] = []

    def fake_exec_run(cmd: list[str], environment: dict[str, str], *, demux: bool = False) -> Any:
        del demux
        calls.append((cmd, environment))
        return SimpleNamespace(exit_code=0, output=b"")

    container = MagicMock()
    container.exec_run.side_effect = fake_exec_run
    service = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=container,
        database="pytest_databases",
        user="postgres",
        password="super-secret",
    )

    cloned = service.clone_template_database("worker_clone_1")
    assert cloned == "worker_clone_1"
    assert len(calls) == 3
    assert "SELECT count(*) FROM pg_stat_activity" in calls[1][0][-1]
    assert 'CREATE DATABASE "worker_clone_1" TEMPLATE "pytest_databases";' in calls[2][0]

    service.drop_database_force("worker_clone_1")
    assert len(calls) == 6
    assert "SELECT count(*) FROM pg_stat_activity" in calls[4][0][-1]
    assert 'DROP DATABASE IF EXISTS "worker_clone_1";' in calls[5][0]


def test_template_database_invalid_identifier_raises() -> None:
    """Verify unsafe identifiers are rejected before executing ``psql``."""
    service = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=MagicMock(),
        database="pytest_databases",
        user="postgres",
        password="super-secret",
    )
    with pytest.raises(ValueError, match="Invalid PostgreSQL database identifier"):
        clone_template_database(service, target_db="bad; DROP DATABASE postgres;--")
    with pytest.raises(ValueError, match="Invalid PostgreSQL database identifier"):
        drop_database_force(service, db_name="bad-name")
    with pytest.raises(ValueError, match="Invalid PostgreSQL database identifier"):
        drop_database_force(service, db_name="trailing_newline\n")
    with pytest.raises(ValueError, match="Invalid PostgreSQL database identifier"):
        drop_database_force(service, db_name="x" * 64)


def test_deprecated_postgres_connection_warns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_postgres_connection`` emits ``DeprecationWarning`` and lazily connects."""
    fake_conn = MagicMock()
    fake_ctx = MagicMock()
    fake_ctx.__enter__.return_value = fake_conn
    fake_ctx.__exit__.return_value = False
    fake_psycopg = SimpleNamespace(connect=MagicMock(return_value=fake_ctx))

    monkeypatch.setattr(postgres_mod.importlib, "import_module", lambda _name: fake_psycopg)

    service = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=MagicMock(),
        database="pytest_databases",
        user="postgres",
        password="super-secret",
    )

    with (
        pytest.warns(DeprecationWarning, match=r"postgres_connection.*v1\.0\.0") as record,
        provide_postgres_connection(service, fixture_name="postgres_connection") as conn,
    ):
        assert conn is fake_conn

    assert len(record) == 1
    assert record[0].filename == __file__

    fake_psycopg.connect.assert_called_once_with(
        "dbname=pytest_databases user=postgres host=127.0.0.1 port=5432 password=super-secret"
    )


def test_provide_postgres_service_readiness_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_postgres_service`` configures a 60s readiness timeout for container startup."""
    fake_container = MagicMock()
    fake_service = SimpleNamespace(host="127.0.0.1", port=5432, container=fake_container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx

    monkeypatch.setattr(postgres_mod, "create_worker_database", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: None)

    with provide_postgres_service(
        docker_service,
        image="gcr.io/alloydb-omni/alloydbomni:18",
        name="alloydb-omni-18",
        host="127.0.0.1",
        user="postgres",
        password="super-secret",
        xdist_postgres_isolate="database",
    ) as service:
        assert service.host == "127.0.0.1"
        assert service.port == 5432

    call_kwargs = docker_service.run.call_args.kwargs
    assert call_kwargs["timeout"] == 60
    assert call_kwargs["pause"] == pytest.approx(0.5)


@pytest.mark.parametrize(
    ("exit_code", "output", "host_port_open", "expected"),
    [
        pytest.param(0, b"1\n", True, True, id="ready"),
        pytest.param(0, b"1\n", False, False, id="host-port-not-forwarded"),
        pytest.param(2, b"", True, False, id="psql-failed"),
        pytest.param(0, b"11\n", True, False, id="unexpected-value"),
    ],
)
def test_provide_postgres_service_readiness_probes_host_port(
    monkeypatch: pytest.MonkeyPatch,
    exit_code: int,
    output: bytes,
    host_port_open: bool,
    expected: bool,
) -> None:
    """Verify readiness prechecks TCP reachability before ``psql`` and passes bounded timeout env vars."""
    fake_container = MagicMock()
    fake_container.exec_run.return_value = SimpleNamespace(exit_code=exit_code, output=output)
    fake_service = SimpleNamespace(host="127.0.0.1", port=55432, container=fake_container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx
    probed: list[tuple[str, int, float]] = []

    def fake_tcp_port_open(host: str, port: int, timeout: float = 2.0) -> bool:
        probed.append((host, port, timeout))
        return host_port_open

    monkeypatch.setattr(postgres_mod, "create_worker_database", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(postgres_mod, "tcp_port_open", fake_tcp_port_open)

    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres-18",
        host="127.0.0.1",
        user="postgres",
        password="super-secret",
        xdist_postgres_isolate="database",
    ):
        check = docker_service.run.call_args.kwargs["check"]
        assert check(fake_service) is expected

    assert probed == [("127.0.0.1", 55432, 2.0)]
    if host_port_open:
        fake_container.exec_run.assert_called_once()
        assert fake_container.exec_run.call_args.kwargs["environment"] == {
            "PGPASSWORD": "super-secret",
            "PGCONNECT_TIMEOUT": "5",
            "PGOPTIONS": "-c statement_timeout=5000",
        }
    else:
        fake_container.exec_run.assert_not_called()


def test_tcp_port_open() -> None:
    """Verify ``tcp_port_open`` reports a listening port as open and a closed port as closed."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        open_port = listener.getsockname()[1]
        assert tcp_port_open("127.0.0.1", open_port, timeout=1.0) is True
    closed_port = _pick_free_port()
    assert tcp_port_open("127.0.0.1", closed_port, timeout=1.0) is False


POSTGRES_TEST_HELPERS = """
def run_psql(service, sql, *, database=None, tuples_only=False):
    cmd = ["psql", "-v", "ON_ERROR_STOP=1", "-h", "localhost", "-p", "5432", "-U", service.user, "-d", database or service.database]
    cmd.extend(["-tAc", sql] if tuples_only else ["-c", sql])
    result = service.container.exec_run(cmd, environment={"PGPASSWORD": service.password}, demux=True)
    output = result.output
    if isinstance(output, tuple):
        stdout, stderr = output
    else:
        stdout, stderr = output, b""
    stdout_text = stdout.decode(errors="replace") if isinstance(stdout, bytes) else (stdout or "")
    stderr_text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else (stderr or "")
    assert result.exit_code == 0, stderr_text or stdout_text
    return stdout_text.strip()
"""


@pytest.mark.parametrize(
    ("service_fixture", "check_table_roundtrip", "port_env_var"),
    [
        ("postgres_service", True, None),
        ("postgres_12_service", False, None),
        ("postgres_13_service", False, None),
        ("postgres_14_service", False, None),
        ("postgres_15_service", False, "POSTGRES_15_PORT"),
        ("postgres_16_service", False, None),
        ("postgres_17_service", False, None),
        ("postgres_18_service", True, None),
        ("postgres_19_service", True, None),
        ("alloydb_omni_service", True, None),
        ("alloydb_omni_15_service", False, None),
        ("alloydb_omni_16_service", False, None),
        ("alloydb_omni_17_service", False, "ALLOYDB_OMNI_17_PORT"),
        ("alloydb_omni_18_service", False, "ALLOYDB_OMNI_18_PORT"),
        ("pgvector_service", True, None),
        ("pgvector_13_service", False, None),
        ("pgvector_14_service", False, None),
        ("pgvector_15_service", False, None),
        ("pgvector_16_service", False, None),
        ("pgvector_17_service", False, None),
        ("pgvector_18_service", False, "PGVECTOR_18_PORT"),
        ("pgvector_19_service", False, "PGVECTOR_19_PORT"),
        ("paradedb_service", True, None),
        ("paradedb_15_service", False, None),
        ("paradedb_16_service", False, None),
        ("paradedb_17_service", False, None),
        ("paradedb_18_service", False, "PARADEDB_18_PORT"),
        ("paradedb_19_service", False, "PARADEDB_19_PORT"),
    ],
)
def test_service_fixture(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    service_fixture: str,
    check_table_roundtrip: bool,
    port_env_var: str | None,
) -> None:
    """Verify each PostgreSQL family service fixture starts, pins optional ports, and executes ``psql``."""
    extra_assertions = ""
    if port_env_var is not None:
        free_port = _pick_free_port()
        monkeypatch.setenv(port_env_var, str(free_port))
        extra_assertions += f"\n    assert {service_fixture}.port == {free_port}"
    if check_table_roundtrip:
        extra_assertions += (
            f'\n    run_psql({service_fixture}, "CREATE TABLE IF NOT EXISTS simple_table AS SELECT 1 AS x")'
            f'\n    assert run_psql({service_fixture}, "SELECT x FROM simple_table", tuples_only=True) == "1"'
        )
    pytester.makepyfile(f"""
from pytest_databases.docker.postgres import PostgresService

pytest_plugins = ["pytest_databases.docker.postgres"]

{POSTGRES_TEST_HELPERS}

def test({service_fixture}: PostgresService) -> None:
    assert run_psql({service_fixture}, "SELECT 1", tuples_only=True) == "1"{extra_assertions}
""")

    result = pytester.runpytest_subprocess("-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_xdist_isolate_db(pytester: pytest.Pytester) -> None:
    """Verify ``database`` isolation creates distinct databases per worker on a shared container."""
    pytester.makepyfile(f"""
from pytest_databases.docker.postgres import PostgresService

pytest_plugins = ["pytest_databases.docker.postgres"]

{POSTGRES_TEST_HELPERS}

def test_one(postgres_service: PostgresService) -> None:
    run_psql(postgres_service, "CREATE TABLE foo AS SELECT 1")

def test_two(postgres_service: PostgresService) -> None:
    run_psql(postgres_service, "CREATE TABLE foo AS SELECT 1")
""")

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)


def test_xdist_isolate_server(pytester: pytest.Pytester) -> None:
    """Verify ``server`` isolation starts separate PostgreSQL containers per worker."""
    pytester.makepyfile(f"""
import pytest
from pytest_databases.docker.postgres import PostgresService

pytest_plugins = ["pytest_databases.docker.postgres"]

@pytest.fixture(scope="session")
def xdist_postgres_isolation_level():
    return "server"

{POSTGRES_TEST_HELPERS}

def test_one(postgres_service: PostgresService) -> None:
    run_psql(postgres_service, "CREATE DATABASE foo", database="postgres")

def test_two(postgres_service: PostgresService) -> None:
    run_psql(postgres_service, "CREATE DATABASE foo", database="postgres")
""")

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)


def _pick_free_port() -> int:
    """Bind an ephemeral loopback socket and return its port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class RecordingContainer:
    """Fake container that records every ``psql`` statement and answers from a callback."""

    def __init__(self, respond: Any = None) -> None:
        self.statements: list[tuple[str, str]] = []
        self._respond = respond

    def exec_run(self, cmd: list[str], environment: dict[str, str], *, demux: bool = False) -> Any:
        del demux
        database = cmd[cmd.index("-d") + 1]
        sql = cmd[-1]
        self.statements.append((database, sql))
        if self._respond is not None:
            return self._respond(database, sql)
        return SimpleNamespace(exit_code=0, output=b"1\n" if sql == "SELECT 1" else b"")


def _template_service(container: RecordingContainer) -> PostgresService:
    return PostgresService(
        host="127.0.0.1",
        port=5432,
        container=container,  # type: ignore[arg-type]
        database="postgres",
        user="postgres",
        password="super-secret",
    )


def _no_template_yet(database: str, sql: str) -> Any:
    if "datistemplate = true" in sql:
        return SimpleNamespace(exit_code=0, output=b"")
    return SimpleNamespace(exit_code=0, output=b"1\n" if sql == "SELECT 1" else b"")


def test_compute_fingerprint(tmp_path: Path) -> None:
    """Verify ``compute_fingerprint`` is deterministic for text and tracks directory contents."""
    fp1 = PostgresService.compute_fingerprint("CREATE TABLE t1 (id int);")
    assert fp1 == PostgresService.compute_fingerprint("CREATE TABLE t1 (id int);")
    assert fp1 != PostgresService.compute_fingerprint("CREATE TABLE t2 (id int);")
    assert len(fp1) == 12

    (tmp_path / "01_init.sql").write_text("CREATE TABLE users (id int);")
    (tmp_path / "02_seed.sql").write_text("INSERT INTO users VALUES (1);")
    dir_fp1 = PostgresService.compute_fingerprint(tmp_path)
    assert dir_fp1 == PostgresService.compute_fingerprint(tmp_path)
    (tmp_path / "03_more.sql").write_text("INSERT INTO users VALUES (2);")
    assert PostgresService.compute_fingerprint(tmp_path) != dir_fp1


def test_ensure_template_fast_path(tmp_path: Path) -> None:
    """Verify ``ensure_template`` reuses an existing template without staging anything."""
    container = RecordingContainer(lambda _database, _sql: SimpleNamespace(exit_code=0, output=b"1\n"))

    assert _template_service(container).ensure_template("my_template", lock_dir=tmp_path) == "my_template"
    assert container.statements == [
        ("postgres", "SELECT 1 FROM pg_database WHERE datname = 'my_template' AND datistemplate = true;")
    ]


def test_ensure_template_lifecycle(tmp_path: Path) -> None:
    """Verify ``ensure_template`` builds in staging, runs SQL then the callable, marks, and renames."""
    container = RecordingContainer(_no_template_yet)
    service = _template_service(container)
    staged: list[str] = []
    setup_sql = "CREATE TABLE test_table (id serial);"

    template = service.ensure_template(
        "my_template",
        setup_fn=lambda staging_svc: staged.append(staging_svc.database),
        setup_sql=setup_sql,
        lock_dir=tmp_path,
    )

    digest = PostgresService.compute_fingerprint(setup_sql.encode())
    assert template == f"my_template_{digest}"
    staging = f"{template}_staging"
    assert staged == [staging]
    executed = [sql for _, sql in container.statements]
    ordered = [
        f'CREATE DATABASE "{staging}";',
        setup_sql,
        f'ALTER DATABASE "{staging}" WITH is_template = true allow_connections = false;',
        f'ALTER DATABASE "{staging}" RENAME TO "{template}";',
    ]
    positions = [executed.index(sql) for sql in ordered]
    assert positions == sorted(positions)
    assert (staging, setup_sql) in container.statements
    assert list(tmp_path.glob("pytest_databases_tpl_127_0_0_1_5432_*.lock"))


@pytest.mark.parametrize(
    ("first", "second", "same"),
    [
        pytest.param("CREATE TABLE a (id int);", "CREATE TABLE a (id int);", True, id="unchanged-sql"),
        pytest.param("CREATE TABLE a (id int);", "CREATE TABLE b (id int);", False, id="changed-sql"),
    ],
)
def test_ensure_template_name_tracks_setup_sql(tmp_path: Path, first: str, second: str, same: bool) -> None:
    """Verify a changed ``setup_sql`` produces a new template name instead of reusing a stale template."""
    service = _template_service(RecordingContainer(_no_template_yet))

    first_name = service.ensure_template(setup_sql=first, lock_dir=tmp_path)
    second_name = service.ensure_template(setup_sql=second, lock_dir=tmp_path)

    assert first_name.startswith("pytest_databases_template_")
    assert (first_name == second_name) is same


def test_ensure_template_hashes_setup_file_contents(tmp_path: Path) -> None:
    """Verify ``.sql`` paths are executed by content and their content is part of the template name."""
    container = RecordingContainer(_no_template_yet)
    service = _template_service(container)
    script = tmp_path / "schema.sql"
    script.write_text("CREATE TABLE from_file (id int);")

    first = service.ensure_template(setup_sql=[script], lock_dir=tmp_path)
    script.write_text("CREATE TABLE from_file (id bigint);")
    second = service.ensure_template(setup_sql=[script], lock_dir=tmp_path)

    assert first != second
    assert (f"{first}_staging", "CREATE TABLE from_file (id int);") in container.statements
    assert (f"{second}_staging", "CREATE TABLE from_file (id bigint);") in container.statements


def test_ensure_template_drops_staging_when_setup_fails(tmp_path: Path) -> None:
    """Verify a failing setup statement raises and drops the half-built staging database."""

    def respond(database: str, sql: str) -> Any:
        if sql.startswith("CREATE TABLE"):
            return SimpleNamespace(exit_code=1, output=b"ERROR: syntax error")
        return _no_template_yet(database, sql)

    container = RecordingContainer(respond)

    with pytest.raises(RuntimeError, match="syntax error"):
        _template_service(container).ensure_template("tpl", setup_sql="CREATE TABLE broken (", lock_dir=tmp_path)

    drops = [sql for _, sql in container.statements if sql.startswith("DROP DATABASE")]
    assert drops[-1].startswith('DROP DATABASE IF EXISTS "tpl_') and drops[-1].endswith('_staging";')


def test_create_worker_database_from_template_sends_single_create() -> None:
    """Verify the clone is one ``CREATE DATABASE ... TEMPLATE`` statement with no follow-up ``ALTER``."""
    container = RecordingContainer()

    worker_db = _template_service(container).create_worker_database_from_template("app_template", "worker_0")

    assert worker_db == "worker_0"
    executed = [sql for _, sql in container.statements]
    assert 'CREATE DATABASE "worker_0" TEMPLATE "app_template";' in executed
    assert not any(sql.startswith("ALTER DATABASE") for sql in executed)
    assert container.statements[-1] == ("worker_0", "SELECT 1")


def test_sweep_worker_databases_escapes_prefix_and_skips_staging() -> None:
    """Verify the sweep treats ``_`` literally, skips staging and own databases, and drops the rest."""

    def respond(database: str, sql: str) -> Any:
        if sql.startswith("SELECT datname FROM pg_database"):
            return SimpleNamespace(exit_code=0, output=b"worker_1\nworker_2\npostgres\n")
        return SimpleNamespace(exit_code=0, output=b"")

    container = RecordingContainer(respond)

    assert _template_service(container).sweep_worker_databases(prefix="worker_") == ["worker_1", "worker_2"]

    query = container.statements[0][1]
    assert "LIKE 'worker\\_%' ESCAPE '\\'" in query
    assert "NOT LIKE '%\\_staging' ESCAPE '\\'" in query
    assert "datistemplate = false" in query
    executed = [sql for _, sql in container.statements]
    assert 'DROP DATABASE IF EXISTS "worker_1";' in executed
    assert 'DROP DATABASE IF EXISTS "worker_2";' in executed
    assert 'DROP DATABASE IF EXISTS "postgres";' not in executed


@pytest.mark.parametrize(
    ("worker_num", "expected_db"),
    [pytest.param(None, "pytest_databases", id="no-xdist"), pytest.param(1, "pytest_databases_1", id="xdist")],
)
def test_provide_postgres_service_template_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, worker_num: int | None, expected_db: str
) -> None:
    """Verify ``"template"`` isolation builds the configured template and clones the service database from it."""
    container = RecordingContainer(_no_template_yet)
    fake_service = SimpleNamespace(host="127.0.0.1", port=5432, container=container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    docker_service.run.return_value = run_ctx
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: worker_num)
    setup_sql = "CREATE TABLE users (id int);"

    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres",
        host="127.0.0.1",
        user="postgres",
        password="super-secret",
        xdist_postgres_isolate="template",
        template=PostgresTemplateOptions(name="my_custom_tpl", setup=setup_sql, lock_dir=tmp_path),
    ) as service:
        assert service.database == expected_db

    template = f"my_custom_tpl_{PostgresService.compute_fingerprint(setup_sql.encode())}"
    executed = [sql for _, sql in container.statements]
    assert f'CREATE DATABASE "{expected_db}" TEMPLATE "{template}";' in executed
    assert (f"{template}_staging", setup_sql) in container.statements
    assert docker_service.run.call_args.kwargs["transient"] is False


@pytest.mark.parametrize(
    "fixture_name",
    [
        name
        for name in postgres_mod.__all__
        if name.endswith("_service")
        and name
        not in {
            "provide_postgres_service",
            "provide_postgres_logical_service",
            "provide_postgres_replication_service",
            "provide_external_postgres_service",
            "postgres_any_service",
        }
    ],
)
def test_family_services_forward_template_options(fixture_name: str) -> None:
    """Verify every PostgreSQL family service fixture requests its flavor template and isolation fixtures."""
    parameters = inspect.signature(unwrap_fixture(getattr(postgres_mod, fixture_name))).parameters
    if fixture_name.startswith("pgvector"):
        expected_template = "pgvector_template_options"
        expected_isolation = "xdist_pgvector_isolation_level"
    elif fixture_name.startswith("paradedb"):
        expected_template = "paradedb_template_options"
        expected_isolation = "xdist_paradedb_isolation_level"
    elif fixture_name.startswith("alloydb_omni"):
        expected_template = "alloydb_omni_template_options"
        expected_isolation = "xdist_alloydb_omni_isolation_level"
    elif fixture_name == "postgres_logical_service":
        expected_template = "postgres_logical_template_options"
        expected_isolation = "xdist_postgres_logical_isolation_level"
    else:
        expected_template = "postgres_template_options"
        expected_isolation = "xdist_postgres_isolation_level"
    assert expected_template in parameters, fixture_name
    assert expected_isolation in parameters, fixture_name


def test_family_services_template_count() -> None:
    """Verify all PostgreSQL family service fixtures remain covered."""
    service_fixtures = [
        name
        for name in postgres_mod.__all__
        if name.endswith("_service")
        and name
        not in {
            "provide_postgres_service",
            "provide_postgres_logical_service",
            "provide_postgres_replication_service",
            "provide_external_postgres_service",
            "postgres_any_service",
        }
    ]
    assert len(service_fixtures) == 32


def test_xdist_isolate_template(pytester: pytest.Pytester) -> None:
    """Verify ``"template"`` isolation clones a seeded template into a separate database for each worker."""
    pytester.makepyfile(f"""
import pytest
from pytest_databases.docker.postgres import PostgresService

pytest_plugins = ["pytest_databases.docker.postgres"]

@pytest.fixture(scope="session")
def xdist_postgres_isolation_level():
    return "template"

@pytest.fixture(scope="session")
def postgres_template_setup():
    return [
        "CREATE TABLE users (id serial PRIMARY KEY, name text NOT NULL)",
        "INSERT INTO users (name) VALUES ('alice'), ('bob')",
    ]

{POSTGRES_TEST_HELPERS}

def _check(service: PostgresService) -> None:
    assert run_psql(service, "SELECT current_database()", tuples_only=True) == service.database
    assert run_psql(service, "SELECT count(*) FROM users", tuples_only=True) == "2"
    run_psql(service, "INSERT INTO users (name) VALUES ('carol')")
    assert run_psql(service, "SELECT count(*) FROM users", tuples_only=True) == "3"
    templates = run_psql(
        service,
        "SELECT datname FROM pg_database WHERE datistemplate AND starts_with(datname, 'pytest_databases_template_')",
        database="postgres",
        tuples_only=True,
    )
    assert len(templates.splitlines()) == 1, templates

def test_one(postgres_service: PostgresService) -> None:
    _check(postgres_service)

def test_two(postgres_service: PostgresService) -> None:
    _check(postgres_service)
""")

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2")
    result.assert_outcomes(passed=2)


def test_create_worker_database_and_provide_postgres_xdist_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify create_worker_database retry/verification failure and provide_postgres_service xdist modes."""
    monkeypatch.setattr(postgres_mod.time, "sleep", lambda _s: None)
    container = MagicMock()

    container.exec_run.return_value = SimpleNamespace(exit_code=1, output=b"booting")
    with pytest.raises(RuntimeError, match="failed after 10 attempts"):
        postgres_mod.create_worker_database(container, user="postgres", password="p", db_name="w1")

    container.exec_run.side_effect = [
        SimpleNamespace(exit_code=0, output=b""),
        SimpleNamespace(exit_code=1, output=b"verify failed"),
    ]
    with pytest.raises(RuntimeError, match="Verification SELECT against 'w1' failed"):
        postgres_mod.create_worker_database(container, user="postgres", password="p", db_name="w1")

    container.exec_run.side_effect = [
        SimpleNamespace(exit_code=1, output=b"already exists"),
        SimpleNamespace(exit_code=0, output=b"1\n"),
    ]
    postgres_mod.create_worker_database(container, user="postgres", password="p", db_name="w1")

    container.exec_run.side_effect = [
        SimpleNamespace(exit_code=0, output=b""),
        SimpleNamespace(
            exit_code=0,
            output=b"NOTICE:  ParadeDB is enabled in this database\n"
            b"For ParadeDB documentation, guides, and SQL examples, visit https://www.paradedb.com/docs\n"
            b"1\n",
        ),
    ]
    postgres_mod.create_worker_database(container, user="postgres", password="p", db_name="w1")

    container.exec_run.side_effect = None
    container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"1\n")
    fake_service = SimpleNamespace(host="127.0.0.1", port=5432, container=container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: 2)

    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres",
        host="127.0.0.1",
        user="postgres",
        password="p",
        xdist_postgres_isolate="database",
    ) as svc_db:
        assert svc_db.database == "pytest_databases_2"

    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres",
        host="127.0.0.1",
        user="postgres",
        password="p",
        xdist_postgres_isolate="server",
    ) as svc_srv:
        assert svc_srv.database == "pytest_databases"
    assert docker_service.run.call_args.kwargs["transient"] is True


def test_postgres_all_fixtures_inprocess(pytester: pytest.Pytester) -> None:
    """Exercise all PostgreSQL, AlloyDB Omni, TimescaleDB, pgvector, ParadeDB, and SpiceDB fixtures in-process."""
    pytester.makepyfile("""
    from contextlib import contextmanager
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    import pytest
    from pytest_databases.docker import postgres as postgres_mod
    from pytest_databases.docker.postgres import (
        ExternalPostgresService,
        PostgresReplicationService,
        PostgresService,
    )

    pytest_plugins = ["pytest_databases.docker.postgres"]

    @pytest.fixture(scope="session")
    def docker_service():
        svc = MagicMock()
        ctx = MagicMock()
        ctx.__enter__.return_value = SimpleNamespace(
            host="127.0.0.1", port=50051, container=MagicMock(), container_port=5432
        )
        ctx.__exit__.return_value = False
        svc.run.return_value = ctx
        return svc

    @contextmanager
    def _fake_provide_service(*args, **kwargs):
        yield PostgresService(
            host=kwargs.get("host", "127.0.0.1"),
            port=kwargs.get("port") or 5432,
            container=MagicMock(),
            container_port=5432,
            database=kwargs.get("database", "pytest_databases"),
            user=kwargs.get("user", "postgres"),
            password=kwargs.get("password", "super-secret"),
        )

    @contextmanager
    def _fake_provide_replication_service(*args, **kwargs):
        primary = PostgresService(
            host=kwargs.get("host", "127.0.0.1"),
            port=kwargs.get("primary_host_port") or 5432,
            container=MagicMock(),
            container_port=5432,
            database=kwargs.get("database", "pytest_databases"),
            user=kwargs.get("user", "postgres"),
            password=kwargs.get("password", "super-secret"),
        )
        replica = PostgresService(
            host=kwargs.get("host", "127.0.0.1"),
            port=kwargs.get("replica_host_port") or 5433,
            container=MagicMock(),
            container_port=5432,
            database=kwargs.get("database", "pytest_databases"),
            user=kwargs.get("user", "postgres"),
            password=kwargs.get("password", "super-secret"),
        )
        yield PostgresReplicationService(
            primary=primary,
            replica=replica,
            network="pytest_databases_postgres-replication_test",
            replication_user=kwargs.get("replication_user", "replicator"),
            replication_password=kwargs.get("replication_password", "replicator-secret"),
        )

    @contextmanager
    def _fake_provide_external(host, port=5432, **kwargs):
        yield ExternalPostgresService(
            host=host,
            port=port,
            database=kwargs.get("database", "pytest_databases"),
            user=kwargs.get("user", "postgres"),
            password=kwargs.get("password", ""),
        )

    @contextmanager
    def _fake_provide_conn(service, *, fixture_name):
        yield MagicMock(service=service, fixture_name=fixture_name)

    def test_all_fixtures(request):
        with (
            patch.object(postgres_mod, "provide_postgres_service", _fake_provide_service),
            patch.object(postgres_mod, "provide_postgres_logical_service", _fake_provide_service),
            patch.object(postgres_mod, "provide_postgres_replication_service", _fake_provide_replication_service),
            patch.object(postgres_mod, "provide_external_postgres_service", _fake_provide_external),
            patch.object(postgres_mod, "provide_postgres_connection", _fake_provide_conn),
        ):
            for name in postgres_mod.__all__:
                if name.endswith((
                    "_port",
                    "_image",
                    "_service",
                    "_connection",
                    "_startup_timeout",
                    "_template_name",
                    "_template_setup",
                    "_template_lock_dir",
                    "_template_fingerprint_sources",
                    "_template_options",
                )) or name.startswith(("postgres_", "xdist_")):
                    if name in {
                        "ExternalPostgresService",
                        "PostgresReplicationService",
                        "PostgresService",
                        "PostgresServiceProtocol",
                        "PostgresTemplateOptions",
                        "postgres_any_service",
                        "postgres_external_service",
                        "postgres_responsive",
                        "provide_default_postgres_session",
                        "provide_external_postgres_service",
                        "provide_postgres_logical_service",
                        "provide_postgres_replication_service",
                        "provide_postgres_service",
                        "provide_postgres_connection",
                    }:
                        continue
                    val = request.getfixturevalue(name)
                    if name.endswith("_port") or name in {
                        "postgres_external_host",
                        "postgres_command",
                        "postgres_shm_size",
                        "postgres_mem_limit",
                        "postgres_tmpfs",
                        "postgres_env",
                        "postgres_gucs",
                    }:
                        assert val is None
            with pytest.raises(pytest.skip.Exception):
                request.getfixturevalue("postgres_external_service")
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_provide_postgres_service_env_resources_and_init_sql(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify custom user/database env forwarding, container resource options, init_sql, and service helpers."""
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(postgres_mod.tempfile, "tempdir", str(tmp_path))

    sql_file = tmp_path / "ext.sql"
    sql_file.write_text("CREATE EXTENSION IF NOT EXISTS pg_stat_statements;", encoding="utf-8")

    container = RecordingContainer()
    container.id = "pgcontainer123456"  # type: ignore[attr-defined]
    fake_service = SimpleNamespace(host="127.0.0.1", port=15432, container=container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    docker_service.run.return_value = run_ctx

    cmd = ["postgres", "-c", "shared_preload_libraries=pg_stat_statements"]
    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres-18",
        host="127.0.0.1",
        user="custom_admin",
        password="pw",
        xdist_postgres_isolate="database",
        database="metrics_db",
        command=cmd,
        env={"PGAPPNAME": "collector_suite"},
        shm_size="256m",
        mem_limit="1g",
        volumes=["/host/conf:/etc/pg:ro"],
        init_sql=[sql_file, "CREATE TABLE t (id int);"],
    ) as svc:
        assert svc.user == "custom_admin"
        assert svc.database == "metrics_db"
        assert "user=custom_admin" in svc.dsn
        assert svc.connection_config == {
            "host": "127.0.0.1",
            "port": 15432,
            "user": "custom_admin",
            "database": "metrics_db",
            "password": "pw",
        }
        code, out = svc.exec_sql("SELECT 1", tuples_only=True)
        assert (code, out) == (0, b"1\n")

    run_kwargs = docker_service.run.call_args.kwargs
    assert run_kwargs["env"] == {
        "POSTGRES_USER": "custom_admin",
        "POSTGRES_DB": "metrics_db",
        "POSTGRES_PASSWORD": "pw",
        "PGAPPNAME": "collector_suite",
    }
    assert run_kwargs["command"] == cmd
    assert run_kwargs["shm_size"] == "256m"
    assert run_kwargs["mem_limit"] == "1g"
    assert run_kwargs["volumes"] == ["/host/conf:/etc/pg:ro"]
    assert ("metrics_db", "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;") in container.statements
    assert ("metrics_db", "CREATE TABLE t (id int);") in container.statements

    before_count = sum(1 for _, stmt in container.statements if "CREATE TABLE t" in stmt)
    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres-18",
        host="127.0.0.1",
        user="custom_admin",
        password="",
        xdist_postgres_isolate="database",
        database="metrics_db",
        env={"POSTGRES_HOST_AUTH_METHOD": "trust"},
        init_sql=[sql_file, "CREATE TABLE t (id int);"],
    ) as trust_svc:
        assert "password" not in trust_svc.connection_config
    assert "POSTGRES_PASSWORD" not in docker_service.run.call_args.kwargs["env"]
    after_count = sum(1 for _, stmt in container.statements if "CREATE TABLE t" in stmt)
    assert after_count == before_count == 1


@pytest.mark.parametrize(
    ("user", "database", "init_fail", "exc_type", "pattern"),
    [
        ("", "pytest_databases", False, ValueError, "user must be non-empty"),
        ("postgres", "bad-name", False, ValueError, "Invalid PostgreSQL database identifier"),
        ("postgres", "pytest_databases", True, RuntimeError, "PostgreSQL init_sql failed"),
    ],
)
def test_provide_postgres_service_error_branches(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    user: str,
    database: str,
    init_fail: bool,
    exc_type: type[Exception],
    pattern: str,
) -> None:
    """Verify provide_postgres_service rejects invalid parameters and surfaces init_sql failures."""
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: None)

    def _respond(_db: str, sql: str) -> Any:
        if init_fail and "BROKEN" in sql:
            return SimpleNamespace(exit_code=1, output=b"ERROR: syntax error")
        return SimpleNamespace(exit_code=0, output=b"1\n" if sql == "SELECT 1" else b"")

    container = RecordingContainer(_respond)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = SimpleNamespace(
        host="127.0.0.1", port=5432, container=container, container_port=5432
    )
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    docker_service.run.return_value = run_ctx

    with (
        pytest.raises(exc_type, match=pattern),
        provide_postgres_service(
            docker_service,
            image="postgres:18",
            name="pg",
            host="127.0.0.1",
            user=user,
            password="pw",
            xdist_postgres_isolate="database",
            database=database,
            init_sql="BROKEN SQL" if init_fail else None,
        ),
    ):
        pass


@pytest.mark.parametrize(
    ("kwargs", "exc_type", "pattern"),
    [
        ({"user": ""}, ValueError, "user must be non-empty"),
        ({"xdist_postgres_isolate": "server"}, ValueError, "not supported for external"),
        ({"timeout": 0}, ValueError, "strictly greater than zero"),
        ({"pause": 0}, ValueError, "strictly greater than zero"),
        ({"timeout": 0.05, "pause": 0.01}, TimeoutError, "was not ready within"),
    ],
)
def test_provide_external_postgres_service_validation_and_timeout(
    kwargs: dict[str, Any],
    exc_type: type[Exception],
    pattern: str,
) -> None:
    """Verify provide_external_postgres_service validates parameters and raises TimeoutError when unreachable."""
    free_port = _pick_free_port()
    with pytest.raises(exc_type, match=pattern), provide_external_postgres_service("127.0.0.1", free_port, **kwargs):
        pass


@pytest.mark.parametrize(
    ("image", "command_env", "expected_textsearch", "expected_override"),
    [
        pytest.param("gcr.io/alloydb-omni/alloydbomni:18", None, True, None, id="omni-18"),
        pytest.param("gcr.io/alloydb-omni/alloydbomni:17.1.0", None, True, None, id="omni-17-dot"),
        pytest.param("gcr.io/alloydb-omni/alloydbomni:16", None, False, None, id="omni-16"),
        pytest.param(
            "localhost:5000/alloydb-omni/alloydbomni:15-bookworm@sha256:deadbeef",
            None,
            False,
            None,
            id="omni-15-port-and-digest",
        ),
        pytest.param(
            "localhost:5000/alloydb-omni/alloydbomni",
            None,
            True,
            None,
            id="omni-registry-port-untagged",
        ),
        pytest.param("gcr.io/alloydb-omni/alloydbomni:18", "", False, None, id="command-cleared"),
        pytest.param(
            "gcr.io/alloydb-omni/alloydbomni:18",
            "postgres -c max_connections=200",
            False,
            ["postgres", "-c", "max_connections=200"],
            id="command-override",
        ),
    ],
)
def test_build_alloydb_omni_command_and_fixtures(
    monkeypatch: pytest.MonkeyPatch,
    image: str,
    command_env: str | None,
    expected_textsearch: bool,
    expected_override: list[str] | None,
) -> None:
    """Verify AlloyDB Omni command builder, tag parsing, startup timeouts, shm_size, and exec_sql timeout."""
    with_ts = build_alloydb_omni_command(include_textsearch=True)
    without_ts = build_alloydb_omni_command(include_textsearch=False)
    assert f"shared_preload_libraries={','.join(ALLOYDB_OMNI_PRELOAD_LIBRARIES)}" in with_ts
    assert f"shared_preload_libraries={','.join(ALLOYDB_OMNI_LEGACY_PRELOAD_LIBRARIES)}" in without_ts
    for guc in (
        "pg_stat_statements.track=all",
        "google_columnar_engine.enabled=on",
        "google_columnar_engine.memory_size_in_mb=256",
        "omni_enable_ml_agent_process=on",
        "google_ml_integration.enable_model_support=on",
        "google_ml_integration.enable_ai_query_engine=on",
        "alloydb_ai_nl.enabled=on",
        "max_connections=500",
    ):
        assert guc in with_ts
        assert guc in without_ts

    overridden = build_alloydb_omni_command(
        extra_gucs={"google_columnar_engine.memory_size_in_mb": "512", "log_statement": "ddl"}
    )
    assert overridden.count("google_columnar_engine.memory_size_in_mb=512") == 1
    assert "google_columnar_engine.memory_size_in_mb=256" not in overridden
    assert "log_statement=ddl" in overridden

    if command_env is None:
        monkeypatch.delenv("ALLOYDB_OMNI_COMMAND", raising=False)
        monkeypatch.delenv("ALLOYDB_OMNI_LEGACY_COMMAND", raising=False)
    else:
        monkeypatch.setenv("ALLOYDB_OMNI_COMMAND", command_env)
        monkeypatch.delenv("ALLOYDB_OMNI_LEGACY_COMMAND", raising=False)

    cmd = unwrap_fixture(postgres_mod.alloydb_omni_command)(image)
    if command_env == "":
        assert cmd is None
    elif expected_override is not None:
        assert cmd == expected_override
    else:
        assert isinstance(cmd, list)
        has_ts = any("pg_textsearch" in arg for arg in cmd)
        assert has_ts is expected_textsearch

    legacy_cmd = unwrap_fixture(postgres_mod.alloydb_omni_legacy_command)()
    if command_env == "":
        assert legacy_cmd is None
    elif expected_override is not None:
        assert legacy_cmd == expected_override
    else:
        assert isinstance(legacy_cmd, list)
        assert not any("pg_textsearch" in arg for arg in legacy_cmd)

    monkeypatch.delenv("ALLOYDB_OMNI_SHM_SIZE", raising=False)
    monkeypatch.delenv("POSTGRES_STARTUP_TIMEOUT", raising=False)
    monkeypatch.delenv("ALLOYDB_OMNI_STARTUP_TIMEOUT", raising=False)
    assert unwrap_fixture(postgres_mod.alloydb_omni_shm_size)() == "512m"
    assert unwrap_fixture(postgres_mod.postgres_startup_timeout)() == 60
    assert unwrap_fixture(postgres_mod.alloydb_omni_startup_timeout)() == 90

    monkeypatch.setenv("ALLOYDB_OMNI_SHM_SIZE", "")
    assert unwrap_fixture(postgres_mod.alloydb_omni_shm_size)() is None

    recording = RecordingContainer()
    pg_svc = _template_service(recording)
    assert pg_svc.exec_sql("SELECT 1", timeout=12.0) == (0, b"1\n")


def test_ensure_template_runs_init_sql_before_setup_sql(tmp_path: Path) -> None:
    """Verify ensure_template executes init_sql strictly before setup_sql and hashes init_sql on demand."""
    baseline = resolve_template_name("pg_tpl", setup_sql=("CREATE TABLE docs (v vector(3));",))
    without_init = resolve_template_name("pg_tpl", setup_sql=("CREATE TABLE docs (v vector(3));",), init_sql=())
    assert baseline == without_init

    with_vec = resolve_template_name(
        "pg_tpl", setup_sql=("CREATE TABLE docs (v vector(3));",), init_sql=PGVECTOR_INIT_SQL
    )
    with_other = resolve_template_name(
        "pg_tpl",
        setup_sql=("CREATE TABLE docs (v vector(3));",),
        init_sql=("CREATE EXTENSION IF NOT EXISTS pgcrypto;",),
    )
    assert with_vec != baseline
    assert with_other != with_vec

    container = RecordingContainer(_no_template_yet)
    service = _template_service(container)
    resolved = ensure_template(
        service._run_sql,
        template_name="pg_tpl",
        init_sql=PGVECTOR_INIT_SQL,
        setup_sql=("CREATE TABLE docs (v vector(3));",),
        lock_dir=tmp_path,
    )
    assert resolved == with_vec
    staging = f"{resolved}_staging"
    staged_statements = [sql for db, sql in container.statements if db == staging]
    assert staged_statements == [*PGVECTOR_INIT_SQL, "CREATE TABLE docs (v vector(3));"]


@pytest.mark.parametrize(
    ("isolate", "expect_post_clone_init"),
    [
        pytest.param("template", False, id="template-mode"),
        pytest.param("database", True, id="database-mode"),
    ],
)
def test_provide_postgres_and_external_template_init_sql_skip_duplicate_post_clone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolate: PostgresXdistIsolationLevel,
    expect_post_clone_init: bool,
) -> None:
    """Verify container and external template provisioning run init_sql on staging without duplicate post-clone runs."""
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: 1)

    container = RecordingContainer(_no_template_yet)
    fake_service = SimpleNamespace(host="127.0.0.1", port=5432, container=container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    docker_service.run.return_value = run_ctx

    cmd = build_alloydb_omni_command()
    tpl = PostgresTemplateOptions(name="ai_tpl", setup="CREATE TABLE items (v vector(3));", lock_dir=tmp_path)
    with provide_postgres_service(
        docker_service,
        image="gcr.io/alloydb-omni/alloydbomni:18",
        name="alloydb-omni",
        host="127.0.0.1",
        user="postgres",
        password="pw",
        xdist_postgres_isolate=isolate,
        database="workdb",
        timeout=90,
        shm_size="256m",
        command=cmd,
        template=tpl,
        init_sql=ALLOYDB_OMNI_INIT_SQL,
    ) as svc:
        assert svc.database == "workdb_1"

    run_kwargs = docker_service.run.call_args.kwargs
    assert run_kwargs["timeout"] == 90
    assert run_kwargs["shm_size"] == "256m"
    assert run_kwargs["command"] == cmd
    worker_init_calls = [sql for db, sql in container.statements if db == "workdb_1" and sql in ALLOYDB_OMNI_INIT_SQL]
    staging_init_calls = [
        sql for db, sql in container.statements if db.endswith("_staging") and sql in ALLOYDB_OMNI_INIT_SQL
    ]
    if expect_post_clone_init:
        assert len(worker_init_calls) == len(ALLOYDB_OMNI_INIT_SQL)
        assert staging_init_calls == []
    else:
        assert worker_init_calls == []
        assert len(staging_init_calls) == len(ALLOYDB_OMNI_INIT_SQL)

    if isolate == "template":
        ext_statements: list[tuple[str, str]] = []

        def fake_run_simple_query(
            _host: str,
            _port: int,
            *,
            user: str,
            database: str,
            sql: str,
            password: str = "",
            timeout: float = 30.0,
        ) -> tuple[int, bytes]:
            del user, password, timeout
            ext_statements.append((database, sql))
            if "datistemplate = true" in sql:
                return 0, b""
            return 0, b"1" if sql == "SELECT 1" else b""

        monkeypatch.setattr(postgres_mod, "tcp_port_open", lambda *_a, **_kw: True)
        monkeypatch.setattr(postgres_mod, "run_simple_query", fake_run_simple_query)
        with provide_external_postgres_service(
            "127.0.0.1",
            5432,
            database="extdb",
            xdist_postgres_isolate="template",
            template=PostgresTemplateOptions(
                name="ext_vec", setup="CREATE TABLE docs (v vector(3));", lock_dir=tmp_path
            ),
            init_sql=PGVECTOR_INIT_SQL,
            lock_dir=tmp_path,
        ) as ext_svc:
            assert ext_svc.database == "extdb_1"
        ext_staging = [sql for db, sql in ext_statements if db.endswith("_staging")]
        assert ext_staging == [*PGVECTOR_INIT_SQL, "CREATE TABLE docs (v vector(3));"]
        assert not [sql for db, sql in ext_statements if db == "extdb_1" and sql in PGVECTOR_INIT_SQL]


@pytest.mark.parametrize(
    (
        "fixture_name",
        "expected_timeout",
        "expected_shm",
        "expected_isolate",
        "expected_template_name",
        "expected_init_sql",
        "expect_cmd",
    ),
    [
        pytest.param("postgres_service", 60, "128m", "database", "pg_tpl", None, None, id="postgres"),
        pytest.param("postgres_19_service", 60, "128m", "database", "pg_tpl", None, None, id="postgres-19"),
        pytest.param(
            "pgvector_service", 65, "128m", "template", "pgvector_tpl", PGVECTOR_INIT_SQL, None, id="pgvector"
        ),
        pytest.param(
            "pgvector_16_service",
            65,
            "128m",
            "template",
            "pgvector_tpl",
            PGVECTOR_INIT_SQL,
            None,
            id="pgvector-16",
        ),
        pytest.param(
            "pgvector_19_service",
            65,
            "128m",
            "template",
            "pgvector_tpl",
            PGVECTOR_INIT_SQL,
            None,
            id="pgvector-19",
        ),
        pytest.param("paradedb_service", 70, "128m", "server", "paradedb_tpl", None, None, id="paradedb"),
        pytest.param("paradedb_19_service", 70, "128m", "server", "paradedb_tpl", None, None, id="paradedb-19"),
        pytest.param(
            "alloydb_omni_service",
            90,
            "256m",
            "template",
            "alloydb_tpl",
            ALLOYDB_OMNI_INIT_SQL,
            "full",
            id="alloydb-omni",
        ),
        pytest.param(
            "alloydb_omni_15_service",
            90,
            "256m",
            "template",
            "alloydb_tpl",
            ALLOYDB_OMNI_INIT_SQL,
            "legacy",
            id="alloydb-omni-15",
        ),
        pytest.param(
            "alloydb_omni_16_service",
            90,
            "256m",
            "template",
            "alloydb_tpl",
            ALLOYDB_OMNI_INIT_SQL,
            "legacy",
            id="alloydb-omni-16",
        ),
        pytest.param(
            "alloydb_omni_18_service",
            90,
            "256m",
            "template",
            "alloydb_tpl",
            ALLOYDB_OMNI_INIT_SQL,
            "full",
            id="alloydb-omni-18",
        ),
    ],
)
def test_family_services_forward_runtime_options_and_init_sql(
    monkeypatch: pytest.MonkeyPatch,
    fixture_name: str,
    expected_timeout: int,
    expected_shm: str | None,
    expected_isolate: PostgresXdistIsolationLevel,
    expected_template_name: str,
    expected_init_sql: tuple[str, ...] | None,
    expect_cmd: str | None,
) -> None:
    """Verify generated PostgreSQL family fixtures forward flavor isolation, template, tuning, and init_sql."""
    captured: list[dict[str, Any]] = []

    @contextmanager
    def _spy_provide(*args: Any, **kwargs: Any) -> Any:
        del args
        captured.append(kwargs)
        yield MagicMock()

    monkeypatch.setattr(postgres_mod, "provide_postgres_service", _spy_provide)
    fixture_fn = unwrap_fixture(getattr(postgres_mod, fixture_name))
    fixture_params = list(inspect.signature(fixture_fn).parameters)
    sample_values: dict[str, Any] = {
        "docker_service": MagicMock(),
        "postgres_image": "postgres:19",
        "pgvector_image": "pgvector/pgvector:pg19",
        "paradedb_image": "paradedb/paradedb:latest-pg19",
        "alloydb_omni_image": "gcr.io/alloydb-omni/alloydbomni:18",
        "xdist_postgres_isolation_level": "database",
        "xdist_pgvector_isolation_level": "template",
        "xdist_paradedb_isolation_level": "server",
        "xdist_alloydb_omni_isolation_level": "template",
        "postgres_host": "127.0.0.1",
        "postgres_user": "postgres",
        "postgres_password": "secret",
        "postgres_database": "pytest_databases",
        "postgres_template_options": PostgresTemplateOptions(name="pg_tpl"),
        "pgvector_template_options": PostgresTemplateOptions(name="pgvector_tpl"),
        "paradedb_template_options": PostgresTemplateOptions(name="paradedb_tpl"),
        "alloydb_omni_template_options": PostgresTemplateOptions(name="alloydb_tpl"),
        "postgres_startup_timeout": 60,
        "pgvector_startup_timeout": 65,
        "paradedb_startup_timeout": 70,
        "alloydb_omni_startup_timeout": 90,
        "postgres_command": None,
        "postgres_shm_size": "128m",
        "postgres_mem_limit": "512m",
        "postgres_tmpfs": {"/var/lib/postgresql/data": "size=64m"},
        "postgres_env": {"POSTGRES_INITDB_ARGS": "--data-checksums"},
        "postgres_gucs": {"work_mem": "16MB"},
        "postgres_init_sql": None,
        "pgvector_command": None,
        "pgvector_shm_size": "128m",
        "paradedb_command": None,
        "paradedb_shm_size": "128m",
        "alloydb_omni_shm_size": "256m",
        "alloydb_omni_command": build_alloydb_omni_command(include_textsearch=True),
        "alloydb_omni_legacy_command": build_alloydb_omni_command(include_textsearch=False),
        "_alloydb_omni_modern_command": build_alloydb_omni_command(include_textsearch=True),
    }
    call_kwargs = {param: sample_values.get(param) for param in fixture_params}
    gen = fixture_fn(**call_kwargs)
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)

    assert len(captured) == 1
    assert captured[0]["timeout"] == expected_timeout
    assert captured[0]["shm_size"] == expected_shm
    assert captured[0]["mem_limit"] == "512m"
    assert captured[0]["tmpfs"] == {"/var/lib/postgresql/data": "size=64m"}
    assert captured[0]["env"] == {"POSTGRES_INITDB_ARGS": "--data-checksums"}
    assert captured[0]["gucs"] == {"work_mem": "16MB"}
    assert captured[0]["xdist_postgres_isolate"] == expected_isolate
    assert captured[0]["template"].name == expected_template_name
    assert captured[0]["init_sql"] == expected_init_sql
    if expect_cmd == "full":
        assert any("pg_textsearch" in part for part in captured[0]["command"])
    elif expect_cmd == "legacy":
        assert not any("pg_textsearch" in part for part in captured[0]["command"])
    else:
        assert captured[0]["command"] is None


@pytest.mark.parametrize(
    ("plugins", "cli_args", "expected_backend"),
    [
        pytest.param(["pytest_databases.docker.postgres"], [], "docker", id="docker-default"),
        pytest.param(["pytest_databases.docker.postgres"], ["--postgres-backend=docker"], "docker", id="docker-cli"),
        pytest.param(
            ["pytest_databases.docker.postgres"],
            ["--postgres-backend=embedded"],
            "embedded",
            id="docker-only-switches-to-embedded",
        ),
        pytest.param(
            ["pytest_databases.docker.postgres", "pytest_databases.embedded.postgres"],
            ["--postgres-backend=docker"],
            "docker",
            id="both-plugins-docker",
        ),
    ],
)
def test_postgres_any_service_docker_plugin_selector(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    plugins: list[str],
    cli_args: list[str],
    expected_backend: str,
) -> None:
    """Verify postgres_any_service routes cleanly between Docker and embedded providers without cross-eval."""
    monkeypatch.delenv("PYTEST_DATABASES_POSTGRES_BACKEND", raising=False)
    pytester.makepyfile(f"""
    from contextlib import contextmanager
    from pathlib import Path
    from unittest.mock import MagicMock
    import pytest
    from pytest_databases import PostgresServiceProtocol
    import pytest_databases.docker.postgres as dp_mod
    import pytest_databases.embedded.postgres as ep_mod
    from pytest_databases.docker.postgres import PostgresService
    from pytest_databases.embedded.postgres import EmbeddedPostgresService, PostgresBinaries

    pytest_plugins = {plugins!r}

    @pytest.fixture(autouse=True, scope="session")
    def patch_providers(tmp_path_factory):
        d = tmp_path_factory.mktemp("pg")
        bins = PostgresBinaries(initdb=d / "initdb", postgres=d / "postgres")
        orig_doc = dp_mod.provide_postgres_service
        orig_res = ep_mod.resolve_postgres_binaries
        orig_emb = ep_mod.provide_embedded_postgres_service
        orig_prep = ep_mod._prepare_database

        @contextmanager
        def fake_doc(*args, **kwargs):
            yield PostgresService(
                host="127.0.0.1",
                port=5432,
                container=MagicMock(),
                database=kwargs.get("database", "pytest_databases"),
                user=kwargs.get("user", "postgres"),
                password=kwargs.get("password", "super-secret"),
            )

        @contextmanager
        def fake_emb(**kwargs):
            yield EmbeddedPostgresService(
                host="127.0.0.1",
                port=55432,
                user="postgres",
                database=kwargs.get("database", "pytest_databases"),
                data_dir=d,
                binaries=bins,
            )

        dp_mod.provide_postgres_service = fake_doc
        ep_mod.resolve_postgres_binaries = lambda *a, **kw: bins
        ep_mod.provide_embedded_postgres_service = fake_emb
        ep_mod._prepare_database = lambda admin, **kw: admin
        yield
        dp_mod.provide_postgres_service = orig_doc
        ep_mod.resolve_postgres_binaries = orig_res
        ep_mod.provide_embedded_postgres_service = orig_emb
        ep_mod._prepare_database = orig_prep

    @pytest.fixture(scope="session")
    def docker_service():
        if {expected_backend!r} == "embedded":
            pytest.fail("docker_service must not be evaluated when --postgres-backend=embedded")
        return MagicMock()

    @pytest.fixture(scope="session")
    def embedded_postgres_service():
        if {expected_backend!r} == "docker":
            pytest.fail("embedded_postgres_service must not be evaluated when --postgres-backend=docker")
        return MagicMock()

    def test_any(postgres_any_service):
        assert isinstance(postgres_any_service, PostgresServiceProtocol)
        if {expected_backend!r} == "embedded":
            assert isinstance(postgres_any_service, EmbeddedPostgresService)
        else:
            assert isinstance(postgres_any_service, PostgresService)
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", *cli_args)
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(APIError("daemon error"), id="api-error"),
        pytest.param(NotFound("container gone"), id="not-found"),
    ],
)
def test_exec_psql_handles_docker_api_errors(exc: Exception) -> None:
    """Verify ``exec_psql`` converts Docker ``APIError`` and ``NotFound`` into ``(-1, message)``."""
    container = MagicMock()
    container.exec_run.side_effect = exc
    code, output = postgres_mod.exec_psql(
        container,
        user="postgres",
        password="pw",
        database="postgres",
        sql="SELECT 1",
    )
    assert code == -1
    assert str(exc).encode() == output


@pytest.mark.parametrize("fixture_name", ["alloydb_omni_17_service", "alloydb_omni_18_service"])
def test_alloydb_omni_versioned_command_does_not_leak_image_override(
    monkeypatch: pytest.MonkeyPatch,
    fixture_name: str,
) -> None:
    """Verify AlloyDB Omni 17/18 command fixture does not depend on ``alloydb_omni_image``."""
    monkeypatch.delenv("ALLOYDB_OMNI_COMMAND", raising=False)
    params = inspect.signature(unwrap_fixture(getattr(postgres_mod, fixture_name))).parameters
    assert "alloydb_omni_image" not in params
    assert "_alloydb_omni_modern_command" in params
    internal_def = SimpleNamespace(func=SimpleNamespace(__module__="pytest_databases.docker.postgres"))
    fake_request = SimpleNamespace(
        _pyfuncitem=object(),
        _fixturemanager=SimpleNamespace(getfixturedefs=lambda _name, _node: [internal_def]),
    )
    modern = unwrap_fixture(postgres_mod._alloydb_omni_modern_command)(fake_request)
    assert isinstance(modern, list)
    assert any("pg_textsearch" in arg for arg in modern)
    monkeypatch.setenv("ALLOYDB_OMNI_COMMAND", "postgres -c max_connections=123")
    assert unwrap_fixture(postgres_mod._alloydb_omni_modern_command)(fake_request) == [
        "postgres",
        "-c",
        "max_connections=123",
    ]


def test_provide_postgres_service_env_credential_override_and_tmpfs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``env`` overrides for ``POSTGRES_USER``/``POSTGRES_PASSWORD`` and ``tmpfs`` propagate."""
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(postgres_mod, "tcp_port_open", lambda *_a, **_kw: True)
    container = RecordingContainer()
    fake_service = SimpleNamespace(host="127.0.0.1", port=15432, container=container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx

    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres",
        host="127.0.0.1",
        user="postgres",
        password="initial",
        xdist_postgres_isolate="database",
        env={"POSTGRES_USER": "override_user", "POSTGRES_PASSWORD": "override_password"},
        tmpfs={"/var/lib/postgresql/data": "size=256m"},
    ) as service:
        assert service.user == "override_user"
        assert service.password == "override_password"
        assert service.uri == "postgresql://override_user:override_password@127.0.0.1:15432/pytest_databases"
        assert (
            service.url("postgresql+asyncpg", query={"ssl": "disable"})
            == "postgresql+asyncpg://override_user:override_password@127.0.0.1:15432/pytest_databases?ssl=disable"
        )
        check = docker_service.run.call_args.kwargs["check"]
        assert check(fake_service) is True

    assert docker_service.run.call_args.kwargs["tmpfs"] == {"/var/lib/postgresql/data": "size=256m"}


@pytest.mark.parametrize(
    "fixture_name",
    ["postgres_service", "postgres_17_service", "postgres_18_service", "postgres_19_service"],
)
def test_postgres_image_env_precedence_and_command_fixture(
    monkeypatch: pytest.MonkeyPatch,
    fixture_name: str,
) -> None:
    """Verify ``POSTGRES_IMAGE`` and ``POSTGRES_VERSION`` precedence and ``postgres_command`` wiring."""
    monkeypatch.delenv("POSTGRES_IMAGE", raising=False)
    monkeypatch.delenv("POSTGRES_VERSION", raising=False)
    assert unwrap_fixture(postgres_mod.postgres_image)() == "postgres:19"
    assert unwrap_fixture(postgres_mod.pgvector_image)() == "pgvector/pgvector:pg19"
    assert unwrap_fixture(postgres_mod.paradedb_image)() == "paradedb/paradedb:latest-pg19"
    assert inspect.signature(provide_postgres_logical_service).parameters["image"].default == "postgres:19"
    assert inspect.signature(provide_postgres_replication_service).parameters["image"].default == "postgres:19"

    monkeypatch.setenv("POSTGRES_VERSION", "17")
    assert unwrap_fixture(postgres_mod.postgres_image)() == "postgres:17"

    monkeypatch.setenv("POSTGRES_IMAGE", "custom/postgres:16-alpine")
    assert unwrap_fixture(postgres_mod.postgres_image)() == "custom/postgres:16-alpine"

    assert unwrap_fixture(postgres_mod.postgres_command)() is None
    params = inspect.signature(unwrap_fixture(getattr(postgres_mod, fixture_name))).parameters
    assert "postgres_command" in params


def test_provide_postgres_logical_service_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_postgres_logical_service`` configures logical WAL flags and checks ``SHOW wal_level``."""
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(postgres_mod, "tcp_port_open", lambda *_a, **_kw: True)

    def _respond(_db: str, sql: str) -> Any:
        if sql == "SHOW wal_level":
            return SimpleNamespace(exit_code=0, output=b"logical\n")
        return SimpleNamespace(exit_code=0, output=b"1\n" if sql == "SELECT 1" else b"")

    container = RecordingContainer(_respond)
    fake_service = SimpleNamespace(host="127.0.0.1", port=15433, container=container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx

    with provide_postgres_logical_service(
        docker_service,
        max_replication_slots=12,
        max_wal_senders=10,
    ) as service:
        assert service.port == 15433
        check = docker_service.run.call_args.kwargs["check"]
        assert check(fake_service) is True

    assert docker_service.run.call_args.kwargs["command"] == [
        "postgres",
        "-c",
        "wal_level=logical",
        "-c",
        "max_replication_slots=12",
        "-c",
        "max_wal_senders=10",
    ]
    assert ("postgres", "SHOW wal_level") in container.statements

    with (
        pytest.raises(ValueError, match="positive integers"),
        provide_postgres_logical_service(docker_service, max_replication_slots=0),
    ):
        pass


def test_provide_postgres_service_forwards_network_and_container_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_postgres_service`` forwards network options and ``container_port``."""
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: None)
    container = RecordingContainer()
    fake_service = SimpleNamespace(host="127.0.0.1", port=25432, container=container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx

    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres",
        host="127.0.0.1",
        user="postgres",
        password="pw",
        xdist_postgres_isolate="database",
        network="pytest_databases_net_test",
        network_aliases=["pg-primary"],
    ) as service:
        assert service.container_port == 5432

    run_kwargs = docker_service.run.call_args.kwargs
    assert run_kwargs["network"] == "pytest_databases_net_test"
    assert run_kwargs["network_aliases"] == ["pg-primary"]


@pytest.mark.parametrize(
    ("raw_name", "expected_alias"),
    [
        pytest.param("Postgres_Primary_1", "postgres-primary-1", id="mixed-case-underscore"),
        pytest.param("--My.Host--", "my-host", id="trim-separators"),
        pytest.param("a" * 62 + "-b" * 10, "a" * 62, id="truncate-63-strip-trailing-hyphen"),
    ],
)
def test_sanitize_network_alias_valid(raw_name: str, expected_alias: str) -> None:
    """Verify RFC-1123 network alias normalization."""
    assert postgres_mod._sanitize_network_alias(raw_name) == expected_alias


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        pytest.param({"user": ""}, "user must be non-empty", id="empty-user"),
        pytest.param({"env": {"POSTGRES_USER": ""}}, "user must be non-empty", id="empty-env-user"),
        pytest.param({"database": "bad-db"}, "Invalid PostgreSQL database identifier", id="invalid-database"),
        pytest.param(
            {"replication_user": "bad;role"},
            "Invalid PostgreSQL database identifier",
            id="invalid-replication-user",
        ),
        pytest.param({"replication_password": ""}, "replication_password must be non-empty", id="empty-repl-password"),
        pytest.param({"max_wal_senders": 0}, "positive integers", id="zero-wal-senders"),
        pytest.param({"max_wal_senders": True}, "positive integers", id="bool-wal-senders"),
        pytest.param({"max_replication_slots": 0}, "positive integers", id="zero-repl-slots"),
        pytest.param({"timeout": 0}, "positive finite number", id="zero-timeout"),
        pytest.param({"timeout": True}, "positive finite number", id="bool-timeout"),
        pytest.param({"pause": float("nan")}, "positive finite number", id="nan-pause"),
        pytest.param({"pause": float("inf")}, "positive finite number", id="inf-pause"),
        pytest.param({"name": "___"}, "Invalid network alias", id="invalid-alias-source"),
    ],
)
def test_provide_postgres_replication_service_validation_errors(
    kwargs: dict[str, Any],
    pattern: str,
) -> None:
    """Verify invalid replication configuration raises ``ValueError`` before touching ``docker_service``."""
    docker_service = MagicMock()
    with (
        pytest.raises(ValueError, match=pattern),
        provide_postgres_replication_service(docker_service, **kwargs),
    ):
        pass
    docker_service.ensure_network.assert_not_called()
    docker_service.run.assert_not_called()


class _FakeReplicationContainer:
    """Fake container recording ``psql`` and ``sh`` calls for replication unit tests."""

    def __init__(self, cid: str) -> None:
        self.id = cid
        self.calls: list[tuple[list[str], dict[str, str] | None]] = []

    def exec_run(self, cmd: list[str], environment: dict[str, str] | None = None, *, demux: bool = False) -> Any:
        del demux
        self.calls.append((cmd, environment))
        if cmd[0] == "sh":
            return SimpleNamespace(exit_code=0, output=b"")
        sql = cmd[-1]
        if sql == "SHOW hba_file;":
            return SimpleNamespace(exit_code=0, output=b"/var/lib/postgresql/data/pg_hba.conf\n")
        if "FROM pg_roles" in sql or "FROM pg_database WHERE datname =" in sql:
            return SimpleNamespace(exit_code=0, output=b"")
        if sql == "SELECT pg_current_wal_lsn()":
            return SimpleNamespace(exit_code=0, output=b"0/16A2D88\n")
        if "pg_last_wal_replay_lsn()" in sql or "pg_stat_wal_receiver" in sql:
            return SimpleNamespace(exit_code=0, output=b"t\n")
        if sql == "SELECT 1":
            return SimpleNamespace(exit_code=0, output=b"1\n")
        return SimpleNamespace(exit_code=0, output=b"")


def _make_fake_replication_harness(tmp_path: Path) -> SimpleNamespace:
    primary_container = _FakeReplicationContainer("primary-ctr-id")
    replica_container = _FakeReplicationContainer("replica-ctr-id")
    primary_raw = SimpleNamespace(host="127.0.0.1", port=25432, container=primary_container, container_port=5432)
    replica_raw = SimpleNamespace(host="127.0.0.1", port=25433, container=replica_container, container_port=5432)
    run_calls: list[dict[str, Any]] = []
    lifecycle_events: list[str] = []

    def fake_run(**kwargs: Any) -> Any:
        run_calls.append(kwargs)
        role = "primary" if len(run_calls) == 1 else "replica"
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


@pytest.mark.parametrize(
    ("isolate", "worker_env"),
    [
        pytest.param("database", None, id="database-serial"),
        pytest.param("database", "gw0", id="database-xdist"),
        pytest.param("template", None, id="template-serial"),
        pytest.param("template", "gw0", id="template-xdist"),
        pytest.param("server", None, id="server-serial"),
        pytest.param("server", "gw0", id="server-xdist"),
    ],
)
def test_provide_postgres_replication_service_unit_wiring(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolate: PostgresXdistIsolationLevel,
    worker_env: str | None,
) -> None:
    """Verify replication container wiring, xdist isolation, probe order, bootstrap, and teardown order."""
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

    monkeypatch.setattr(postgres_mod, "tcp_port_open", fake_tcp_port_open)
    harness = _make_fake_replication_harness(tmp_path)

    worker_suffix = "_0" if worker_env is not None else ""
    expected_net = f"pg_repl{worker_suffix}" if isolate == "server" else "pg_repl"
    expected_primary_name = f"pg_repl-primary{worker_suffix}" if isolate == "server" else "pg_repl-primary"
    expected_replica_name = f"pg_repl-replica{worker_suffix}" if isolate == "server" else "pg_repl-replica"
    expected_db = f"appdb{worker_suffix}" if isolate != "server" else "appdb"

    with provide_postgres_replication_service(
        harness.docker_service,
        name="pg_repl",
        database="appdb",
        primary_host_port=35432,
        replica_host_port=35433,
        xdist_postgres_isolate=isolate,
        template=PostgresTemplateOptions(name="tpl", setup="CREATE TABLE items (id int);", lock_dir=tmp_path),
        env={
            "POSTGRES_USER": "custom_u",
            "POSTGRES_PASSWORD": "custom_pw",
            "PGDATA": "/bad",
            "PGPASSWORD": "bad",
            "POSTGRES_PRIMARY_HOST": "bad",
            "POSTGRES_PRIMARY_PORT": "9999",
            "POSTGRES_REPL_USER": "bad",
            "POSTGRES_DB": "bad",
            "POSTGRES_HOST_AUTH_METHOD": "trust",
            "PGAPPNAME": "keep-me",
        },
        shm_size="128m",
        mem_limit="512m",
        tmpfs={"/var/lib/postgresql/data": "size=64m"},
        init_sql="CREATE TABLE extra (id int);",
    ) as repl_svc:
        assert repl_svc.network == f"pytest_databases_{expected_net}_owner"
        assert (repl_svc.primary.user, repl_svc.primary.password, repl_svc.primary.database) == (
            "custom_u",
            "custom_pw",
            expected_db,
        )
        assert (repl_svc.replica.user, repl_svc.replica.password, repl_svc.replica.database) == (
            "custom_u",
            "custom_pw",
            expected_db,
        )
        assert repl_svc.primary.container_port == 5432
        assert repl_svc.replica.container_port == 5432

        before_p = len(harness.primary_container.calls)
        before_r = len(harness.replica_container.calls)
        assert harness.run_calls[0]["check"](harness.primary_raw) is False
        assert harness.run_calls[1]["check"](harness.replica_raw) is False
        assert len(harness.primary_container.calls) == before_p
        assert len(harness.replica_container.calls) == before_r

        probe_ports_open = True
        assert harness.run_calls[0]["check"](harness.primary_raw) is True
        assert harness.run_calls[1]["check"](harness.replica_raw) is True
        assert tcp_probes[-2:] == [("127.0.0.1", 25432), ("127.0.0.1", 25433)]

    assert harness.lifecycle_events == ["enter:primary", "enter:replica", "exit:replica", "exit:primary"]
    harness.docker_service.ensure_network.assert_called_once_with(expected_net)

    primary_run, replica_run = harness.run_calls
    assert primary_run["name"] == expected_primary_name
    assert replica_run["name"] == expected_replica_name
    assert "_None" not in primary_run["name"]
    assert "_None" not in replica_run["name"]
    assert primary_run["network_aliases"] == [expected_primary_name.replace("_", "-")]
    assert replica_run["network_aliases"] == [expected_replica_name.replace("_", "-")]
    assert primary_run["transient"] is (isolate == "server")
    assert replica_run["transient"] is (isolate == "server")
    assert primary_run["host_port"] == (None if isolate == "server" and worker_env is not None else 35432)
    assert replica_run["host_port"] == (None if isolate == "server" and worker_env is not None else 35433)

    assert primary_run["command"] == [
        "postgres",
        "-c",
        "wal_level=replica",
        "-c",
        "max_wal_senders=8",
        "-c",
        "max_replication_slots=8",
        "-c",
        "hot_standby=on",
        "-c",
        "listen_addresses=*",
    ]
    assert replica_run["entrypoint"] == ["sh", "-eu", "-c"]
    assert replica_run["command"] == [
        postgres_mod._POSTGRES_REPLICA_BOOTSTRAP_OUTER,
        "pg-replica-bootstrap",
        postgres_mod._POSTGRES_REPLICA_BOOTSTRAP_INNER,
    ]
    assert "chmod 700" in postgres_mod._POSTGRES_REPLICA_BOOTSTRAP_OUTER
    assert "pg_basebackup" in postgres_mod._POSTGRES_REPLICA_BOOTSTRAP_INNER
    assert replica_run["env"] == {
        "PGAPPNAME": "keep-me",
        "PGDATA": "/var/lib/postgresql/replica-data",
        "PGPASSWORD": "replicator-secret",
        "POSTGRES_PRIMARY_HOST": expected_primary_name.replace("_", "-"),
        "POSTGRES_PRIMARY_PORT": "5432",
        "POSTGRES_REPL_USER": "replicator",
    }
    assert primary_run["shm_size"] == "128m"
    assert replica_run["shm_size"] == "128m"
    assert primary_run["mem_limit"] == "512m"
    assert replica_run["mem_limit"] == "512m"
    assert primary_run["tmpfs"] == {"/var/lib/postgresql/data": "size=64m"}
    assert replica_run["tmpfs"] == {"/var/lib/postgresql/data": "size=64m"}
    assert primary_run["env"]["PGAPPNAME"] == "keep-me"

    primary_sql = [cmd[-1] for cmd, _env in harness.primary_container.calls if cmd[0] == "psql"]
    assert any('CREATE ROLE "replicator" WITH REPLICATION LOGIN PASSWORD' in sql for sql in primary_sql)
    assert "SHOW hba_file;" in primary_sql
    assert "SELECT pg_reload_conf();" in primary_sql
    assert "SELECT pg_current_wal_lsn()" in primary_sql
    assert [cmd for cmd, _env in harness.primary_container.calls if cmd[0] == "sh"] == [
        [
            "sh",
            "-eu",
            "-c",
            'if ! grep -Fqx -- "$2" "$1"; then printf "%s\\n" "$2" >> "$1"; fi',
            "pg-hba-update",
            "/var/lib/postgresql/data/pg_hba.conf",
            "host replication replicator all scram-sha-256",
        ]
    ]
    replica_sql = [cmd[-1] for cmd, _env in harness.replica_container.calls if cmd[0] == "psql"]
    assert (
        "SELECT pg_is_in_recovery() AND EXISTS (SELECT 1 FROM pg_stat_wal_receiver WHERE status = 'streaming')"
        in replica_sql
    )
    assert "SELECT pg_last_wal_replay_lsn() >= '0/16A2D88'::pg_lsn" in replica_sql


def test_postgres_replication_service_fixture_forwards_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``postgres_replication_service`` forwards port, template, and isolation fixtures."""
    captured: list[dict[str, Any]] = []

    @contextmanager
    def _spy_provide(*args: Any, **kwargs: Any) -> Any:
        del args
        captured.append(kwargs)
        yield MagicMock()

    monkeypatch.setattr(postgres_mod, "provide_postgres_replication_service", _spy_provide)
    fixture_fn = unwrap_fixture(postgres_mod.postgres_replication_service)
    tpl = PostgresTemplateOptions(name="repl_tpl")
    gen = fixture_fn(
        docker_service=MagicMock(),
        postgres_image="postgres:18",
        xdist_postgres_isolation_level="database",
        postgres_host="127.0.0.1",
        postgres_user="postgres",
        postgres_password="secret",
        postgres_database="pytest_databases",
        postgres_replication_primary_port=45432,
        postgres_replication_replica_port=45433,
        postgres_template_options=tpl,
        postgres_startup_timeout=75,
        postgres_shm_size="256m",
        postgres_mem_limit="1g",
        postgres_tmpfs={"/var/lib/postgresql/data": "size=64m"},
        postgres_env={"PGAPPNAME": "repl-test"},
        postgres_init_sql=None,
    )
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)

    assert len(captured) == 1
    assert captured[0]["primary_host_port"] == 45432
    assert captured[0]["replica_host_port"] == 45433
    assert captured[0]["template"] is tpl
    assert captured[0]["timeout"] == 75
    assert captured[0]["shm_size"] == "256m"
    assert captured[0]["mem_limit"] == "1g"
    assert captured[0]["tmpfs"] == {"/var/lib/postgresql/data": "size=64m"}
    assert captured[0]["env"] == {"PGAPPNAME": "repl-test"}


def test_postgres_replication_service_wait_for_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``PostgresReplicationService.wait_for_sync`` catch-up, error handling, timeout, and validation."""
    monkeypatch.setattr(postgres_mod.time, "sleep", lambda _s: None)
    primary_container = MagicMock()
    replica_container = MagicMock()
    primary_svc = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=primary_container,
        container_port=5432,
        database="postgres",
        user="postgres",
        password="pw",
    )
    replica_svc = PostgresService(
        host="127.0.0.1",
        port=5433,
        container=replica_container,
        container_port=5432,
        database="postgres",
        user="postgres",
        password="pw",
    )
    repl = PostgresReplicationService(
        primary=primary_svc,
        replica=replica_svc,
        network="net",
        replication_user="replicator",
        replication_password="secret",
    )

    primary_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"0/2000100\n")
    replica_container.exec_run.side_effect = [
        SimpleNamespace(exit_code=0, output=b"f\n"),
        SimpleNamespace(exit_code=0, output=b"t\n"),
    ]
    repl.wait_for_sync(timeout=5.0, pause=0.05)
    assert replica_container.exec_run.call_count == 2

    primary_container.exec_run.return_value = SimpleNamespace(exit_code=1, output=b"primary err")
    with pytest.raises(RuntimeError, match="Failed to read primary WAL LSN"):
        repl.wait_for_sync()

    primary_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"0/2000100\n")
    replica_container.exec_run.side_effect = [SimpleNamespace(exit_code=1, output=b"replica err")]
    with pytest.raises(RuntimeError, match="Failed to query replica WAL replay LSN"):
        repl.wait_for_sync()

    replica_container.exec_run.side_effect = None
    replica_container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"f\n")
    ticks = iter([0.0, 0.2, 2.5])
    monkeypatch.setattr(postgres_mod.time, "monotonic", lambda: next(ticks))
    with pytest.raises(TimeoutError, match="0/2000100"):
        repl.wait_for_sync(timeout=1.0, pause=0.05)


@pytest.mark.parametrize(
    ("timeout", "pause"),
    [
        pytest.param(0, 0.1, id="zero-timeout"),
        pytest.param(-1.0, 0.1, id="negative-timeout"),
        pytest.param(True, 0.1, id="bool-timeout"),
        pytest.param(float("nan"), 0.1, id="nan-timeout"),
        pytest.param(float("inf"), 0.1, id="inf-timeout"),
        pytest.param(1.0, 0, id="zero-pause"),
        pytest.param(1.0, False, id="bool-pause"),
        pytest.param(1.0, float("nan"), id="nan-pause"),
    ],
)
def test_postgres_replication_wait_for_sync_invalid_args(timeout: Any, pause: Any) -> None:
    """Verify ``wait_for_sync`` rejects non-positive, non-finite, or boolean timing arguments."""
    svc = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=MagicMock(),
        container_port=5432,
        database="postgres",
        user="postgres",
        password="pw",
    )
    repl = PostgresReplicationService(
        primary=svc,
        replica=svc,
        network="net",
        replication_user="replicator",
        replication_password="secret",
    )
    with pytest.raises(ValueError, match="positive finite number"):
        repl.wait_for_sync(timeout=timeout, pause=pause)


def test_postgres_replication_live(pytester: pytest.Pytester) -> None:
    """Verify ``postgres_replication_service`` replicates writes from primary to read-only replica."""
    pytester.makepyfile("""
from pytest_databases.docker.postgres import PostgresReplicationService

pytest_plugins = ["pytest_databases.docker.postgres"]


def test_streaming_replication(postgres_replication_service: PostgresReplicationService) -> None:
    p_code, p_out = postgres_replication_service.primary.exec_sql(
        "SELECT pg_is_in_recovery()",
        tuples_only=True,
    )
    assert (p_code, p_out.strip()) == (0, b"f")

    r_code, r_out = postgres_replication_service.replica.exec_sql(
        "SELECT pg_is_in_recovery()",
        tuples_only=True,
    )
    assert (r_code, r_out.strip()) == (0, b"t")

    c_code, c_out = postgres_replication_service.primary.exec_sql(
        "CREATE TABLE repl_items (id int PRIMARY KEY, label text); "
        "INSERT INTO repl_items (id, label) VALUES (1, 'replicated');"
    )
    assert c_code == 0, c_out

    postgres_replication_service.wait_for_sync()

    s_code, s_out = postgres_replication_service.replica.exec_sql(
        "SELECT label FROM repl_items WHERE id = 1",
        tuples_only=True,
    )
    assert (s_code, s_out.strip()) == (0, b"replicated")

    w_code, _w_out = postgres_replication_service.replica.exec_sql(
        "INSERT INTO repl_items (id, label) VALUES (2, 'blocked');"
    )
    assert w_code != 0
""")
    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("timeout", "expected_env"),
    [
        pytest.param(
            30.0,
            {"PGPASSWORD": "pw", "PGCONNECT_TIMEOUT": "30", "PGOPTIONS": "-c statement_timeout=30000"},
            id="default-30",
        ),
        pytest.param(
            12.0,
            {"PGPASSWORD": "pw", "PGCONNECT_TIMEOUT": "12", "PGOPTIONS": "-c statement_timeout=12000"},
            id="twelve-seconds",
        ),
        pytest.param(
            0.5,
            {"PGPASSWORD": "pw", "PGCONNECT_TIMEOUT": "1", "PGOPTIONS": "-c statement_timeout=500"},
            id="subsecond",
        ),
        pytest.param(
            0.0001,
            {"PGPASSWORD": "pw", "PGCONNECT_TIMEOUT": "1", "PGOPTIONS": "-c statement_timeout=1"},
            id="clamped-minimum",
        ),
        pytest.param(
            None,
            {"PGPASSWORD": "pw"},
            id="none-omits-timeout-env",
        ),
    ],
)
def test_exec_psql_and_service_exec_sql_timeout_env_and_validation(
    timeout: float | None,
    expected_env: dict[str, str],
) -> None:
    """Verify ``exec_psql`` and ``PostgresService.exec_sql`` propagate timeout env vars and clamp minimums."""
    container = MagicMock()
    container.exec_run.return_value = SimpleNamespace(exit_code=0, output=b"1\n")

    code, out = postgres_mod.exec_psql(
        container,
        user="postgres",
        password="pw",
        database="postgres",
        sql="SELECT 1",
        tuples_only=True,
        timeout=timeout,
    )
    assert (code, out) == (0, b"1\n")
    assert container.exec_run.call_args.kwargs["environment"] == expected_env

    container.exec_run.reset_mock()
    service = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=container,
        database="appdb",
        user="postgres",
        password="pw",
    )
    svc_code, svc_out = service.exec_sql("SELECT 1", timeout=timeout)
    assert (svc_code, svc_out) == (0, b"1\n")
    assert container.exec_run.call_args.kwargs["environment"] == expected_env


@pytest.mark.parametrize(
    "bad_timeout",
    [
        pytest.param(0, id="zero"),
        pytest.param(-5.0, id="negative"),
        pytest.param(True, id="bool-true"),
        pytest.param(False, id="bool-false"),
        pytest.param(float("nan"), id="nan"),
        pytest.param(float("inf"), id="inf"),
    ],
)
def test_exec_psql_and_service_exec_sql_invalid_timeout_raises(bad_timeout: Any) -> None:
    """Verify invalid timeouts raise ``ValueError`` before invoking ``container.exec_run``."""
    container = MagicMock()
    with pytest.raises(ValueError, match="positive finite number"):
        postgres_mod.exec_psql(
            container,
            user="postgres",
            password="pw",
            database="postgres",
            sql="SELECT 1",
            timeout=bad_timeout,
        )
    container.exec_run.assert_not_called()

    service = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=container,
        database="appdb",
        user="postgres",
        password="pw",
    )
    with pytest.raises(ValueError, match="positive finite number"):
        service.exec_sql("SELECT 1", timeout=bad_timeout)
    container.exec_run.assert_not_called()


@pytest.mark.parametrize(
    ("worker_num", "expected_db", "contention_error", "teardown_exc", "expect_drop"),
    [
        pytest.param(
            1,
            "pytest_databases_1",
            'ERROR: source database "tpl" is being accessed by other users',
            None,
            True,
            id="xdist-retry-accessed-by-other-users-and-drop",
        ),
        pytest.param(
            1,
            "pytest_databases_1",
            "ERROR: tuple concurrently updated",
            NotFound("container stopped"),
            True,
            id="xdist-retry-tuple-concurrent-and-suppress-notfound",
        ),
        pytest.param(
            1,
            "pytest_databases_1",
            'ERROR: source database "tpl" is being accessed by other users',
            RuntimeError("drop failed"),
            True,
            id="xdist-suppress-runtimeerror-on-drop",
        ),
        pytest.param(
            None,
            "pytest_databases",
            'ERROR: source database "tpl" is being accessed by other users',
            None,
            False,
            id="single-process-skips-teardown-drop",
        ),
    ],
)
def test_provide_postgres_service_template_clone_retry_and_xdist_teardown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    worker_num: int | None,
    expected_db: str,
    contention_error: str,
    teardown_exc: Exception | None,
    expect_drop: bool,
) -> None:
    """Verify template clone retries transient contention under ops lock and tears down xdist worker DBs safely."""
    sleep_calls: list[float] = []
    monkeypatch.setattr(postgres_mod.time, "sleep", sleep_calls.append)
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: worker_num)

    clone_attempts = 0
    drop_calls: list[str] = []

    def fake_ensure_template(self: PostgresService, *_args: Any, **_kwargs: Any) -> str:
        return "pytest_databases_template_deadbeef"

    def fake_create_worker_db(self: PostgresService, template_name: str, worker_db: str) -> str:
        nonlocal clone_attempts
        assert template_name == "pytest_databases_template_deadbeef"
        clone_attempts += 1
        if clone_attempts < 3:
            raise RuntimeError(contention_error)
        return worker_db

    def fake_drop_db(self: PostgresService, db_name: str) -> None:
        drop_calls.append(db_name)
        if teardown_exc is not None:
            raise teardown_exc

    monkeypatch.setattr(PostgresService, "ensure_template", fake_ensure_template)
    monkeypatch.setattr(PostgresService, "create_worker_database_from_template", fake_create_worker_db)
    monkeypatch.setattr(PostgresService, "drop_database_force", fake_drop_db)

    fake_service = SimpleNamespace(host="127.0.0.1", port=5432, container=MagicMock(), container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.temp_dir = tmp_path
    docker_service.run.return_value = run_ctx

    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres",
        host="127.0.0.1",
        user="postgres",
        password="pw",
        xdist_postgres_isolate="template",
        template=PostgresTemplateOptions(setup="CREATE TABLE items (id int);"),
    ) as service:
        assert service.database == expected_db

    assert clone_attempts == 3
    assert sleep_calls == [pytest.approx(0.2), pytest.approx(0.4)]
    assert list(tmp_path.glob("pytest-databases-pg-tpl-ops-*.lock"))
    if expect_drop:
        assert drop_calls == [expected_db]
    else:
        assert drop_calls == []


@pytest.mark.parametrize(
    ("error_msg", "expected_attempts", "expected_sleeps"),
    [
        pytest.param(
            'ERROR: source database "tpl" is being accessed by other users',
            5,
            [0.2, 0.4, 0.6, 0.8],
            id="exhausts-five-attempts",
        ),
        pytest.param(
            "ERROR: permission denied to create database",
            1,
            [],
            id="non-contention-fails-immediately",
        ),
    ],
)
def test_clone_from_template_locked_failure_modes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error_msg: str,
    expected_attempts: int,
    expected_sleeps: list[float],
) -> None:
    """Verify ``_clone_from_template_locked`` caps contention retries and does not retry unrelated errors."""
    sleep_calls: list[float] = []
    monkeypatch.setattr(postgres_mod.time, "sleep", sleep_calls.append)

    attempts = 0
    admin = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=MagicMock(),
        database="postgres",
        user="postgres",
        password="pw",
    )

    def fake_create(_self: PostgresService, _tpl: str, _db: str) -> str:
        nonlocal attempts
        attempts += 1
        raise RuntimeError(error_msg)

    monkeypatch.setattr(PostgresService, "create_worker_database_from_template", fake_create)
    with pytest.raises(RuntimeError, match=error_msg):
        postgres_mod._clone_from_template_locked(
            admin,
            template_name="tpl",
            db_name="worker_1",
            lock_dir=tmp_path,
            scope="127.0.0.1_5432",
            lock_timeout=10.0,
        )

    assert attempts == expected_attempts
    assert sleep_calls == pytest.approx(expected_sleeps)


@pytest.mark.parametrize(
    ("worker_num", "expected_db", "expect_drop"),
    [
        pytest.param(1, "extdb_1", True, id="external-xdist-drops-worker-db"),
        pytest.param(None, "extdb", False, id="external-single-process-keeps-db"),
    ],
)
def test_provide_external_postgres_service_template_retry_and_xdist_teardown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    worker_num: int | None,
    expected_db: str,
    expect_drop: bool,
) -> None:
    """Verify external PostgreSQL template mode retries contention and drops xdist worker DBs under ops lock."""
    monkeypatch.setattr(postgres_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr(postgres_mod, "tcp_port_open", lambda *_a, **_kw: True)
    monkeypatch.setattr(postgres_mod, "run_simple_query", lambda *_a, **_kw: (0, b"1"))

    clone_attempts = 0
    drop_calls: list[str] = []

    def fake_ensure_template(self: postgres_mod.ExternalPostgresService, *_a: Any, **_kw: Any) -> str:
        return "ext_tpl_deadbeef"

    def fake_create_worker_db(self: postgres_mod.ExternalPostgresService, template_name: str, worker_db: str) -> str:
        nonlocal clone_attempts
        assert template_name == "ext_tpl_deadbeef"
        clone_attempts += 1
        if clone_attempts == 1:
            msg = "tuple concurrently updated"
            raise RuntimeError(msg)
        return worker_db

    def fake_drop_db(self: postgres_mod.ExternalPostgresService, db_name: str) -> None:
        drop_calls.append(db_name)

    monkeypatch.setattr(postgres_mod.ExternalPostgresService, "ensure_template", fake_ensure_template)
    monkeypatch.setattr(
        postgres_mod.ExternalPostgresService,
        "create_worker_database_from_template",
        fake_create_worker_db,
    )
    monkeypatch.setattr(postgres_mod.ExternalPostgresService, "drop_database_force", fake_drop_db)

    with provide_external_postgres_service(
        "127.0.0.1",
        5432,
        database="extdb",
        xdist_postgres_isolate="template",
        template=PostgresTemplateOptions(name="ext_tpl", setup="CREATE TABLE items (id int);"),
        lock_dir=tmp_path,
    ) as svc:
        assert svc.database == expected_db

    assert clone_attempts == 2
    assert list(tmp_path.glob("pytest-databases-pg-tpl-ops-*.lock"))
    if expect_drop:
        assert drop_calls == [expected_db]
    else:
        assert drop_calls == []


@pytest.mark.parametrize(
    (
        "fixture_name",
        "override_command",
        "override_image_15",
        "expected_contains_custom",
        "expected_contains_textsearch",
    ),
    [
        pytest.param("alloydb_omni_17_service", False, False, False, True, id="17-default"),
        pytest.param("alloydb_omni_17_service", False, True, False, True, id="17-image-15-isolated"),
        pytest.param("alloydb_omni_17_service", True, False, True, False, id="17-custom-command"),
        pytest.param("alloydb_omni_17_service", True, True, True, False, id="17-custom-command-and-image-15"),
        pytest.param("alloydb_omni_18_service", False, False, False, True, id="18-default"),
        pytest.param("alloydb_omni_18_service", False, True, False, True, id="18-image-15-isolated"),
        pytest.param("alloydb_omni_18_service", True, False, True, False, id="18-custom-command"),
        pytest.param("alloydb_omni_18_service", True, True, True, False, id="18-custom-command-and-image-15"),
    ],
)
def test_alloydb_omni_17_and_18_honor_external_command_override_without_image_leak(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    fixture_name: str,
    override_command: bool,
    override_image_15: bool,
    expected_contains_custom: bool,
    expected_contains_textsearch: bool,
) -> None:
    """Verify AlloyDB Omni 17/18 honor external ``alloydb_omni_command`` without evaluating ``alloydb_omni_image``."""
    monkeypatch.delenv("ALLOYDB_OMNI_COMMAND", raising=False)
    override_blocks: list[str] = []
    if override_command:
        override_blocks.append(
            """
@pytest.fixture(scope="session")
def alloydb_omni_command():
    return ["postgres", "-c", "max_connections=77"]
"""
        )
    if override_image_15:
        override_blocks.append(
            """
@pytest.fixture(scope="session")
def alloydb_omni_image():
    pytest.fail("alloydb_omni_image must not be evaluated for versioned AlloyDB Omni 17/18 services")
"""
        )
    overrides_src = "\n".join(override_blocks)
    pytester.makepyfile(f"""
from contextlib import contextmanager
from unittest.mock import MagicMock, patch
import pytest
from pytest_databases import helpers as helpers_mod
from pytest_databases.docker import postgres as postgres_mod
from pytest_databases.docker.postgres import PostgresService

pytest_plugins = ["pytest_databases.docker.postgres"]

captured_commands = []

@pytest.fixture(scope="session")
def docker_service():
    return MagicMock()

@pytest.fixture(autouse=True, scope="session")
def patch_provide():
    @contextmanager
    def fake_provide(*args, **kwargs):
        del args
        captured_commands.append(kwargs["command"])
        yield PostgresService(
            host="127.0.0.1",
            port=5432,
            container=MagicMock(),
            database="pytest_databases",
            user="postgres",
            password="super-secret",
        )

    with (
        patch.object(postgres_mod, "provide_postgres_service", fake_provide),
        patch.object(postgres_mod, "provide_postgres_logical_service", fake_provide),
    ):
        yield

{overrides_src}

def test_command_wiring({fixture_name}):
    assert len(captured_commands) == 1
    cmd = captured_commands[0]
    assert isinstance(cmd, list)
    assert ("max_connections=77" in cmd) is {expected_contains_custom!r}
    assert any("pg_textsearch" in arg for arg in cmd) is {expected_contains_textsearch!r}
""")
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize("flavor", ["pgvector", "paradedb", "alloydb_omni", "postgres_logical"])
@pytest.mark.parametrize("mode", ["inherit", "override", "clear_empty"])
def test_flavor_template_and_isolation_inheritance_and_override(
    pytester: pytest.Pytester,
    flavor: str,
    mode: str,
) -> None:
    """Verify flavor isolation and template overrides inherit from generic fixtures and override independently."""
    extra_overrides = ""
    if mode == "override":
        extra_overrides = f"""
@pytest.fixture(scope="session")
def xdist_{flavor}_isolation_level():
    return "database"

@pytest.fixture(scope="session")
def {flavor}_template_name():
    return "flavor_tpl"

@pytest.fixture(scope="session")
def {flavor}_template_setup():
    return ["CREATE TABLE flavor_only (id int)"]

@pytest.fixture(scope="session")
def {flavor}_template_lock_dir():
    return "/tmp/flavor-locks"

@pytest.fixture(scope="session")
def {flavor}_template_fingerprint_sources():
    return ("v2",)
"""
    elif mode == "clear_empty":
        extra_overrides = f"""
@pytest.fixture(scope="session")
def {flavor}_template_setup():
    return ()

@pytest.fixture(scope="session")
def {flavor}_template_fingerprint_sources():
    return ()
"""

    pytester.makepyfile(f"""
from contextlib import contextmanager
from unittest.mock import MagicMock, patch
import pytest
from pytest_databases import helpers as helpers_mod
from pytest_databases.docker import postgres as postgres_mod
from pytest_databases.docker.postgres import PostgresService

pytest_plugins = ["pytest_databases.docker.postgres"]

captured = {{}}

@pytest.fixture(scope="session")
def docker_service():
    return MagicMock()

@pytest.fixture(autouse=True, scope="session")
def patch_provide():
    @contextmanager
    def fake_provide(*args, **kwargs):
        del args
        captured[kwargs["name"]] = kwargs
        yield PostgresService(
            host="127.0.0.1",
            port=5432,
            container=MagicMock(),
            database="pytest_databases",
            user="postgres",
            password="super-secret",
        )

    with (
        patch.object(postgres_mod, "provide_postgres_service", fake_provide),
        patch.object(postgres_mod, "provide_postgres_logical_service", fake_provide),
    ):
        yield

@pytest.fixture(scope="session")
def xdist_postgres_isolation_level():
    return "template"

@pytest.fixture(scope="session")
def postgres_template_name():
    return "base_tpl"

@pytest.fixture(scope="session")
def postgres_template_setup():
    return ["CREATE TABLE shared_tbl (id int)"]

@pytest.fixture(scope="session")
def postgres_template_lock_dir():
    return "/tmp/base-locks"

@pytest.fixture(scope="session")
def postgres_template_fingerprint_sources():
    return ("v1",)

{extra_overrides}

def test_inheritance(postgres_service, {flavor}_service):
    del postgres_service, {flavor}_service
    base_call = captured["postgres"]
    flavor_key = "{flavor}".replace("_", "-")
    flavor_call = captured[flavor_key]
    assert base_call["xdist_postgres_isolate"] == "template"
    assert base_call["template"].name == "base_tpl"
    assert base_call["template"].setup == ["CREATE TABLE shared_tbl (id int)"]
    assert base_call["template"].lock_dir == "/tmp/base-locks"
    assert base_call["template"].fingerprint_sources == ("v1",)

    if {mode!r} == "inherit":
        assert flavor_call["xdist_postgres_isolate"] == "template"
        assert flavor_call["template"].name == "base_tpl"
        assert flavor_call["template"].setup == ["CREATE TABLE shared_tbl (id int)"]
        assert flavor_call["template"].lock_dir == "/tmp/base-locks"
        assert flavor_call["template"].fingerprint_sources == ("v1",)
    elif {mode!r} == "override":
        assert flavor_call["xdist_postgres_isolate"] == "database"
        assert flavor_call["template"].name == "flavor_tpl"
        assert flavor_call["template"].setup == ["CREATE TABLE flavor_only (id int)"]
        assert flavor_call["template"].lock_dir == "/tmp/flavor-locks"
        assert flavor_call["template"].fingerprint_sources == ("v2",)
    else:
        assert flavor_call["xdist_postgres_isolate"] == "template"
        assert flavor_call["template"].name == "base_tpl"
        assert flavor_call["template"].setup == ()
        assert flavor_call["template"].fingerprint_sources == ()
""")
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("gucs", "base_command", "expected"),
    [
        pytest.param(None, None, None, id="both-none"),
        pytest.param({}, ["postgres", "-N", "20"], ["postgres", "-N", "20"], id="empty-gucs-keeps-base"),
        pytest.param({"fsync": "off"}, None, ["postgres", "-c", "fsync=off"], id="gucs-no-base"),
        pytest.param({"fsync": "off"}, [], ["postgres", "-c", "fsync=off"], id="gucs-empty-list-base"),
        pytest.param({"fsync": "off"}, "   ", ["postgres", "-c", "fsync=off"], id="gucs-blank-str-base"),
        pytest.param(
            {"work_mem": "16MB"},
            ["postgres", "-c", "wal_level=logical"],
            ["postgres", "-c", "wal_level=logical", "-c", "work_mem=16MB"],
            id="gucs-append-list",
        ),
        pytest.param(
            {"work_mem": "16MB"},
            "postgres -N 50",
            ["postgres", "-N", "50", "-c", "work_mem=16MB"],
            id="gucs-append-str",
        ),
        pytest.param(
            {"pg_stat_statements.track": "all", "work_mem": "32MB"},
            None,
            ["postgres", "-c", "pg_stat_statements.track=all", "-c", "work_mem=32MB"],
            id="dotted-guc-key",
        ),
    ],
)
def test_build_postgres_command_valid(
    gucs: dict[str, str] | None,
    base_command: str | list[str] | None,
    expected: list[str] | None,
) -> None:
    """Verify ``build_postgres_command`` builds validated ``-c`` arguments without mutating caller lists."""
    snapshot = list(base_command) if isinstance(base_command, list) else base_command
    assert build_postgres_command(gucs, base_command=base_command) == expected
    if isinstance(base_command, list):
        assert base_command == snapshot


@pytest.mark.parametrize("bad_key", ["", "bad;drop", "123abc", "work mem", "bad=key"])
def test_build_postgres_command_invalid_guc_key(bad_key: str) -> None:
    """Verify invalid GUC parameter names raise ``ValueError``."""
    with pytest.raises(ValueError, match="Invalid PostgreSQL GUC parameter name"):
        build_postgres_command({bad_key: "1"})


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_name", "expected"),
    [
        pytest.param("POSTGRES_COMMAND", None, "postgres_command", None, id="command-unset"),
        pytest.param("POSTGRES_COMMAND", "   ", "postgres_command", None, id="command-blank"),
        pytest.param(
            "POSTGRES_COMMAND",
            'postgres -N 50 -c "log_statement=all"',
            "postgres_command",
            ["postgres", "-N", "50", "-c", "log_statement=all"],
            id="command-parsed",
        ),
        pytest.param("POSTGRES_SHM_SIZE", None, "postgres_shm_size", None, id="shm-unset"),
        pytest.param("POSTGRES_SHM_SIZE", "   ", "postgres_shm_size", None, id="shm-blank"),
        pytest.param("POSTGRES_SHM_SIZE", " 256m ", "postgres_shm_size", "256m", id="shm-set"),
        pytest.param("POSTGRES_MEM_LIMIT", None, "postgres_mem_limit", None, id="mem-unset"),
        pytest.param("POSTGRES_MEM_LIMIT", "   ", "postgres_mem_limit", None, id="mem-blank"),
        pytest.param("POSTGRES_MEM_LIMIT", " 1g ", "postgres_mem_limit", "1g", id="mem-set"),
    ],
)
def test_tuning_env_fixtures(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_name: str,
    expected: Any,
) -> None:
    """Verify PostgreSQL command, shm_size, and mem_limit fixtures parse and strip environment overrides."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    assert unwrap_fixture(getattr(postgres_mod, fixture_name))() == expected


@pytest.mark.parametrize(
    ("env_var", "fixture_name"),
    [
        pytest.param("PGVECTOR_STARTUP_TIMEOUT", "pgvector_startup_timeout", id="pgvector"),
        pytest.param("PARADEDB_STARTUP_TIMEOUT", "paradedb_startup_timeout", id="paradedb"),
    ],
)
@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        pytest.param(None, 75, id="inherit-default"),
        pytest.param("   ", 75, id="blank-inherits"),
        pytest.param("120", 120, id="valid-override"),
        pytest.param("0", ValueError, id="zero-invalid"),
        pytest.param("-5", ValueError, id="negative-invalid"),
        pytest.param("abc", ValueError, id="non-int-invalid"),
    ],
)
def test_flavor_startup_timeout_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    fixture_name: str,
    raw_value: str | None,
    expected: int | type[Exception],
) -> None:
    """Verify flavor startup timeout fixtures inherit ``postgres_startup_timeout`` or validate env overrides."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    fixture_fn = unwrap_fixture(getattr(postgres_mod, fixture_name))
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            fixture_fn(75)
    else:
        assert fixture_fn(75) == expected


def test_build_postgres_command_and_tuning_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``provide_postgres_service``, ``provide_postgres_logical_service``, and session fallback forward tuning."""
    monkeypatch.setattr(postgres_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(postgres_mod, "tcp_port_open", lambda *_a, **_kw: True)

    def _respond(_db: str, sql: str) -> Any:
        if sql == "SHOW wal_level":
            return SimpleNamespace(exit_code=0, output=b"logical\n")
        return SimpleNamespace(exit_code=0, output=b"1\n" if sql == "SELECT 1" else b"")

    container = RecordingContainer(_respond)
    fake_service = SimpleNamespace(host="127.0.0.1", port=15432, container=container, container_port=5432)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False
    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx

    with provide_postgres_service(
        docker_service,
        image="postgres:18",
        name="postgres",
        host="127.0.0.1",
        user="postgres",
        password="pw",
        xdist_postgres_isolate="database",
        command="postgres -N 50",
        gucs={"work_mem": "16MB"},
    ):
        pass
    assert docker_service.run.call_args.kwargs["command"] == ["postgres", "-N", "50", "-c", "work_mem=16MB"]

    alloydb_cmd = build_alloydb_omni_command(include_textsearch=True)
    with provide_postgres_service(
        docker_service,
        image="gcr.io/alloydb-omni/alloydbomni:18",
        name="alloydb-omni",
        host="127.0.0.1",
        user="postgres",
        password="pw",
        xdist_postgres_isolate="database",
        command=alloydb_cmd,
        gucs={"work_mem": "16MB"},
    ):
        pass
    alloydb_effective = docker_service.run.call_args.kwargs["command"]
    assert "-c" in alloydb_effective
    assert "work_mem=16MB" in alloydb_effective
    assert any("shared_preload_libraries=" in arg for arg in alloydb_effective)

    with provide_postgres_logical_service(
        docker_service,
        gucs={"work_mem": "16MB"},
        shm_size="256m",
        mem_limit="512m",
        tmpfs={"/var/lib/postgresql/data": "size=64m"},
        env={"POSTGRES_INITDB_ARGS": "--data-checksums"},
    ):
        pass
    logical_kwargs = docker_service.run.call_args.kwargs
    assert logical_kwargs["command"] == [
        "postgres",
        "-c",
        "wal_level=logical",
        "-c",
        "max_replication_slots=8",
        "-c",
        "max_wal_senders=8",
        "-c",
        "work_mem=16MB",
    ]
    assert logical_kwargs["shm_size"] == "256m"
    assert logical_kwargs["mem_limit"] == "512m"
    assert logical_kwargs["tmpfs"] == {"/var/lib/postgresql/data": "size=64m"}
    assert logical_kwargs["env"]["POSTGRES_INITDB_ARGS"] == "--data-checksums"


def test_logical_and_default_session_forward_tuning_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``postgres_logical_service`` and ``provide_default_postgres_session`` forward tuning fixtures."""
    captured_logical: list[dict[str, Any]] = []
    captured_default: list[dict[str, Any]] = []

    @contextmanager
    def _spy_logical(*args: Any, **kwargs: Any) -> Any:
        del args
        captured_logical.append(kwargs)
        yield MagicMock()

    @contextmanager
    def _spy_default(*args: Any, **kwargs: Any) -> Any:
        del args
        captured_default.append(kwargs)
        yield MagicMock()

    monkeypatch.setattr(postgres_mod, "provide_postgres_logical_service", _spy_logical)
    logical_fn = unwrap_fixture(postgres_mod.postgres_logical_service)
    gen = logical_fn(
        docker_service=MagicMock(),
        postgres_image="postgres:18",
        xdist_postgres_logical_isolation_level="database",
        postgres_host="127.0.0.1",
        postgres_user="postgres",
        postgres_password="pw",
        postgres_database="pytest_databases",
        postgres_logical_port=None,
        postgres_logical_template_options=PostgresTemplateOptions(),
        postgres_startup_timeout=60,
        postgres_logical_command=None,
        postgres_logical_shm_size="128m",
        postgres_mem_limit="512m",
        postgres_tmpfs={"/var/lib/postgresql/data": "size=64m"},
        postgres_env={"PG_TZ": "UTC"},
        postgres_gucs={"work_mem": "16MB"},
        postgres_init_sql=None,
    )
    next(gen)
    with pytest.raises(StopIteration):
        next(gen)
    assert len(captured_logical) == 1
    assert captured_logical[0]["xdist_postgres_isolate"] == "database"
    assert captured_logical[0]["template"] == PostgresTemplateOptions()
    assert captured_logical[0]["shm_size"] == "128m"
    assert captured_logical[0]["mem_limit"] == "512m"
    assert captured_logical[0]["tmpfs"] == {"/var/lib/postgresql/data": "size=64m"}
    assert captured_logical[0]["env"] == {"PG_TZ": "UTC"}
    assert captured_logical[0]["gucs"] == {"work_mem": "16MB"}

    monkeypatch.setattr(postgres_mod, "provide_postgres_service", _spy_default)
    monkeypatch.setenv("POSTGRES_COMMAND", "postgres -N 40")
    monkeypatch.setenv("POSTGRES_SHM_SIZE", "256m")
    monkeypatch.setenv("POSTGRES_MEM_LIMIT", "1g")
    monkeypatch.delenv("POSTGRES_EXTERNAL_HOST", raising=False)
    monkeypatch.delenv("POSTGRES_IMAGE", raising=False)
    monkeypatch.delenv("POSTGRES_VERSION", raising=False)

    fake_request = MagicMock()
    fixture_values: dict[str, Any] = {
        "docker_service": MagicMock(),
        "postgres_tmpfs": {"/var/run/postgresql": "size=16m"},
        "postgres_env": {"TZ": "UTC"},
        "postgres_gucs": {"fsync": "off"},
    }
    fake_request.session._fixturemanager.getfixturedefs.side_effect = lambda name, _node: (
        [object()] if name in fixture_values else None
    )
    fake_request.getfixturevalue.side_effect = fixture_values.__getitem__

    with provide_default_postgres_session(fake_request):
        pass
    assert len(captured_default) == 1
    assert captured_default[0]["command"] == ["postgres", "-N", "40"]
    assert captured_default[0]["shm_size"] == "256m"
    assert captured_default[0]["mem_limit"] == "1g"
    assert captured_default[0]["tmpfs"] == {"/var/run/postgresql": "size=16m"}
    assert captured_default[0]["env"] == {"TZ": "UTC"}
    assert captured_default[0]["gucs"] == {"fsync": "off"}


@pytest.mark.parametrize("use_setup_fn", [pytest.param(False, id="sql-only"), pytest.param(True, id="with-setup-fn")])
def test_build_template_locks_connections_before_terminating_backends(use_setup_fn: bool) -> None:
    """Verify ``_build_template`` disables new connections on staging before terminating backends."""
    calls: list[tuple[str, str, bool]] = []

    def _run_sql(database: str, sql: str, *, tuples_only: bool = False) -> tuple[int, bytes]:
        calls.append((database, sql, tuples_only))
        if sql.startswith("SELECT count(*)"):
            return 0, b"0\n"
        return 0, b""

    setup_fn = (lambda db: calls.append((db, "SETUP_FN", False))) if use_setup_fn else None
    helpers_mod._build_template(
        _run_sql,
        staging="tpl_staging",
        name="tpl",
        setup_sql=("CREATE TABLE items (id int);",),
        setup_fn=setup_fn,
    )

    executed = [sql for _db, sql, _tuples in calls]
    lock_sql = 'ALTER DATABASE "tpl_staging" WITH is_template = true allow_connections = false;'
    terminate_sql = (
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'tpl_staging' "
        "AND pid <> pg_backend_pid();"
    )
    rename_sql = 'ALTER DATABASE "tpl_staging" RENAME TO "tpl";'
    assert executed.index(lock_sql) < executed.index(terminate_sql)
    assert executed.index(terminate_sql) < executed.index(rename_sql)


@pytest.mark.parametrize(
    ("responses", "expected_polls", "expected_sleeps"),
    [
        pytest.param([(0, b"0\n")], 1, 0, id="immediate-zero"),
        pytest.param([(0, b"2\n"), (0, b"1\n"), (0, b"0\n")], 3, 2, id="drains-after-two-polls"),
        pytest.param([(1, b"error")], 1, 0, id="nonzero-exit-breaks-early"),
        pytest.param([(0, b"")], 1, 0, id="empty-output-breaks-early"),
        pytest.param([(0, b"mocked\n")], 1, 0, id="non-digit-output-breaks-early"),
        pytest.param([(0, "\u00b2\n".encode())], 1, 0, id="non-ascii-digit-breaks-early"),
        pytest.param([(0, b"1\n")] * 25, 20, 19, id="max-20-polls-cap"),
    ],
)
def test_terminate_backends_polling(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[tuple[int, bytes]],
    expected_polls: int,
    expected_sleeps: int,
) -> None:
    """Verify ``_terminate_backends`` polls active backend counts up to 20 times and exits early on mocks/errors."""
    sleep_calls: list[float] = []
    monkeypatch.setattr(helpers_mod.time, "sleep", sleep_calls.append)

    poll_calls: list[tuple[str, str, bool]] = []
    terminate_calls: list[tuple[str, str, bool]] = []
    remaining = list(responses)
    expected_count_sql = "SELECT count(*) FROM pg_stat_activity WHERE datname = 'app_db' AND pid <> pg_backend_pid();"

    def _run_sql(database: str, sql: str, *, tuples_only: bool = False) -> tuple[int, bytes]:
        if sql.startswith("SELECT pg_terminate_backend"):
            terminate_calls.append((database, sql, tuples_only))
            return 0, b""
        poll_calls.append((database, sql, tuples_only))
        return remaining.pop(0)

    helpers_mod._terminate_backends(_run_sql, "app_db")

    assert len(terminate_calls) == 1
    assert len(poll_calls) == expected_polls
    assert all(db == "postgres" and sql == expected_count_sql and tuples is True for db, sql, tuples in poll_calls)
    assert sleep_calls == [0.05] * expected_sleeps


@pytest.mark.parametrize("tuples_only", [pytest.param(False, id="default"), pytest.param(True, id="tuples-only")])
def test_postgres_service_run_sql_disables_timeout(tuples_only: bool) -> None:
    """Verify ``PostgresService._run_sql`` invokes ``exec_sql`` with ``timeout=None``."""
    recorded_envs: list[dict[str, str]] = []
    container = MagicMock()

    def _exec_run(cmd: list[str], *, environment: dict[str, str], demux: bool = False) -> Any:
        del cmd, demux
        recorded_envs.append(environment)
        return SimpleNamespace(exit_code=0, output=b"1\n")

    container.exec_run.side_effect = _exec_run
    service = PostgresService(
        host="127.0.0.1",
        port=5432,
        container=container,
        database="postgres",
        user="postgres",
        password="pw",
    )

    assert service._run_sql("app_db", "SELECT 1", tuples_only=tuples_only) == (0, b"1\n")
    assert recorded_envs == [{"PGPASSWORD": "pw"}]

    assert service.exec_sql("SELECT 1", tuples_only=tuples_only) == (0, b"1\n")
    assert "PGCONNECT_TIMEOUT" in recorded_envs[1]
    assert "PGOPTIONS" in recorded_envs[1]


@pytest.mark.parametrize("replication_user", ["replicator", "custom_repl"])
def test_ensure_postgres_hba_rule_uses_scram_sha_256(replication_user: str) -> None:
    """Verify replication ``pg_hba.conf`` rules require ``scram-sha-256`` instead of ``md5``."""
    container = _FakeReplicationContainer("primary-ctr")
    postgres_mod._ensure_postgres_hba_rule(
        cast("Any", container),
        admin_user="postgres",
        admin_password="pw",
        replication_user=replication_user,
    )
    sh_calls = [cmd for cmd, _env in container.calls if cmd[0] == "sh"]
    assert len(sh_calls) == 1
    assert sh_calls[0][-1] == f"host replication {replication_user} all scram-sha-256"
    assert "md5" not in sh_calls[0][-1]


@pytest.mark.parametrize(
    "isolate",
    [pytest.param("database", id="database-isolation"), pytest.param("template", id="template-isolation")],
)
def test_provide_postgres_replication_service_lock_dir_and_tuning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    isolate: PostgresXdistIsolationLevel,
) -> None:
    """Verify ``provide_postgres_replication_service`` passes ``docker_service.temp_dir`` and tuning options."""
    monkeypatch.setattr(postgres_mod, "tcp_port_open", lambda *_a, **_kw: True)
    harness = _make_fake_replication_harness(tmp_path)
    captured_lock_dirs: list[Path | str | None] = []
    original_init = postgres_mod._initialize_postgres_container_database

    def _spy_init(*args: Any, **kwargs: Any) -> PostgresService:
        captured_lock_dirs.append(kwargs.get("lock_dir"))
        return original_init(*args, **kwargs)

    monkeypatch.setattr(postgres_mod, "_initialize_postgres_container_database", _spy_init)
    tpl = PostgresTemplateOptions(name="repl_tpl", setup="CREATE TABLE t (id int);")

    with provide_postgres_replication_service(
        harness.docker_service,
        xdist_postgres_isolate=isolate,
        template=tpl,
        env={"POSTGRES_USER": "custom_u", "POSTGRES_PASSWORD": "custom_pw", "PGAPPNAME": "repl-app"},
        shm_size="256m",
        mem_limit="1g",
        tmpfs={"/var/lib/postgresql/data": "size=64m"},
        init_sql="CREATE TABLE extra (id int);",
    ):
        pass

    assert captured_lock_dirs == [tmp_path]
    assert list(tmp_path.iterdir())
    primary_run, replica_run = harness.run_calls
    assert primary_run["shm_size"] == "256m"
    assert replica_run["shm_size"] == "256m"
    assert primary_run["mem_limit"] == "1g"
    assert replica_run["mem_limit"] == "1g"
    assert primary_run["tmpfs"] == {"/var/lib/postgresql/data": "size=64m"}
    assert replica_run["tmpfs"] == {"/var/lib/postgresql/data": "size=64m"}
    assert primary_run["env"]["POSTGRES_USER"] == "custom_u"
    assert primary_run["env"]["POSTGRES_PASSWORD"] == "custom_pw"
    assert primary_run["env"]["PGAPPNAME"] == "repl-app"
    assert replica_run["env"]["PGAPPNAME"] == "repl-app"


def test_postgres_logical_flavor_exports_and_defaults(tmp_path: Path) -> None:
    """Verify ``postgres_logical`` isolation and template fixtures are exported and return expected defaults."""
    expected_names = (
        "xdist_postgres_logical_isolation_level",
        "postgres_logical_template_name",
        "postgres_logical_template_setup",
        "postgres_logical_template_lock_dir",
        "postgres_logical_template_fingerprint_sources",
        "postgres_logical_template_options",
    )
    assert isinstance(postgres_mod.__all__, tuple)
    assert all(name in postgres_mod.__all__ for name in expected_names)
    assert unwrap_fixture(postgres_mod.xdist_postgres_logical_isolation_level)("template") == "template"
    assert unwrap_fixture(postgres_mod.postgres_logical_template_name)() is None
    assert unwrap_fixture(postgres_mod.postgres_logical_template_setup)() is None
    assert unwrap_fixture(postgres_mod.postgres_logical_template_lock_dir)() is None
    assert unwrap_fixture(postgres_mod.postgres_logical_template_fingerprint_sources)() is None
    base_opts = PostgresTemplateOptions(name="base_tpl", setup="SELECT 1;", lock_dir=tmp_path / "locks")
    merged = unwrap_fixture(postgres_mod.postgres_logical_template_options)(
        postgres_template_options=base_opts,
        postgres_logical_template_name=None,
        postgres_logical_template_setup=None,
        postgres_logical_template_lock_dir=None,
        postgres_logical_template_fingerprint_sources=None,
    )
    assert merged == base_opts


def test_postgres_any_service_deduplicated_registration(pytester: pytest.Pytester) -> None:
    """Verify loading Docker and embedded PostgreSQL plugins exposes one shared ``postgres_any_service`` fixture."""
    pytester.makepyfile("""
    from pytest_databases import _service as service_mod
    from pytest_databases.docker import postgres as docker_pg
    from pytest_databases.embedded import postgres as embedded_pg

    pytest_plugins = [
        "pytest_databases.docker.postgres",
        "pytest_databases.embedded.postgres",
    ]

    def test_single_registration(request) -> None:
        defs = request._fixturemanager.getfixturedefs("postgres_any_service", request.node)
        assert defs is not None
        assert len(defs) == 1
        assert defs[0].func.__module__ == service_mod.__name__
        assert defs[0].func.__name__ == "postgres_any_service"
        assert not hasattr(docker_pg, "postgres_any_service")
        assert not hasattr(embedded_pg, "postgres_any_service")
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


def test_postgres_init_sql_and_flavor_tuning_fixtures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``postgres_init_sql`` and flavor ``*_command`` / ``*_shm_size`` fixtures fall back cleanly."""
    assert unwrap_fixture(postgres_mod.postgres_init_sql)() is None

    for env_var in (
        "PGVECTOR_COMMAND",
        "PGVECTOR_SHM_SIZE",
        "PARADEDB_COMMAND",
        "PARADEDB_SHM_SIZE",
        "POSTGRES_LOGICAL_COMMAND",
        "POSTGRES_LOGICAL_SHM_SIZE",
    ):
        monkeypatch.delenv(env_var, raising=False)

    assert unwrap_fixture(postgres_mod.pgvector_command)(["postgres", "-c", "work_mem=32MB"]) == [
        "postgres",
        "-c",
        "work_mem=32MB",
    ]
    assert unwrap_fixture(postgres_mod.pgvector_shm_size)("256m") == "256m"
    assert unwrap_fixture(postgres_mod.paradedb_command)(["postgres"]) == ["postgres"]
    assert unwrap_fixture(postgres_mod.paradedb_shm_size)("512m") == "512m"
    assert unwrap_fixture(postgres_mod.postgres_logical_command)(["postgres"]) == ["postgres"]
    assert unwrap_fixture(postgres_mod.postgres_logical_shm_size)("128m") == "128m"

    monkeypatch.setenv("PGVECTOR_COMMAND", "postgres -c hnsw.ef_search=100")
    monkeypatch.setenv("PGVECTOR_SHM_SIZE", "1g")
    assert unwrap_fixture(postgres_mod.pgvector_command)(["postgres"]) == ["postgres", "-c", "hnsw.ef_search=100"]
    assert unwrap_fixture(postgres_mod.pgvector_shm_size)("256m") == "1g"

    monkeypatch.setattr(postgres_mod, "_provide_postgres_container", MagicMock())
    monkeypatch.setattr(
        postgres_mod,
        "_merge_init_sql",
        postgres_mod._merge_init_sql,
    )
    assert postgres_mod._merge_init_sql(postgres_mod.PGVECTOR_INIT_SQL, "CREATE TABLE t (id int);") == (
        *postgres_mod.PGVECTOR_INIT_SQL,
        "CREATE TABLE t (id int);",
    )

    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=5432,
        container=MagicMock(),
    )
    monkeypatch.setattr(postgres_mod, "create_worker_database", MagicMock())
    monkeypatch.setattr(postgres_mod, "_apply_container_init_sql", MagicMock())

    with (
        patch.object(postgres_mod, "_provide_postgres_container") as provide_container,
        postgres_mod.provide_postgres_logical_service(
            mock_docker,
            command=["postgres", "-c", "log_statement=all"],
            init_sql="CREATE TABLE log_tbl (id int);",
        ),
    ):
        provide_container.assert_called_once()
        cmd = provide_container.call_args.kwargs["command"]
        assert cmd == [
            "postgres",
            "-c",
            "log_statement=all",
            "-c",
            "wal_level=logical",
            "-c",
            "max_replication_slots=8",
            "-c",
            "max_wal_senders=8",
        ]
        assert provide_container.call_args.kwargs["init_sql"] == "CREATE TABLE log_tbl (id int);"


@pytest.mark.parametrize(
    ("exit_code", "output", "expected_payload"),
    [
        pytest.param(
            0,
            (b"1\n", b"NOTICE:  ParadeDB is enabled in this database\n"),
            b"1\n",
            id="success-drops-stderr-notice",
        ),
        pytest.param(
            1,
            (b"", b"ERROR:  relation does not exist\n"),
            b"ERROR:  relation does not exist\n",
            id="failure-prefers-stderr",
        ),
    ],
)
def test_exec_psql_tuples_only_demuxes_stderr_notices(
    exit_code: int,
    output: tuple[bytes, bytes],
    expected_payload: bytes,
) -> None:
    """Verify ``exec_psql(..., tuples_only=True)`` drops stderr banners on success and returns stderr on error."""
    container = MagicMock()
    container.exec_run.return_value = SimpleNamespace(exit_code=exit_code, output=output)

    code, payload = postgres_mod.exec_psql(
        container,
        user="postgres",
        password="pw",
        database="postgres",
        sql="SELECT 1",
        tuples_only=True,
    )

    assert (code, payload) == (exit_code, expected_payload)
    assert container.exec_run.call_args.kwargs["demux"] is True
