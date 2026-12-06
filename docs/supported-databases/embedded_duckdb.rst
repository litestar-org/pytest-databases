Embedded DuckDB
===============

Gives each test run its own `DuckDB <https://duckdb.org/>`_ database file, without Docker or Podman.

Overview
--------

DuckDB runs inside the test process, so there is no server or container to start: the service only owns a directory and
a file path in it. ``pytest_databases.embedded.duckdb`` creates a private temporary directory and yields a
:class:`~pytest_databases.embedded.duckdb.DuckDBService` pointing at a database file inside it. The file itself is not
created: the first connection creates it (DuckDB rejects an existing empty file, so do not create it yourself). On exit
the whole directory is removed, together with the ``<file>.wal`` write-ahead log and the ``<file>.tmp`` spill directory
DuckDB writes next to the database. The module imports no driver; connect with the client you already use (``duckdb``,
SQLAlchemy through ``duckdb-engine``, SQLSpec).

Installation
------------

Install the optional ``duckdb`` extra to pull in ``duckdb`` alongside ``pytest-databases``:

.. code-block:: bash

    pip install "pytest-databases[duckdb]"

The plugin itself imports only the standard library, so if your project already depends on ``duckdb``, the base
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

``dsn`` is the database path as a string, the form ``duckdb.connect`` accepts. ``db_path`` is the same path as a
:class:`pathlib.Path`.

Session and Function Fixtures
-----------------------------

* ``duckdb_service`` is session scoped: each process (each ``pytest-xdist`` worker) gets one file, shared by every
  test that process runs. Data written by one test is still there in the next, as in the example above, so create
  tables with ``IF NOT EXISTS`` or clean up after yourself. Use it when building the schema once per worker is worth
  the shared state.
* ``duckdb_function_service`` gives every test a new, empty file in its own directory, removed when the test ends.
  Use it when a test needs a clean database:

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

DuckDB lets only one process open a database file for writing, so ``pytest-xdist`` workers sharing a file fail with
``IOException: Could not set lock on file``. Both fixtures avoid this by creating their directories under pytest's
base temporary directory (``tmp_path_factory.getbasetemp()``), which ``pytest-xdist`` already makes per worker
(``/tmp/pytest-of-<user>/pytest-<N>/popen-gw0``, ``popen-gw1``, ...). Every worker therefore gets its own directory and
file. Within one worker, any number of connections can open the same file. The file is named
``pytest_databases_<worker>.duckdb`` under xdist (``pytest_databases_0.duckdb`` on ``gw0``) and
``pytest_databases.duckdb`` without it; the directories provide the isolation, and the name only makes failure
messages easier to read. Nothing needs configuring: run ``pytest -n auto`` as usual.

Cleanup
-------

On exit, the fixtures (and ``provide_duckdb_service``) remove the directory they created and everything in it: the
database file, its ``<file>.wal`` file and its ``<file>.tmp`` spill directory. Nothing outside that directory is
touched. Deletion is best effort: if a file cannot be removed (for example, one still open on Windows), the error is
ignored and the test result is unchanged. The fixtures' leftovers stay under pytest's base temporary directory, which
pytest prunes after a few runs; leftovers from a standalone ``provide_duckdb_service`` call are yours to remove. Close
your connections, and dispose of SQLAlchemy engines, before the fixture tears down.

Outside pytest
--------------

``provide_duckdb_service`` is the context manager the fixtures wrap, and it works without pytest. ``directory`` is the
parent of the temporary directory it creates (``None``, the default, means the system temporary directory, and the
parent must already exist), ``name`` is the file name without the ``.duckdb`` suffix (default ``"pytest_databases"``;
a name with directory parts raises :class:`ValueError`), and ``cleanup_mode="delete"`` (the default) removes the
temporary directory on exit while ``"keep"`` leaves it for inspection. A ``directory`` you pass is never deleted.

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

* ``duckdb_service``: A :class:`~pytest_databases.embedded.duckdb.DuckDBService` pointed at this process's database
  file (session scoped; one file per xdist worker, ``pytest_databases_<worker>.duckdb``).
* ``duckdb_function_service``: A :class:`~pytest_databases.embedded.duckdb.DuckDBService` pointed at a new database
  file for each test.

Service API
-----------

.. automodule:: pytest_databases.embedded.duckdb
    :members:
    :undoc-members:
    :show-inheritance:
