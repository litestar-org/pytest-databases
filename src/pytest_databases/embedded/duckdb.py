"""Embedded DuckDB service backed by a database file in a private temporary directory.

DuckDB runs inside the test process, so there is no server to start: the service only owns a directory and a file path
in it. The file itself is created by the first connection. Removing the whole directory on exit also removes the
``<file>.wal`` write-ahead log and the ``<file>.tmp`` spill directory DuckDB writes next to the database.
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
    "DuckDBService",
    "duckdb_function_service",
    "duckdb_service",
    "provide_duckdb_service",
)


@dataclasses.dataclass(frozen=True)
class DuckDBService:
    """Connection metadata for a DuckDB database file."""

    db_path: Path

    @property
    def dsn(self) -> str:
        """Database path in the form ``duckdb.connect`` accepts.

        Returns:
            The database path as a string.
        """
        return str(self.db_path)


@contextmanager
def provide_duckdb_service(
    directory: Path | str | None = None,
    *,
    name: str = "pytest_databases",
    cleanup_mode: Literal["delete", "keep"] = "delete",
) -> Generator[DuckDBService, None, None]:
    """Provide a DuckDB database path in a new temporary directory for the duration of the context.

    The database file is not created; the first connection creates it. DuckDB rejects an existing empty file.

    Args:
        directory: Parent of the temporary directory. None uses the system temporary directory.
        name: File name of the database without the ``.duckdb`` suffix.
        cleanup_mode: ``"delete"`` removes the temporary directory and every file in it on exit, ``"keep"`` leaves
            it for inspection.

    Yields:
        The service pointed at ``<temporary directory>/<name>.duckdb``.

    Raises:
        ValueError: If ``name`` is empty or contains directory parts.
    """
    if name in {"", ".", ".."} or Path(name).name != name:
        msg = f"DuckDB database name must be a bare file name without directory parts, got {name!r}."
        raise ValueError(msg)
    owned_dir = Path(tempfile.mkdtemp(prefix="pytest_databases_duckdb_", dir=directory)).absolute()
    try:
        yield DuckDBService(db_path=owned_dir / f"{name}.duckdb")
    finally:
        if cleanup_mode == "delete":
            shutil.rmtree(owned_dir, ignore_errors=True)


@pytest.fixture(scope="session")
def duckdb_service(tmp_path_factory: pytest.TempPathFactory) -> Generator[DuckDBService, None, None]:
    """Provide a DuckDB database file shared by every test in this process (Session Scoped, one file per xdist worker).

    Yields:
        The service pointed at this process's database file.
    """
    with provide_duckdb_service(tmp_path_factory.getbasetemp(), name=_database_name()) as service:
        yield service


@pytest.fixture(scope="function")
def duckdb_function_service(tmp_path_factory: pytest.TempPathFactory) -> Generator[DuckDBService, None, None]:
    """Provide a new DuckDB database file for each test.

    Yields:
        The service pointed at this test's database file.
    """
    with provide_duckdb_service(tmp_path_factory.getbasetemp(), name=_database_name()) as service:
        yield service


def _database_name() -> str:
    """Return ``pytest_databases``, suffixed with the xdist worker number under xdist.

    Returns:
        The database file name without the ``.duckdb`` suffix.
    """
    worker_num = get_xdist_worker_num()
    return "pytest_databases" if worker_num is None else f"pytest_databases_{worker_num}"
