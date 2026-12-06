"""Tests for the embedded SQLite service."""

from __future__ import annotations

import dataclasses
import json
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock

import pytest

from pytest_databases.embedded.sqlite import (
    SqliteService,
    provide_sqlite_service,
    sqlite_function_service,
    sqlite_service,
)
from tests.conftest import unwrap_fixture


def test_sqlite_service_dsn(tmp_path: Path) -> None:
    """Verify ``dsn`` is the database path as a plain string."""
    service = SqliteService(db_path=tmp_path / "app.db")

    assert service.dsn == str(tmp_path / "app.db")


def test_sqlite_service_is_frozen(tmp_path: Path) -> None:
    """Verify session-scoped ``SqliteService`` instances reject attribute reassignment."""
    service = SqliteService(db_path=tmp_path / "app.db")

    with pytest.raises(dataclasses.FrozenInstanceError):
        cast("Any", service).db_path = tmp_path / "other.db"


def test_provide_sqlite_service_creates_owned_directory_without_database_file(tmp_path: Path) -> None:
    """Verify the service points into a new directory under ``directory`` and leaves the file to the first connect."""
    with provide_sqlite_service(tmp_path) as service:
        assert service.db_path.name == "pytest_databases.db"
        assert service.db_path.parent.parent == tmp_path
        assert service.db_path.parent.name.startswith("pytest_databases_sqlite_")
        assert service.db_path.parent.is_dir()
        assert not service.db_path.exists()

    assert not service.db_path.parent.exists()


def test_provide_sqlite_service_defaults_to_system_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify ``directory=None`` places the owned directory in the system temporary directory."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    with provide_sqlite_service(name="custom") as service:
        assert service.db_path.parent.parent == tmp_path
        assert service.db_path.name == "custom.db"

    assert list(tmp_path.iterdir()) == []


def test_provide_sqlite_service_relative_directory_survives_chdir(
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

    with provide_sqlite_service("parent") as service:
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


@pytest.mark.parametrize("fixture", [sqlite_service, sqlite_function_service], ids=["session", "function"])
@pytest.mark.parametrize(
    ("worker_id", "expected_name"),
    [
        pytest.param("gw3", "pytest_databases_3.db", id="xdist-worker"),
        pytest.param(None, "pytest_databases.db", id="no-xdist"),
    ],
)
def test_sqlite_fixtures_name_file_per_worker(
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


def test_provide_sqlite_service_removes_sidecar_files(tmp_path: Path) -> None:
    """Verify exit removes the owned directory together with the ``-wal``, ``-shm``, and ``-journal`` files."""
    with provide_sqlite_service(tmp_path) as service:
        owned_dir = service.db_path.parent
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{service.db_path}{suffix}").write_bytes(b"data")
        assert len(list(owned_dir.iterdir())) == 4

    assert not owned_dir.exists()
    assert list(tmp_path.iterdir()) == []


def test_provide_sqlite_service_leaves_files_outside_owned_directory(tmp_path: Path) -> None:
    """Verify cleanup never touches files in ``directory`` itself, even ones with the same name as the database."""
    outside = [tmp_path / name for name in ("pytest_databases.db", "pytest_databases.db-wal", "other.txt")]
    for path in outside:
        path.write_text("keep", encoding="utf-8")

    with provide_sqlite_service(tmp_path) as service:
        service.db_path.write_bytes(b"data")

    assert sorted(tmp_path.iterdir()) == sorted(outside)
    assert all(path.read_text(encoding="utf-8") == "keep" for path in outside)


def test_provide_sqlite_service_keep_leaves_directory(tmp_path: Path) -> None:
    """Verify ``cleanup_mode="keep"`` leaves the owned directory and database file for inspection."""
    with provide_sqlite_service(tmp_path, cleanup_mode="keep") as service:
        service.db_path.write_bytes(b"data")
        Path(f"{service.db_path}-wal").write_bytes(b"data")

    assert service.db_path.read_bytes() == b"data"
    assert Path(f"{service.db_path}-wal").exists()


def test_provide_sqlite_service_cleans_up_when_body_raises(tmp_path: Path) -> None:
    """Verify the owned directory is removed when the context exits through an exception."""
    with pytest.raises(RuntimeError, match="boom"), provide_sqlite_service(tmp_path) as service:
        service.db_path.write_bytes(b"data")
        msg = "boom"
        raise RuntimeError(msg)

    assert not service.db_path.parent.exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("name", ["", ".", "..", "nested/app", "../app", "app/", "/abs/app"])
def test_provide_sqlite_service_rejects_names_with_directory_parts(tmp_path: Path, name: str) -> None:
    """Verify ``name`` must be a bare file name and that nothing is created when it is not."""
    with pytest.raises(ValueError, match="bare file name"), provide_sqlite_service(tmp_path, name=name):
        pass

    assert list(tmp_path.iterdir()) == []


SQLITE_LIVE_TESTS = """
import contextlib
import json
import os
import sqlite3
import uuid
from pathlib import Path

import pytest
from pytest_databases.embedded.sqlite import SqliteService

pytest_plugins = ["pytest_databases.embedded.sqlite"]

RECORDS = Path({records!r})
SESSION_ROWS = []

def _expected_name() -> str:
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    return "pytest_databases.db" if worker is None else f"pytest_databases_{{worker[2:]}}.db"

def _write_and_read_back(service: SqliteService, label: str) -> int:
    with contextlib.closing(sqlite3.connect(service.dsn)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE IF NOT EXISTS rows (label TEXT NOT NULL)")
        writer.execute("INSERT INTO rows (label) VALUES (?)", (label,))
        writer.commit()
        with contextlib.closing(sqlite3.connect(service.db_path)) as reader:
            assert reader.execute("SELECT count(*) FROM rows WHERE label = ?", (label,)).fetchone() == (1,)
            return reader.execute("SELECT count(*) FROM rows").fetchone()[0]

def _record(**paths: SqliteService) -> None:
    entry = {{"worker": os.environ.get("PYTEST_XDIST_WORKER")}}
    entry.update({{kind: str(service.db_path) for kind, service in paths.items()}})
    (RECORDS / f"{{uuid.uuid4().hex}}.json").write_text(json.dumps(entry), encoding="utf-8")

def _check_session(service: SqliteService, label: str) -> None:
    assert service.db_path.name == _expected_name()
    SESSION_ROWS.append(label)
    assert _write_and_read_back(service, label) == len(SESSION_ROWS)

def _check_function(service: SqliteService, label: str) -> None:
    assert service.db_path.name == _expected_name()
    assert list(service.db_path.parent.iterdir()) == []
    assert _write_and_read_back(service, label) == 1

@pytest.mark.parametrize("index", range(4))
def test_session(sqlite_service: SqliteService, index: int) -> None:
    _check_session(sqlite_service, f"session-{{index}}")
    _record(session=sqlite_service)

@pytest.mark.parametrize("index", range(4))
def test_function(sqlite_function_service: SqliteService, index: int) -> None:
    _check_function(sqlite_function_service, f"function-{{index}}")
    _record(function=sqlite_function_service)

def test_both(sqlite_service: SqliteService, sqlite_function_service: SqliteService) -> None:
    assert sqlite_service.db_path.parent != sqlite_function_service.db_path.parent
    _check_session(sqlite_service, "both")
    _check_function(sqlite_function_service, "both")
    _record(session=sqlite_service, function=sqlite_function_service)
"""


@pytest.mark.parametrize(
    ("args", "expected_workers"),
    [
        pytest.param(("-n", "2"), {"gw0", "gw1"}, id="xdist"),
        pytest.param((), {None}, id="no-xdist"),
    ],
)
def test_sqlite_service_live(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    expected_workers: set[str | None],
) -> None:
    """Verify real SQLite files are isolated per worker and per test, shared within a worker, and removed afterwards."""
    for var in ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_TESTRUNUID", "PYTEST_XDIST_WORKER_COUNT"):
        monkeypatch.delenv(var, raising=False)
    records = pytester.mkdir("records")
    pytester.makepyfile(SQLITE_LIVE_TESTS.format(records=str(records)))

    result = pytester.runpytest_subprocess("-p", "pytest_databases.embedded.sqlite", *args)

    result.assert_outcomes(passed=9)
    entries = [json.loads(path.read_text(encoding="utf-8")) for path in records.iterdir()]
    assert len(entries) == 9
    assert {entry["worker"] for entry in entries} == expected_workers
    session_paths: defaultdict[str | None, set[str]] = defaultdict(set)
    for entry in entries:
        if "session" in entry:
            session_paths[entry["worker"]].add(entry["session"])
    assert set(session_paths) == expected_workers
    assert all(len(paths) == 1 for paths in session_paths.values())
    distinct_sessions = set().union(*session_paths.values())
    assert len(distinct_sessions) == len(expected_workers)
    function_paths = [entry["function"] for entry in entries if "function" in entry]
    assert len(function_paths) == 5
    assert len({Path(path).parent for path in function_paths}) == 5
    assert distinct_sessions.isdisjoint(function_paths)
    for path in [*distinct_sessions, *function_paths]:
        assert Path(path).is_relative_to(pytester.path)
        assert not Path(path).parent.exists()
    assert list(pytester.path.rglob("pytest_databases_sqlite_*")) == []
    assert list(pytester.path.rglob("*.db*")) == []
