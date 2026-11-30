Embedded SQLite
===============

Gives each test run its own `SQLite <https://sqlite.org/>`_ database file, without Docker or Podman.

Overview
--------

SQLite runs inside the test process, so there is no server or container to start: the service only owns a directory and
a file path in it. ``pytest_databases.embedded.sqlite`` creates a private temporary directory and yields a
:class:`~pytest_databases.embedded.sqlite.SqliteService` pointing at a database file inside it. The file itself is not
created: the first connection creates it. On exit the whole directory is removed, together with the ``-wal``, ``-shm``
and ``-journal`` files SQLite writes next to the database. The module uses only the standard library and imports no
driver; connect with the client you already use (``sqlite3``, ``aiosqlite``, SQLAlchemy, SQLSpec).

Installation
------------

No extra is needed:

.. code-block:: bash

    pip install pytest-databases

Install your own driver if the standard library ``sqlite3`` module is not enough, for example ``aiosqlite`` for async
tests or ``sqlalchemy``.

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

``dsn`` is the database path as a string, the form ``sqlite3.connect`` and ``aiosqlite.connect`` accept. ``db_path``
is the same path as a :class:`pathlib.Path`. The ``with closing(...)`` blocks matter: ``sqlite3``'s own
``with conn:`` only commits or rolls back and leaves the connection open.

Session and Function Fixtures
-----------------------------

* ``sqlite_service`` is session scoped: each process (each ``pytest-xdist`` worker) gets one file, shared by every
  test that process runs. Data written by one test is still there in the next, as in the example above, so create
  tables with ``IF NOT EXISTS`` or clean up after yourself. Use it when building the schema once per worker is worth
  the shared state.
* ``sqlite_function_service`` gives every test a new, empty file in its own directory, removed when the test ends.
  Use it when a test needs a clean database:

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

Both fixtures create their directories under pytest's base temporary directory
(``tmp_path_factory.getbasetemp()``), which ``pytest-xdist`` already makes per worker
(``/tmp/pytest-of-<user>/pytest-<N>/popen-gw0``, ``popen-gw1``, ...). Every worker therefore gets its own directory and
file, and workers never write to the same database. The file is named ``pytest_databases_<worker>.db`` under xdist
(``pytest_databases_0.db`` on ``gw0``) and ``pytest_databases.db`` without it; the directories provide the isolation,
and the name only makes failure messages easier to read. Nothing needs configuring: run ``pytest -n auto`` as usual.

Cleanup
-------

On exit, the fixtures (and ``provide_sqlite_service``) remove the directory they created and everything in it: the
database file and its ``-wal``, ``-shm`` and ``-journal`` files. Nothing outside that directory is touched. Deletion is
best effort: if a file cannot be removed (for example, one still open on Windows), the error is ignored and the test
result is unchanged. The fixtures' leftovers stay under pytest's base temporary directory, which pytest prunes after a
few runs; leftovers from a standalone ``provide_sqlite_service`` call are yours to remove. Close your connections, and
dispose of SQLAlchemy engines, before the fixture tears down.

Outside pytest
--------------

``provide_sqlite_service`` is the context manager the fixtures wrap, and it works without pytest. ``directory`` is the
parent of the temporary directory it creates (``None``, the default, means the system temporary directory, and the
parent must already exist), ``name`` is the file name without the ``.db`` suffix (default ``"pytest_databases"``; a
name with directory parts raises :class:`ValueError`), and ``cleanup_mode="delete"`` (the default) removes the
temporary directory on exit while ``"keep"`` leaves it for inspection. A ``directory`` you pass is never deleted.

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

* ``sqlite_service``: A :class:`~pytest_databases.embedded.sqlite.SqliteService` pointed at this process's database
  file (session scoped; one file per xdist worker, ``pytest_databases_<worker>.db``).
* ``sqlite_function_service``: A :class:`~pytest_databases.embedded.sqlite.SqliteService` pointed at a new database
  file for each test.

Service API
-----------

.. automodule:: pytest_databases.embedded.sqlite
    :members:
    :undoc-members:
    :show-inheritance:
