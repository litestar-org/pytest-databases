"""Tests for the embedded DuckDB service."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from pytest_databases.embedded.duckdb import (
    DuckDBService,
    duckdb_function_service,
    duckdb_service,
    provide_duckdb_service,
)
from tests.conftest import unwrap_fixture

requires_duckdb = pytest.mark.skipif(importlib.util.find_spec("duckdb") is None, reason="duckdb is not installed")


def test_plugin_imports_without_duckdb(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``pytest_databases.embedded.duckdb`` imports and its fixtures run when ``duckdb`` is absent."""
    for var in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_TESTRUNUID", "PYTEST_XDIST_WORKER_COUNT"):
        monkeypatch.delenv(var, raising=False)
    pytester.makepyfile("""
import builtins
import sys

import pytest

original_import = builtins.__import__

def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name == "duckdb" or name.startswith("duckdb."):
        raise ModuleNotFoundError(name)
    return original_import(name, globals, locals, fromlist, level)

builtins.__import__ = blocked_import
assert "pytest_databases.embedded.duckdb" not in sys.modules

pytest_plugins = ["pytest_databases.embedded.duckdb"]

def test_fixtures(duckdb_service, duckdb_function_service) -> None:
    with pytest.raises(ModuleNotFoundError):
        import duckdb
    assert duckdb_service.db_path.name == "pytest_databases.duckdb"
    assert duckdb_function_service.db_path.parent.is_dir()
""")

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_duckdb_service_dsn(tmp_path: Path) -> None:
    """Verify ``dsn`` is the database path as a plain string."""
    service = DuckDBService(db_path=tmp_path / "app.duckdb")

    assert service.dsn == str(tmp_path / "app.duckdb")


def test_duckdb_service_is_frozen(tmp_path: Path) -> None:
    """Verify session-scoped ``DuckDBService`` instances reject attribute reassignment."""
    service = DuckDBService(db_path=tmp_path / "app.duckdb")

    with pytest.raises(dataclasses.FrozenInstanceError):
        cast("Any", service).db_path = tmp_path / "other.duckdb"


def test_provide_duckdb_service_creates_owned_directory_without_database_file(tmp_path: Path) -> None:
    """Verify the service points into a new directory under ``directory`` and leaves the file to the first connect."""
    with provide_duckdb_service(tmp_path) as service:
        assert service.db_path.name == "pytest_databases.duckdb"
        assert service.db_path.parent.parent == tmp_path
        assert service.db_path.parent.name.startswith("pytest_databases_duckdb_")
        assert service.db_path.parent.is_dir()
        assert not service.db_path.exists()

    assert not service.db_path.parent.exists()


def test_provide_duckdb_service_defaults_to_system_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ``directory=None`` places the owned directory in the system temporary directory."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    with provide_duckdb_service(name="custom") as service:
        assert service.db_path.parent.parent == tmp_path
        assert service.db_path.name == "custom.duckdb"

    assert list(tmp_path.iterdir()) == []


def test_provide_duckdb_service_relative_directory_survives_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify a relative ``directory`` is made absolute, so a ``chdir`` inside the context cannot redirect cleanup.

    Only Python 3.11 needs this: its ``tempfile.mkdtemp`` returns a relative path for a relative ``dir``, while
    Python 3.12 and later always return an absolute one, so this test passes there even without the fix.
    """
    parent = tmp_path / "parent"
    parent.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(tmp_path)

    with provide_duckdb_service("parent") as service:
        owned_dir = service.db_path.parent
        service.db_path.write_bytes(b"data")
        monkeypatch.chdir(elsewhere)
        same_named = elsewhere / "parent" / owned_dir.name
        same_named.mkdir(parents=True)
        (same_named / "keep.txt").write_text("keep", encoding="utf-8")

    assert service.db_path.is_absolute()
    assert owned_dir.parent == parent
    assert list(parent.iterdir()) == []
    assert (same_named / "keep.txt").read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("fixture", [duckdb_service, duckdb_function_service], ids=["session", "function"])
@pytest.mark.parametrize(
    ("worker_id", "expected_name"),
    [
        pytest.param("gw3", "pytest_databases_3.duckdb", id="xdist-worker"),
        pytest.param(None, "pytest_databases.duckdb", id="no-xdist"),
    ],
)
def test_duckdb_fixtures_name_file_per_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fixture: Any,
    worker_id: str | None,
    expected_name: str,
) -> None:
    """Verify both fixtures name the file after the xdist worker, place it under basetemp, and clean up."""
    if worker_id is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker_id)
    fake_tpf = MagicMock()
    fake_tpf.getbasetemp.return_value = tmp_path

    gen = unwrap_fixture(fixture)(fake_tpf)
    service = next(gen)

    assert service.db_path.name == expected_name
    assert service.db_path.parent.parent == tmp_path
    with pytest.raises(StopIteration):
        next(gen)
    assert list(tmp_path.iterdir()) == []


def test_provide_duckdb_service_removes_sidecar_files(tmp_path: Path) -> None:
    """Verify exit removes the owned directory together with the ``.wal`` file and the ``.tmp`` spill directory."""
    with provide_duckdb_service(tmp_path) as service:
        owned_dir = service.db_path.parent
        service.db_path.write_bytes(b"data")
        Path(f"{service.db_path}.wal").write_bytes(b"data")
        spill_dir = Path(f"{service.db_path}.tmp")
        spill_dir.mkdir()
        (spill_dir / "duckdb_temp_storage_DEFAULT-0.tmp").write_bytes(b"data")
        assert len(list(owned_dir.iterdir())) == 3

    assert not owned_dir.exists()
    assert list(tmp_path.iterdir()) == []


def test_provide_duckdb_service_leaves_files_outside_owned_directory(tmp_path: Path) -> None:
    """Verify cleanup never touches files in ``directory`` itself, even ones with the same name as the database."""
    outside = [tmp_path / name for name in ("pytest_databases.duckdb", "pytest_databases.duckdb.wal", "other.txt")]
    for path in outside:
        path.write_text("keep", encoding="utf-8")

    with provide_duckdb_service(tmp_path) as service:
        service.db_path.write_bytes(b"data")

    assert sorted(tmp_path.iterdir()) == sorted(outside)
    assert all(path.read_text(encoding="utf-8") == "keep" for path in outside)


def test_provide_duckdb_service_keep_leaves_directory(tmp_path: Path) -> None:
    """Verify ``cleanup_mode="keep"`` leaves the owned directory and database file for inspection."""
    with provide_duckdb_service(tmp_path, cleanup_mode="keep") as service:
        service.db_path.write_bytes(b"data")
        Path(f"{service.db_path}.wal").write_bytes(b"data")

    assert service.db_path.read_bytes() == b"data"
    assert Path(f"{service.db_path}.wal").exists()


def test_provide_duckdb_service_cleans_up_when_body_raises(tmp_path: Path) -> None:
    """Verify the owned directory is removed when the context exits through an exception."""
    with pytest.raises(RuntimeError, match="boom"), provide_duckdb_service(tmp_path) as service:
        service.db_path.write_bytes(b"data")
        msg = "boom"
        raise RuntimeError(msg)

    assert not service.db_path.parent.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", ["", ".", "..", "nested/app", "../app", "app/", "/abs/app"])
def test_provide_duckdb_service_rejects_names_with_directory_parts(tmp_path: Path, name: str) -> None:
    """Verify ``name`` must be a bare file name and that nothing is created when it is not."""
    with pytest.raises(ValueError, match="bare file name"), provide_duckdb_service(tmp_path, name=name):
        pass

    assert list(tmp_path.iterdir()) == []


DUCKDB_LIVE_TESTS = """
import json
import os
import uuid
from pathlib import Path

import duckdb
import pytest
from pytest_databases.embedded.duckdb import DuckDBService

pytest_plugins = ["pytest_databases.embedded.duckdb"]

RECORDS = Path({records!r})
SESSION_ROWS = []

@pytest.fixture(scope="session")
def held_connection(duckdb_service: DuckDBService):
    # Holds this worker's session file open for the whole session: another process opening it could not lock it.
    with duckdb.connect(duckdb_service.dsn) as connection:
        yield connection

def _expected_name() -> str:
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    return "pytest_databases.duckdb" if worker is None else f"pytest_databases_{{worker[2:]}}.duckdb"

def _write_and_read_back(service: DuckDBService, label: str) -> int:
    with duckdb.connect(service.dsn) as writer:
        writer.execute("CREATE TABLE IF NOT EXISTS rows (label VARCHAR NOT NULL)")
        writer.execute("INSERT INTO rows (label) VALUES (?)", [label])
        with duckdb.connect(service.db_path) as reader:
            assert reader.execute("SELECT count(*) FROM rows WHERE label = ?", [label]).fetchone() == (1,)
            return reader.execute("SELECT count(*) FROM rows").fetchone()[0]

def _record(**paths: DuckDBService) -> None:
    entry = {{"worker": os.environ.get("PYTEST_XDIST_WORKER"), "pid": os.getpid()}}
    entry.update({{kind: str(service.db_path) for kind, service in paths.items()}})
    (RECORDS / f"{{uuid.uuid4().hex}}.json").write_text(json.dumps(entry), encoding="utf-8")

def _check_session(service: DuckDBService, label: str) -> None:
    assert service.db_path.name == _expected_name()
    SESSION_ROWS.append(label)
    assert _write_and_read_back(service, label) == len(SESSION_ROWS)

def _check_function(service: DuckDBService, label: str) -> None:
    assert service.db_path.name == _expected_name()
    assert list(service.db_path.parent.iterdir()) == []
    assert _write_and_read_back(service, label) == 1

@pytest.mark.parametrize("index", range(4))
def test_session(duckdb_service: DuckDBService, held_connection, index: int) -> None:
    _check_session(duckdb_service, f"session-{{index}}")
    assert held_connection.execute("SELECT count(*) FROM rows").fetchone() == (len(SESSION_ROWS),)
    _record(session=duckdb_service)

@pytest.mark.parametrize("index", range(4))
def test_function(duckdb_function_service: DuckDBService, index: int) -> None:
    _check_function(duckdb_function_service, f"function-{{index}}")
    _record(function=duckdb_function_service)

def test_both(duckdb_service: DuckDBService, duckdb_function_service: DuckDBService, held_connection) -> None:
    assert duckdb_service.db_path.parent != duckdb_function_service.db_path.parent
    _check_session(duckdb_service, "both")
    _check_function(duckdb_function_service, "both")
    _record(session=duckdb_service, function=duckdb_function_service)
"""


@requires_duckdb
@pytest.mark.parametrize(
    ("args", "expected_workers"),
    [
        pytest.param(("-n", "2"), {"gw0", "gw1"}, id="xdist"),
        pytest.param((), {None}, id="no-xdist"),
    ],
)
def test_duckdb_service_live(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    expected_workers: set[str | None],
) -> None:
    """Verify real DuckDB files are isolated per worker and per test, shared within a worker, and removed afterwards.

    Each worker holds its session file open for its whole session, and DuckDB lets only one process open a file, so
    the run passing (with each session file recorded by a single process) proves workers never contend for a lock.
    """
    for var in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_TESTRUNUID", "PYTEST_XDIST_WORKER_COUNT"):
        monkeypatch.delenv(var, raising=False)
    records = pytester.mkdir("records")
    pytester.makepyfile(DUCKDB_LIVE_TESTS.format(records=str(records)))

    result = pytester.runpytest_subprocess("-p", "pytest_databases.embedded.duckdb", *args)

    result.assert_outcomes(passed=9)
    assert "Could not set lock" not in result.stdout.str()
    entries = [json.loads(path.read_text(encoding="utf-8")) for path in records.iterdir()]
    assert len(entries) == 9
    assert {entry["worker"] for entry in entries} == expected_workers
    session_paths: defaultdict[str | None, set[str]] = defaultdict(set)
    session_pids: defaultdict[str, set[int]] = defaultdict(set)
    for entry in entries:
        if "session" in entry:
            session_paths[entry["worker"]].add(entry["session"])
            session_pids[entry["session"]].add(entry["pid"])
    assert set(session_paths) == expected_workers
    assert all(len(paths) == 1 for paths in session_paths.values())
    distinct_sessions = set().union(*session_paths.values())
    assert len(distinct_sessions) == len(expected_workers)
    assert all(len(pids) == 1 for pids in session_pids.values())
    assert len(set().union(*session_pids.values())) == len(expected_workers)
    function_paths = [entry["function"] for entry in entries if "function" in entry]
    assert len(function_paths) == 5
    assert len({Path(path).parent for path in function_paths}) == 5
    assert distinct_sessions.isdisjoint(function_paths)
    for path in [*distinct_sessions, *function_paths]:
        assert Path(path).is_relative_to(pytester.path)
        assert not Path(path).parent.exists()
    assert list(pytester.path.rglob("pytest_databases_duckdb_*")) == []
    assert list(pytester.path.rglob("*.duckdb*")) == []
