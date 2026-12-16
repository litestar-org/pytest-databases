Embedded DuckDB
===============

Gives each test run its own `DuckDB <https://duckdb.org/>`_ database file, without Docker or Podman.

Overview
--------

DuckDB runs inside the test process, so no server or container starts. The service only owns a directory and a file
path. ``pytest_databases.embedded.duckdb`` creates a private temporary directory and yields a
:class:`~pytest_databases.embedded.duckdb.DuckDBService`.

The fixture does not create the file. The first connection creates it, and DuckDB rejects an existing empty file. On
exit, the directory is removed along with any ``<file>.wal`` log and ``<file>.tmp`` spill directory. The module imports
no driver; connect with ``duckdb``, SQLAlchemy through ``duckdb-engine``, or SQLSpec.

Installation
------------

Install the optional ``duckdb`` extra to pull in ``duckdb`` alongside ``pytest-databases``:

.. code-block:: bash

    pip install "pytest-databases[duckdb]"

The plugin itself imports only the standard library. If your project already depends on ``duckdb``, the base
``pytest-databases`` package is enough.

Usage Example
-------------

.. code-block:: python

    import duckdb
    from pytest_databases.embedded.duckdb import DuckDBService

    pytest_plugins = ["pytest_databases.embedded.duckdb"]


    def test_duckdb(duckdb_service: DuckDBService) -> None:
        with duckdb.connect(duckdb_service.dsn) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS users (name VARCHAR NOT NULL)")
            conn.execute("INSERT INTO users VALUES ('alice')")

        with duckdb.connect(duckdb_service.dsn) as conn:
            row = conn.execute("SELECT count(*) FROM users WHERE name = 'alice'").fetchone()
            assert row is not None and row[0] >= 1

``dsn`` is the database path as a string for ``duckdb.connect``. ``db_path`` is the same path as a
:class:`pathlib.Path`.

Session and Function Fixtures
-----------------------------

* ``duckdb_service`` is session-scoped. Each process or xdist worker gets one file shared by all its tests. Data
  persists across tests, so use ``IF NOT EXISTS`` or clean up tables yourself.
* ``duckdb_function_service`` is function-scoped. Every test gets a new, empty file in its own directory, removed when
  the test ends:

.. code-block:: python

    import duckdb
    from pytest_databases.embedded.duckdb import DuckDBService

    pytest_plugins = ["pytest_databases.embedded.duckdb"]


    def test_starts_empty(duckdb_function_service: DuckDBService) -> None:
        assert not duckdb_function_service.db_path.exists()

        with duckdb.connect(duckdb_function_service.dsn) as conn:
            conn.execute("CREATE TABLE users (name VARCHAR NOT NULL)")
            assert conn.execute("SELECT count(*) FROM users").fetchone() == (0,)

A test can request both fixtures; they never point at the same file.

Parallel Testing (xdist)
------------------------

DuckDB allows only one writer per database file, so shared files fail under ``pytest-xdist`` with
``IOException: Could not set lock on file``. Both fixtures create their directories under
``tmp_path_factory.getbasetemp()``. Because xdist isolates that directory per worker (such as ``popen-gw0`` and
``popen-gw1``), every worker gets its own file.

Within one worker, multiple connections can open the same file. Under xdist the file is named
``pytest_databases_<worker>.duckdb``; otherwise it is ``pytest_databases.duckdb``. The separate directories isolate
workers, and the name makes failures easier to read. Run ``pytest -n auto`` with no extra config.

Cleanup
-------

On exit, the fixtures and ``provide_duckdb_service`` remove the directory they created, including ``<file>.wal`` and
``<file>.tmp``. Nothing outside that directory is touched. Deletion ignores errors (such as a file still open on
Windows), so teardown does not fail your test.

Close connections and dispose of SQLAlchemy engines before teardown. Fixture leftovers stay under pytest's base
temporary directory, which pytest prunes after a few runs. Standalone callers of ``provide_duckdb_service`` should
remove any leftovers themselves.

Outside pytest
--------------

``provide_duckdb_service`` is the context manager behind the fixtures, and it works without pytest:

* ``directory``: Parent directory for the temporary directory. Defaults to ``None`` (the system temporary directory).
  The parent must exist and is never deleted.
* ``name``: File name without the ``.duckdb`` suffix (default: ``"pytest_databases"``). Empty names or values with
  directory parts raise :class:`ValueError`.
* ``cleanup_mode``: ``"delete"`` (default) removes the temporary directory on exit. ``"keep"`` leaves it for
  inspection.

.. code-block:: python

    import tempfile

    import duckdb
    from pytest_databases.embedded.duckdb import provide_duckdb_service

    with provide_duckdb_service(tempfile.gettempdir(), name="app", cleanup_mode="keep") as service:
        with duckdb.connect(service.dsn) as conn:
            conn.execute("CREATE TABLE users (name VARCHAR NOT NULL)")

    print(service.db_path)  # <tempdir>/pytest_databases_duckdb_<random>/app.duckdb, kept for inspection

Available Fixtures
------------------

* ``duckdb_service``: Session-scoped :class:`~pytest_databases.embedded.duckdb.DuckDBService` pointed at this
  process's file (one per xdist worker, ``pytest_databases_<worker>.duckdb``).
* ``duckdb_function_service``: Function-scoped :class:`~pytest_databases.embedded.duckdb.DuckDBService` pointed at a
  new file for each test.

Service API
-----------

.. automodule:: pytest_databases.embedded.duckdb
    :members:
    :undoc-members:
    :show-inheritance:
