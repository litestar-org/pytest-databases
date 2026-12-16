Embedded SQLite
===============

Gives each test run its own `SQLite <https://sqlite.org/>`_ database file, without Docker or Podman.

Overview
--------

SQLite runs inside the test process, so no server or container starts. The service only owns a directory and a file
path. ``pytest_databases.embedded.sqlite`` creates a private temporary directory and yields a
:class:`~pytest_databases.embedded.sqlite.SqliteService`.

The fixture does not create the file; the first connection creates it. On exit, the directory is removed along with any
``-wal``, ``-shm``, and ``-journal`` files. The module uses only the standard library, so connect with ``sqlite3``,
``aiosqlite``, SQLAlchemy, or SQLSpec.

Installation
------------

No extra is needed:

.. code-block:: bash

    pip install pytest-databases

Install a third-party driver only if you need one beyond the standard library ``sqlite3`` module, such as ``aiosqlite``
or ``sqlalchemy``.

Usage Example
-------------

.. code-block:: python

    import sqlite3
    from contextlib import closing

    from pytest_databases.embedded.sqlite import SqliteService

    pytest_plugins = ["pytest_databases.embedded.sqlite"]


    def test_sqlite(sqlite_service: SqliteService) -> None:
        with closing(sqlite3.connect(sqlite_service.dsn)) as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS users (name TEXT NOT NULL)")
            conn.execute("INSERT INTO users (name) VALUES ('alice')")
            conn.commit()

        with closing(sqlite3.connect(sqlite_service.dsn)) as conn:
            row = conn.execute("SELECT count(*) FROM users WHERE name = 'alice'").fetchone()
            assert row is not None and row[0] >= 1

``dsn`` is the database path as a string for ``sqlite3.connect`` and ``aiosqlite.connect``. ``db_path`` is the same
path as a :class:`pathlib.Path`. Use ``with closing(...)`` because ``sqlite3``'s own ``with conn:`` commits or rolls
back without closing the connection.

Session and Function Fixtures
-----------------------------

* ``sqlite_service`` is session-scoped. Each process or xdist worker gets one file shared by all its tests. Data
  persists across tests, so use ``IF NOT EXISTS`` or clean up tables yourself.
* ``sqlite_function_service`` is function-scoped. Every test gets a new, empty file in its own directory, removed when
  the test ends:

.. code-block:: python

    import sqlite3
    from contextlib import closing

    from pytest_databases.embedded.sqlite import SqliteService

    pytest_plugins = ["pytest_databases.embedded.sqlite"]


    def test_starts_empty(sqlite_function_service: SqliteService) -> None:
        assert not sqlite_function_service.db_path.exists()

        with closing(sqlite3.connect(sqlite_function_service.dsn)) as conn:
            conn.execute("CREATE TABLE users (name TEXT NOT NULL)")
            row = conn.execute("SELECT count(*) FROM users").fetchone()
            assert row is not None and row[0] == 0

A test can request both fixtures; they never point at the same file.

Parallel Testing (xdist)
------------------------

Both fixtures create their directories under ``tmp_path_factory.getbasetemp()``. Because ``pytest-xdist`` isolates
that directory per worker (such as ``popen-gw0`` and ``popen-gw1``), workers never write to the same file.

Under xdist the file is named ``pytest_databases_<worker>.db``; otherwise it is ``pytest_databases.db``. The separate
directories isolate workers, and the name makes failures easier to read. Run ``pytest -n auto`` with no extra config.

Cleanup
-------

On exit, the fixtures and ``provide_sqlite_service`` remove the directory they created, including ``-wal``, ``-shm``,
and ``-journal`` files. Nothing outside that directory is touched. Deletion ignores errors (such as a file still open
on Windows), so teardown does not fail your test.

Close connections and dispose of SQLAlchemy engines before teardown. Fixture leftovers stay under pytest's base
temporary directory, which pytest prunes after a few runs. Standalone callers of ``provide_sqlite_service`` should
remove any leftovers themselves.

Outside pytest
--------------

``provide_sqlite_service`` is the context manager behind the fixtures, and it works without pytest:

* ``directory``: Parent directory for the temporary directory. Defaults to ``None`` (the system temporary directory).
  The parent must exist and is never deleted.
* ``name``: File name without the ``.db`` suffix (default: ``"pytest_databases"``). Empty names or values with
  directory parts raise :class:`ValueError`.
* ``cleanup_mode``: ``"delete"`` (default) removes the temporary directory on exit. ``"keep"`` leaves it for
  inspection.

.. code-block:: python

    import sqlite3
    import tempfile
    from contextlib import closing

    from pytest_databases.embedded.sqlite import provide_sqlite_service

    with provide_sqlite_service(tempfile.gettempdir(), name="app", cleanup_mode="keep") as service:
        with closing(sqlite3.connect(service.dsn)) as conn:
            conn.execute("CREATE TABLE users (name TEXT NOT NULL)")
            conn.commit()

    print(service.db_path)  # <tempdir>/pytest_databases_sqlite_<random>/app.db, kept for inspection

Available Fixtures
------------------

* ``sqlite_service``: Session-scoped :class:`~pytest_databases.embedded.sqlite.SqliteService` pointed at this
  process's file (one per xdist worker, ``pytest_databases_<worker>.db``).
* ``sqlite_function_service``: Function-scoped :class:`~pytest_databases.embedded.sqlite.SqliteService` pointed at a
  new file for each test.

Service API
-----------

.. automodule:: pytest_databases.embedded.sqlite
    :members:
    :undoc-members:
    :show-inheritance:
