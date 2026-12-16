"""Tests for MongoDB container service fixtures."""

from __future__ import annotations

import tempfile
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest
from docker.errors import APIError

from pytest_databases.docker import mongodb as mongodb_mod
from pytest_databases.docker.mongodb import (
    MongoDBService,
    exec_mongosh,
    mongodb_connection,
    mongodb_database,
    provide_mongodb_service,
)
from pytest_databases.types import ServiceContainer
from tests.conftest import assert_plugin_imports_without, run_recording_deprecations, unwrap_fixture

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_databases.types import XdistIsolationLevel


def test_plugin_imports_without_pymongo(pytester: pytest.Pytester) -> None:
    """Verify mongodb plugin imports cleanly without pymongo installed."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.mongodb",
        ("pymongo",),
        expected_attrs=("MongoDBService", "provide_mongodb_service", "mongodb_service"),
    )


@pytest.mark.parametrize(
    ("fixture_def", "fixture_name", "expects_database"),
    [
        (mongodb_connection, "mongodb_connection", False),
        (mongodb_database, "mongodb_database", True),
    ],
)
def test_mongodb_deprecated_fixtures_warn_once_and_close_client(
    fixture_def: object,
    fixture_name: str,
    expects_database: bool,
) -> None:
    """Verify each deprecated MongoDB fixture warns once, opens its own client, and closes it."""
    mock_pymongo = MagicMock()
    mock_client = MagicMock()
    mock_db = MagicMock()
    mock_client.__getitem__.return_value = mock_db
    mock_pymongo.MongoClient.return_value = mock_client
    service = MongoDBService(
        host="127.0.0.1",
        port=27017,
        container=MagicMock(),
        username="mongo_user",
        password="mongo_password",
        database="pytest_db",
    )

    with (
        patch("importlib.import_module", return_value=mock_pymongo) as mock_import,
        pytest.warns(DeprecationWarning, match=fixture_name) as record,
    ):
        fixture_gen = unwrap_fixture(fixture_def)(service)
        assert next(fixture_gen) is (mock_db if expects_database else mock_client)
        with pytest.raises(StopIteration):
            next(fixture_gen)

    assert len(record) == 1
    assert record[0].filename == __file__
    mock_import.assert_called_once_with("pymongo")
    mock_pymongo.MongoClient.assert_called_once_with(
        host="127.0.0.1",
        port=27017,
        username="mongo_user",
        password="mongo_password",
    )
    mock_client.close.assert_called_once_with()
    if expects_database:
        mock_client.__getitem__.assert_called_once_with("pytest_db")


@pytest.mark.parametrize("fixture_name", ["mongodb_connection", "mongodb_database"])
def test_deprecated_v019_fixtures_emit_exactly_one_warning(
    pytester: pytest.Pytester,
    fixture_name: str,
) -> None:
    """Verify requesting a deprecated MongoDB v0.19.0 fixture records exactly one DeprecationWarning naming it."""
    recorded = run_recording_deprecations(
        pytester,
        f"""
import sys
from unittest.mock import MagicMock

import pytest

from pytest_databases.docker.mongodb import MongoDBService

pytest_plugins = ["pytest_databases.docker.mongodb"]

@pytest.fixture(scope="session")
def mongodb_service():
    with pytest.MonkeyPatch.context() as mp:
        mp.setitem(sys.modules, "pymongo", MagicMock())
        yield MongoDBService(
            container=MagicMock(), host="127.0.0.1", port=27017, username="u", password="p", database="d"
        )

def test_fixture({fixture_name}):
    assert {fixture_name} is not None
""",
    )

    assert len(recorded) == 1, recorded
    assert f"'{fixture_name}'" in recorded[0]
    assert "v1.0.0" in recorded[0]


@pytest.fixture(scope="module")
def mongodb_test_helpers() -> str:
    """Return shared mongosh test helper code.

    Returns:
        Helper Python source code string.
    """
    return """
    def run_mongosh(service, eval_script, database=None):
        cmd = [
            "mongosh",
            "--quiet",
            "--host",
            "localhost",
            "--port",
            "27017",
            "-u",
            service.username,
            "-p",
            service.password,
            "--authenticationDatabase",
            "admin",
        ]
        if database is not None:
            cmd.append(database)
        cmd.extend(["--eval", eval_script])
        result = service.container.exec_run(cmd)
        assert result.exit_code == 0, result.output.decode(errors="replace")
        return [line.strip() for line in result.output.decode().splitlines() if line.strip()]
    """


def test_service_fixture(pytester: pytest.Pytester, mongodb_test_helpers: str) -> None:
    """Verify mongodb_service starts and executes commands via mongosh."""
    pytester.makepyfile(f"""
    pytest_plugins = ["pytest_databases.docker.mongodb"]

    {mongodb_test_helpers}

    def test(mongodb_service):
        output = run_mongosh(mongodb_service, "print(db.adminCommand('ping').ok)")
        assert output[-1] == "1"

        insert_script = (
            "db.getSiblingDB('" + mongodb_service.database + "').test_collection.insertOne({{a: 1}}); "
            "printjson(db.getSiblingDB('" + mongodb_service.database + "').test_collection.findOne({{a: 1}}))"
        )
        result = run_mongosh(mongodb_service, insert_script)
        joined = "".join(result)
        assert "a: 1" in joined
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_xdist_isolate_database(pytester: pytest.Pytester, mongodb_test_helpers: str) -> None:
    """Verify mongodb_service isolates databases per pytest-xdist worker."""
    pytester.makepyfile(f"""
    pytest_plugins = ["pytest_databases.docker.mongodb"]

    {mongodb_test_helpers}

    def test_1(mongodb_service):
        run_mongosh(
            mongodb_service,
            "db.test_collection.insertOne({{key: 'value1'}})",
            database=mongodb_service.database,
        )
        result = run_mongosh(
            mongodb_service,
            "printjson(db.test_collection.findOne({{key: 'value1'}}))",
            database=mongodb_service.database,
        )
        joined = "".join(result)
        assert "value1" in joined

    def test_2(mongodb_service):
        run_mongosh(
            mongodb_service,
            "db.test_collection.insertOne({{key: 'value2'}})",
            database=mongodb_service.database,
        )
        result = run_mongosh(
            mongodb_service,
            "printjson(db.test_collection.findOne({{key: 'value2'}}))",
            database=mongodb_service.database,
        )
        joined = "".join(result)
        assert "value2" in joined
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "-vv")
    result.assert_outcomes(passed=2)


def test_xdist_isolate_server(pytester: pytest.Pytester, mongodb_test_helpers: str) -> None:
    """Verify mongodb_service isolates server containers per pytest-xdist worker."""
    pytester.makepyfile(f"""
    import pytest

    pytest_plugins = ["pytest_databases.docker.mongodb"]

    @pytest.fixture(scope="session")
    def xdist_mongodb_isolation_level():
        return "server"

    {mongodb_test_helpers}

    def test_1(mongodb_service):
        run_mongosh(
            mongodb_service,
            "db.collection_one.insertOne({{key: 'server1'}})",
            database=mongodb_service.database,
        )
        result = run_mongosh(
            mongodb_service,
            "print(db.collection_one.countDocuments({{}}))",
            database=mongodb_service.database,
        )
        assert result[-1] == "1"

    def test_2(mongodb_service):
        run_mongosh(
            mongodb_service,
            "db.collection_two.insertOne({{key: 'server2'}})",
            database=mongodb_service.database,
        )
        result = run_mongosh(
            mongodb_service,
            "print(db.collection_two.countDocuments({{}}))",
            database=mongodb_service.database,
        )
        assert result[-1] == "1"
    """)

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "-vv")
    result.assert_outcomes(passed=2)


@pytest.mark.parametrize(
    ("worker_num", "isolation_level", "expected_name", "expected_db"),
    [
        (None, "database", "mongodb", "pytest_db"),
        (1, "database", "mongodb", "pytest_db_1"),
        (2, "server", "mongodb_2", "pytest_db"),
    ],
)
def test_provide_mongodb_service_and_exec_mongosh(
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int | None,
    isolation_level: XdistIsolationLevel,
    expected_name: str,
    expected_db: str,
) -> None:
    """Verify provide_mongodb_service xdist modes, readiness check, and exec_mongosh error handling."""
    monkeypatch.setattr("pytest_databases.docker.mongodb.get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr(mongodb_mod, "tcp_port_open", lambda *_args, **_kwargs: True)
    mock_docker = MagicMock()
    mock_container = MagicMock()
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"1\n")
    svc_container = ServiceContainer(host="127.0.0.1", port=27017, container=mock_container)
    mock_docker.run.return_value.__enter__.return_value = svc_container

    with provide_mongodb_service(
        docker_service=mock_docker,
        image="mongo:latest",
        name="mongodb",
        isolation_level=isolation_level,
    ) as service:
        assert service.database == expected_db

    check = mock_docker.run.call_args.kwargs["check"]
    assert mock_docker.run.call_args.kwargs["name"] == expected_name
    assert check(svc_container) is True
    monkeypatch.setattr(mongodb_mod, "tcp_port_open", lambda *_args, **_kwargs: False)
    assert check(svc_container) is False

    code, _ = exec_mongosh(mock_container, "db.runCommand({ping: 1})", user="u", password="p", database="mydb")
    assert code == 0
    unauth_code, _ = exec_mongosh(mock_container, "db.runCommand({ping: 1})", database="mydb")
    assert unauth_code == 0
    unauth_args = mock_container.exec_run.call_args.args[0]
    assert "-u" not in unauth_args and "--authenticationDatabase" not in unauth_args

    with pytest.raises(ValueError, match="both 'user' and 'password'"):
        exec_mongosh(mock_container, "db.runCommand({ping: 1})", user="u")

    mock_container.exec_run.side_effect = APIError("boom")
    code_err, out_err = exec_mongosh(mock_container, "db.runCommand({ping: 1})", user="u", password="p")
    assert code_err == -1
    assert b"boom" in out_err


def test_mongodb_all_fixtures_inprocess(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise all MongoDB session fixtures in-process with a mocked provide_mongodb_service."""
    for env_var in (
        "MONGODB_IMAGE",
        "MONGODB_USER",
        "MONGODB_PASSWORD",
        "MONGODB_DATABASE",
        "MONGODB_PORT",
        "MONGODB_REPLICA_SET",
        "MONGODB_STARTUP_TIMEOUT",
        "MONGODB_SHM_SIZE",
        "MONGODB_MEM_LIMIT",
        "MONGODB_COMMAND",
        "MONGODB_PLATFORM",
    ):
        monkeypatch.delenv(env_var, raising=False)
    pytester.makepyfile("""
    from contextlib import contextmanager
    from unittest.mock import MagicMock, patch
    import pytest
    from pytest_databases.docker import mongodb as mongo_mod
    from pytest_databases.docker.mongodb import MongoDBService

    pytest_plugins = ["pytest_databases.docker.mongodb"]

    @pytest.fixture(scope="session")
    def docker_service():
        return MagicMock()

    def test_all(request):
        captured_kwargs = {}

        @contextmanager
        def _fake_provide(*args, **kwargs):
            captured_kwargs.update(kwargs)
            yield MongoDBService(
                host="127.0.0.1",
                port=27017,
                container=MagicMock(),
                username="u",
                password="p",
                database="default_db",
            )

        nullable_defaults = {
            "mongodb_port",
            "mongodb_replica_set",
            "mongodb_shm_size",
            "mongodb_mem_limit",
            "mongodb_tmpfs",
            "mongodb_env",
            "mongodb_command",
            "mongodb_platform",
        }
        skip_exports = {
            "MongoDBService",
            "exec_mongosh",
            "mongodb_connection",
            "mongodb_database",
            "provide_mongodb_service",
        }
        with patch.object(mongo_mod, "provide_mongodb_service", _fake_provide):
            for name in mongo_mod.__all__:
                if name.isupper() or name in skip_exports:
                    continue
                value = request.getfixturevalue(name)
                if name in nullable_defaults:
                    assert value is None
                elif name == "mongodb_startup_timeout":
                    assert value == 120
                else:
                    assert value is not None
            assert captured_kwargs["timeout"] == 120
            assert captured_kwargs["shm_size"] is None
            assert captured_kwargs["mem_limit"] is None
            assert captured_kwargs["tmpfs"] is None
            assert captured_kwargs["env"] is None
            assert captured_kwargs["command"] is None
            assert captured_kwargs["platform"] is None
    """)
    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases")
    result.assert_outcomes(passed=1)


@pytest.mark.parametrize(
    ("host", "username", "password", "database", "replica_set", "expected_uri"),
    [
        (
            "127.0.0.1",
            "admin@org",
            "p:a/s#s",
            "app_db",
            None,
            "mongodb://admin%40org:p%3Aa%2Fs%23s@127.0.0.1:27017/app_db?authSource=admin",
        ),
        (
            "127.0.0.1",
            None,
            None,
            "open_db",
            None,
            "mongodb://127.0.0.1:27017/open_db",
        ),
        (
            "::1",
            "mongo_user",
            "mongo_password",
            "rs_db",
            "rs0",
            "mongodb://mongo_user:mongo_password@[::1]:27017/rs_db?authSource=admin&replicaSet=rs0&directConnection=true",
        ),
    ],
)
def test_mongodb_service_uri_formatting(
    host: str,
    username: str | None,
    password: str | None,
    database: str,
    replica_set: str | None,
    expected_uri: str,
) -> None:
    """Verify MongoDBService.uri encodes credentials, IPv6 brackets, unauthenticated mode, and replicaSet params."""
    svc = MongoDBService(
        host=host,
        port=27017,
        container=MagicMock(),
        username=username,
        password=password,
        database=database,
        replica_set=replica_set,
    )
    assert svc.uri == expected_uri


@pytest.mark.parametrize("authenticated", [True, False])
def test_provide_mongodb_service_replica_set_keyfile_init_js_and_profiling(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    authenticated: bool,
) -> None:
    """Verify replica_set + keyfile bootstrap, custom flags, init_js once-per-db, and set_profiling_level."""
    monkeypatch.setattr(mongodb_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mongodb_mod, "tcp_port_open", lambda *_args, **_kwargs: True)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    evals: list[list[str]] = []
    mock_container = MagicMock()
    mock_container.id = f"mongocid_{authenticated}"

    def _exec(cmd: list[str]) -> MagicMock:
        evals.append(cmd)
        script = cmd[-1]
        if "isWritablePrimary" in script:
            return MagicMock(exit_code=0, output=b"true\n")
        return MagicMock(exit_code=0, output=b"ok\n1\n")

    mock_container.exec_run.side_effect = _exec
    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=37017,
        container=mock_container,
    )

    js_file = tmp_path / "seed.js"
    js_file.write_text("db.metrics.insertOne({seeded: true});", encoding="utf-8")

    with provide_mongodb_service(
        docker_service=mock_docker,
        image="mongo:7",
        name="mongodb",
        isolation_level="database",
        username="admin_u" if authenticated else None,
        password="secret" if authenticated else "ignored",
        database="analytics",
        host_port=37017,
        replica_set="rs0",
        command=["--oplogSize", "64"],
        env={"CUSTOM_MONGO_ENV": "1"},
        init_js=[js_file, "db.metrics.createIndex({seeded: 1});"],
        profiling_level=2,
        slow_ms=25,
    ) as svc:
        assert svc.replica_set == "rs0"
        assert svc.port == 37017
        assert ("replicaSet=rs0&directConnection=true" in svc.uri) is True
        assert (svc.username is not None) is authenticated

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["host_port"] == 37017
    assert run_kwargs["env"]["CUSTOM_MONGO_ENV"] == "1"
    if authenticated:
        assert run_kwargs["entrypoint"] == ["/bin/sh", "-c"]
        assert "--keyFile /data/configdb/ptdb-keyfile" in run_kwargs["command"][0]
        assert "--replSet rs0" in run_kwargs["command"][0]
        assert "--oplogSize 64" in run_kwargs["command"][0]
        assert "PTDB_MONGO_KEYFILE_SECRET" in run_kwargs["env"]
    else:
        assert run_kwargs.get("entrypoint") is None
        assert run_kwargs["command"] == ["mongod", "--replSet", "rs0", "--bind_ip_all", "--oplogSize", "64"]
        assert "MONGO_INITDB_ROOT_USERNAME" not in run_kwargs["env"]

    joined_scripts = "\n".join(cmd[-1] for cmd in evals)
    assert 'rs.initiate({"_id": "rs0", "members": [{"_id": 0, "host": "localhost:27017"}]})' in joined_scripts
    assert "db.metrics.insertOne({seeded: true});" in joined_scripts
    assert "db.setProfilingLevel(2, { slowms: 25 })" in joined_scripts


@pytest.mark.parametrize(
    ("kwargs", "pattern"),
    [
        ({"username": ""}, "non-empty or None"),
        ({"username": "u", "password": None}, "password must not be None"),
        ({"replica_set": "bad space;rm"}, "Invalid MongoDB replica_set"),
        ({"database": ""}, "database name must be non-empty"),
    ],
)
def test_provide_mongodb_service_validation_errors(kwargs: dict[str, Any], pattern: str) -> None:
    """Verify provide_mongodb_service rejects invalid credential, database, and replica_set inputs."""
    mock_docker = MagicMock()
    with (
        pytest.raises(ValueError, match=pattern),
        provide_mongodb_service(mock_docker, "mongo:latest", "mongodb", "database", **kwargs),
    ):
        pass
    mock_docker.run.assert_not_called()


@pytest.mark.parametrize(
    ("level", "slow_ms", "pattern"),
    [
        (3, None, "must be 0, 1, or 2"),
        (True, None, "must be 0, 1, or 2"),
        (1, -5, "slow_ms must be >= 0"),
    ],
)
def test_mongodb_set_profiling_level_validation(level: Any, slow_ms: int | None, pattern: str) -> None:
    """Verify MongoDBService.set_profiling_level rejects invalid levels and negative slow_ms values."""
    svc = MongoDBService(host="127.0.0.1", port=27017, container=MagicMock())
    with pytest.raises(ValueError, match=pattern):
        svc.set_profiling_level(level, slow_ms=slow_ms)


@pytest.mark.parametrize("as_str", [False, True])
def test_mongodb_propagates_session_lock_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    as_str: bool,
) -> None:
    """Verify provide_mongodb_service places replica-set locks and init_js markers inside docker_service.temp_dir."""
    monkeypatch.setattr(mongodb_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mongodb_mod, "tcp_port_open", lambda *_args, **_kwargs: True)

    session_dir = tmp_path / ("str_dir" if as_str else "path_dir")
    evals: list[list[str]] = []
    mock_container = MagicMock()
    mock_container.id = "mongolockcid01"

    def _exec(cmd: list[str]) -> MagicMock:
        evals.append(cmd)
        script = cmd[-1]
        if "isWritablePrimary" in script:
            return MagicMock(exit_code=0, output=b"true\n")
        return MagicMock(exit_code=0, output=b"ok\n1\n")

    mock_container.exec_run.side_effect = _exec
    mock_docker = MagicMock()
    mock_docker.temp_dir = str(session_dir) if as_str else session_dir
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=27017,
        container=mock_container,
    )

    init_js = "db.t.insertOne({a: 1});"
    for _ in range(2):
        with provide_mongodb_service(
            docker_service=mock_docker,
            image="mongo:7",
            name="mongodb",
            isolation_level="database",
            replica_set="rs0",
            init_js=init_js,
        ):
            pass

    rs_lock = session_dir / "pytest-databases-mongo-rs-mongolockcid.lock"
    done_markers = list(session_dir.glob("pytest-databases-init-*.done"))
    assert rs_lock.exists()
    assert len(done_markers) == 1
    assert sum(init_js in cmd[-1] for cmd in evals) == 1


@pytest.mark.parametrize(
    ("env_var", "raw_value", "fixture_name", "expected"),
    [
        pytest.param("MONGODB_STARTUP_TIMEOUT", None, "mongodb_startup_timeout", 120, id="timeout-unset"),
        pytest.param("MONGODB_STARTUP_TIMEOUT", "   ", "mongodb_startup_timeout", 120, id="timeout-blank"),
        pytest.param("MONGODB_STARTUP_TIMEOUT", "90", "mongodb_startup_timeout", 90, id="timeout-valid"),
        pytest.param("MONGODB_STARTUP_TIMEOUT", "0", "mongodb_startup_timeout", ValueError, id="timeout-zero"),
        pytest.param("MONGODB_STARTUP_TIMEOUT", "-5", "mongodb_startup_timeout", ValueError, id="timeout-negative"),
        pytest.param("MONGODB_STARTUP_TIMEOUT", "abc", "mongodb_startup_timeout", ValueError, id="timeout-non-int"),
        pytest.param("MONGODB_SHM_SIZE", None, "mongodb_shm_size", None, id="shm-unset"),
        pytest.param("MONGODB_SHM_SIZE", "   ", "mongodb_shm_size", None, id="shm-blank"),
        pytest.param("MONGODB_SHM_SIZE", " 256m ", "mongodb_shm_size", "256m", id="shm-set"),
        pytest.param("MONGODB_MEM_LIMIT", None, "mongodb_mem_limit", None, id="mem-unset"),
        pytest.param("MONGODB_MEM_LIMIT", "   ", "mongodb_mem_limit", None, id="mem-blank"),
        pytest.param("MONGODB_MEM_LIMIT", " 1g ", "mongodb_mem_limit", "1g", id="mem-set"),
        pytest.param("MONGODB_COMMAND", None, "mongodb_command", None, id="command-unset"),
        pytest.param("MONGODB_COMMAND", "   ", "mongodb_command", None, id="command-blank"),
        pytest.param(
            "MONGODB_COMMAND",
            "--wiredTigerCacheSizeGB 0.5",
            "mongodb_command",
            ["--wiredTigerCacheSizeGB", "0.5"],
            id="command-parsed",
        ),
        pytest.param("MONGODB_PLATFORM", None, "mongodb_platform", None, id="platform-unset"),
        pytest.param("MONGODB_PLATFORM", "   ", "mongodb_platform", None, id="platform-blank"),
        pytest.param("MONGODB_PLATFORM", " linux/arm64 ", "mongodb_platform", "linux/arm64", id="platform-set"),
    ],
)
def test_mongodb_tuning_fixtures_and_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    raw_value: str | None,
    fixture_name: str,
    expected: object,
) -> None:
    """Verify MongoDB tuning fixtures parse env overrides and forward normalized options to DockerService.run."""
    if raw_value is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, raw_value)
    fixture_fn = unwrap_fixture(getattr(mongodb_mod, fixture_name))
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            fixture_fn()
        return
    assert fixture_fn() == expected
    assert unwrap_fixture(mongodb_mod.mongodb_tmpfs)() is None
    assert unwrap_fixture(mongodb_mod.mongodb_env)() is None

    monkeypatch.setattr(mongodb_mod, "get_xdist_worker_num", lambda: None)
    monkeypatch.setattr(mongodb_mod, "tcp_port_open", lambda *_args, **_kwargs: True)
    mock_container = MagicMock()
    mock_container.id = "mongotuning01"
    mock_container.exec_run.return_value = MagicMock(exit_code=0, output=b"true\n")
    mock_docker = MagicMock()
    mock_docker.run.return_value.__enter__.return_value = ServiceContainer(
        host="127.0.0.1",
        port=27018,
        container=mock_container,
    )

    service_gen: Any = unwrap_fixture(mongodb_mod.mongodb_service)(
        mock_docker,
        "database",
        "mongo:7",
        None,
        None,
        "app_db",
        27018,
        "rs0",
        95,
        "512m",
        "1g",
        {"/data/db": "size=256m"},
        MappingProxyType({"MONGO_LOG_LEVEL": "debug"}),
        ("mongod", "--oplogSize", "32"),
        "linux/arm64",
    )
    svc = next(service_gen)
    assert svc.port == 27018
    assert svc.replica_set == "rs0"
    with pytest.raises(StopIteration):
        next(service_gen)

    run_kwargs = mock_docker.run.call_args.kwargs
    assert run_kwargs["host_port"] == 27018
    assert run_kwargs["timeout"] == 95
    assert run_kwargs["shm_size"] == "512m"
    assert run_kwargs["mem_limit"] == "1g"
    assert run_kwargs["tmpfs"] == {"/data/db": "size=256m"}
    assert run_kwargs["platform"] == "linux/arm64"
    assert run_kwargs["command"] == ["mongod", "--replSet", "rs0", "--bind_ip_all", "--oplogSize", "32"]
    assert isinstance(run_kwargs["env"], dict)
    assert run_kwargs["env"] == {"MONGO_LOG_LEVEL": "debug"}

    with provide_mongodb_service(
        docker_service=mock_docker,
        image="mongo:7",
        name="mongodb",
        isolation_level="database",
        command=("--quiet", "--oplogSize", "16"),
        env=MappingProxyType({"EXTRA_VAR": "1"}),
    ):
        pass
    plain_kwargs = mock_docker.run.call_args.kwargs
    assert plain_kwargs["command"] == ["mongod", "--quiet", "--oplogSize", "16"]
    assert isinstance(plain_kwargs["env"], dict)
    assert plain_kwargs["env"]["EXTRA_VAR"] == "1"


@pytest.mark.parametrize("bad_timeout", [0, -10, True])
def test_provide_mongodb_service_rejects_invalid_timeout(bad_timeout: Any) -> None:
    """Verify provide_mongodb_service rejects non-positive or boolean startup timeouts."""
    mock_docker = MagicMock()
    with (
        pytest.raises(ValueError, match="timeout must be a positive integer"),
        provide_mongodb_service(mock_docker, "mongo:latest", "mongodb", "database", timeout=bad_timeout),
    ):
        pass
    mock_docker.run.assert_not_called()
