GizmoSQL
========

Container fixtures for `GizmoSQL <https://github.com/gizmodata/gizmosql>`_, a SQL server built on Apache Arrow Flight SQL with DuckDB and SQLite backends.

.. note::

   GizmoSQL enables TLS with self-signed certificates by default.
   Configure your client to skip certificate verification when connecting.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

The plugin checks readiness by running ``SELECT 4242`` through ``gizmosql_client`` inside the container. You do not need ``adbc-driver-flightsql`` to start the service. Connect with ``uri`` and ``connection_kwargs`` on ``GizmoSQLService``. By default, ``gizmosql_service`` uses DuckDB:

.. code-block:: python

    from adbc_driver_flightsql import dbapi as flightsql
    from pytest_databases.docker.gizmosql import GizmoSQLService

    pytest_plugins = ["pytest_databases.docker.gizmosql"]


    def test(gizmosql_service: GizmoSQLService) -> None:
        with flightsql.connect(
            uri=gizmosql_service.uri,
            db_kwargs=gizmosql_service.connection_kwargs,
            autocommit=True,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE test_table (id INTEGER, name VARCHAR);
                    INSERT INTO test_table VALUES (1, 'test');
                """)

            with conn.cursor() as cur:
                cur.execute("SELECT * FROM test_table")
                result = cur.fetchone()
                assert result is not None
                assert result[0] == 1

.. note::

   Because of Flight SQL behavior, combine DDL and DML statements in one ``execute()``
   call so later cursor operations see them.

Available Fixtures
------------------

* ``gizmosql_image``: Container image (default ``gizmodata/gizmosql:latest``).
* ``gizmosql_username``: Authentication username (default ``gizmosql_username``).
* ``gizmosql_password``: Authentication password (default ``gizmosql_password``).
* ``gizmosql_port``: Optional pinned host TCP port for DuckDB GizmoSQL (``gizmosql_service`` / ``gizmosql_duckdb_service``)
  when ``GIZMOSQL_DUCKDB_PORT`` is unset (default ``None``, env ``GIZMOSQL_PORT``).
* ``gizmosql_duckdb_port``: Optional pinned host TCP port for ``gizmosql_duckdb_service`` (env ``GIZMOSQL_DUCKDB_PORT``,
  falling back to ``gizmosql_port``).
* ``gizmosql_sqlite_port``: Optional pinned host TCP port for ``gizmosql_sqlite_service`` (default ``None``, env
  ``GIZMOSQL_SQLITE_PORT``; independent of ``gizmosql_port`` so pinning ``GIZMOSQL_PORT`` never collides when both
  backends run in one session).
* ``gizmosql_startup_timeout``: Startup timeout in seconds (default ``90``, env ``GIZMOSQL_STARTUP_TIMEOUT``).
* ``gizmosql_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``gizmosql_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``GIZMOSQL_MEM_LIMIT``).
* ``gizmosql_env``: Optional extra container environment variables (default ``None``).
* ``gizmosql_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env ``GIZMOSQL_PLATFORM``).
* ``gizmosql_duckdb_service``: Yields a GizmoSQL service using the DuckDB backend.
* ``gizmosql_sqlite_service``: Yields a GizmoSQL service using the SQLite backend.
* ``gizmosql_service``: Default alias that returns ``gizmosql_duckdb_service``.
* ``gizmosql_connection``: Deprecated ADBC Flight SQL connection fixture. Use ``gizmosql_service`` instead. Removal in ``v1.0.0``.
* ``xdist_gizmosql_isolation_level``: Container teardown mode: ``"database"`` (default, keeps containers for reuse) or
  ``"server"`` (removes containers at session end).

You can request both backend fixtures in the same session. Each starts its own container and shares the same image,
credentials, TLS, readiness, and teardown settings:

.. code-block:: python

    from pytest_databases.docker.gizmosql import GizmoSQLService


    def test_backends(
        gizmosql_duckdb_service: GizmoSQLService,
        gizmosql_sqlite_service: GizmoSQLService,
    ) -> None:
        assert gizmosql_duckdb_service.uri != gizmosql_sqlite_service.uri

Parallel Testing (xdist)
------------------------

Under ``pytest-xdist``, each worker gets its own container per backend (``gizmosql-<backend>_<worker>``). Embedded
DuckDB and SQLite cannot isolate separate server databases inside one process. Here, ``xdist_gizmosql_isolation_level``
only controls whether containers stay for reuse (``"database"``) or are removed at session end (``"server"``).

.. code-block:: python

    @pytest.fixture(scope="session")
    def xdist_gizmosql_isolation_level():
        return "server"

Service API
-----------

.. automodule:: pytest_databases.docker.gizmosql
   :members:
   :undoc-members:
   :show-inheritance:
