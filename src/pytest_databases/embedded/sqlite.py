"""Embedded SQLite service backed by a database file in a private temporary directory.

SQLite runs inside the test process, so there is no server to start: the service only owns a directory and a file path
in it. The file itself is created by the first connection. Removing the whole directory on exit also removes the
``-wal``, ``-shm``, and ``-journal`` files SQLite writes next to the database.
"""

from __future__ import annotations

import dataclasses
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import pytest

from pytest_databases.helpers import get_xdist_worker_num

if TYPE_CHECKING:
    from collections.abc import Generator

__all__ = (
    "SqliteService",
    "provide_sqlite_service",
    "sqlite_function_service",
    "sqlite_service",
)


@dataclasses.dataclass(frozen=True)
class SqliteService:
    """Connection metadata for a SQLite database file."""

    db_path: Path

    @property
    def dsn(self) -> str:
        """Database path in the form ``sqlite3.connect`` and ``aiosqlite.connect`` accept.

        Returns:
            The database path as a string.
        """
        return str(self.db_path)


@contextmanager
def provide_sqlite_service(
    directory: Path | str | None = None,
    *,
    name: str = "pytest_databases",
    cleanup_mode: Literal["delete", "keep"] = "delete",
) -> Generator[SqliteService, None, None]:
    """Provide a SQLite database path in a new temporary directory for the duration of the context.

    The database file is not created; the first connection creates it.

    Args:
        directory: Parent of the temporary directory. None uses the system temporary directory.
        name: File name of the database without the ``.db`` suffix.
        cleanup_mode: ``"delete"`` removes the temporary directory and every file in it on exit, ``"keep"`` leaves
            it for inspection.

    Yields:
        The service pointed at ``<temporary directory>/<name>.db``.

    Raises:
        ValueError: If ``name`` is empty or contains directory parts.
    """
    if name in {"", ".", ".."} or Path(name).name != name:
        msg = f"SQLite database name must be a bare file name without directory parts, got {name!r}."
        raise ValueError(msg)
    owned_dir = Path(tempfile.mkdtemp(prefix="pytest_databases_sqlite_", dir=directory)).absolute()
    try:
        yield SqliteService(db_path=owned_dir / f"{name}.db")
    finally:
        if cleanup_mode == "delete":
            shutil.rmtree(owned_dir, ignore_errors=True)


@pytest.fixture(scope="session")
def sqlite_service(tmp_path_factory: pytest.TempPathFactory) -> Generator[SqliteService, None, None]:
    """Provide a SQLite database file shared by every test in this process (Session Scoped, one file per xdist worker).

    Yields:
        The service pointed at this process's database file.
    """
    with provide_sqlite_service(tmp_path_factory.getbasetemp(), name=_database_name()) as service:
        yield service


@pytest.fixture(scope="function")
def sqlite_function_service(tmp_path_factory: pytest.TempPathFactory) -> Generator[SqliteService, None, None]:
    """Provide a new SQLite database file for each test.

    Yields:
        The service pointed at this test's database file.
    """
    with provide_sqlite_service(tmp_path_factory.getbasetemp(), name=_database_name()) as service:
        yield service


def _database_name() -> str:
    """Return ``pytest_databases``, suffixed with the xdist worker number under xdist.

    Returns:
        The database file name without the ``.db`` suffix.
    """
    worker_num = get_xdist_worker_num()
    return "pytest_databases" if worker_num is None else f"pytest_databases_{worker_num}"
