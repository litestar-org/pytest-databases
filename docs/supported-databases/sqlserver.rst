SQL Server
==========

Container fixtures for `Microsoft SQL Server <https://www.microsoft.com/en-us/sql-server/>`_ using the `official Docker image <https://hub.docker.com/_/microsoft-mssql-server>`_.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

The fixture starts SQL Server and checks readiness with SQL Server's bundled tools.
Install whichever SQL Server client library your app uses.

Usage Example
-------------

.. code-block:: python

    import pyodbc
    from pytest_databases.docker.mssql import MSSQLService

    pytest_plugins = ["pytest_databases.docker.mssql"]

    def test_sql_server_service(mssql_service: MSSQLService) -> None:
        with pyodbc.connect(mssql_service.connection_string) as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 AS is_available")
            row = cursor.fetchone()
            assert row is not None and row[0] == 1
        exit_code, output = mssql_service.exec_sql("SET NOCOUNT ON; SELECT DB_NAME()")
        assert exit_code == 0
        assert output.strip().decode() == mssql_service.database

:meth:`~pytest_databases.docker.mssql.MSSQLService.exec_sql` and
:func:`~pytest_databases.docker.mssql.exec_sqlcmd` pass passwords via
``SQLCMDPASSWORD`` instead of process arguments. Scripts with standalone ``GO``
separators or ``sql_file`` paths are copied into the container and run with
``sqlcmd -i``.

Custom fixtures calling :func:`~pytest_databases.docker.mssql.provide_mssql_service`
accept ``env`` overrides (for example ``MSSQL_AGENT_ENABLED`` or ``MSSQL_COLLATION``),
``host_port``, ``mem_limit``, ``shm_size``, ``tmpfs``, ``command``, ``platform``,
``timeout``, and one-shot ``init_sql``.

Available Fixtures
------------------

* ``mssql_image``: Container image (defaults to ``mssql_2022_image``).
* ``mssql_2022_image`` and ``mssql_2025_image``: Version-specific SQL Server 2022 and 2025 images.
* ``mssql_user``: Login user exposed on ``mssql_service`` (default ``"sa"``, env ``MSSQL_USER``).
* ``mssql_password``: Login password exposed on ``mssql_service`` (default ``"Super-secret1"``, env ``MSSQL_PASSWORD``).
* ``mssql_database``: Base database name (default ``"pytest_databases"``, env ``MSSQL_DATABASE``; ``<mssql_database>_<worker>`` under xdist ``"database"`` isolation).
* ``mssql_port``: Optional pinned host port (default ``None``, env ``MSSQL_PORT``).
* ``mssql_startup_timeout``: Startup timeout in seconds (default ``180``, env ``MSSQL_STARTUP_TIMEOUT``; non-integer or non-positive values raise ``ValueError``).
* ``mssql_shm_size``: Optional ``/dev/shm`` size (default ``None``, env ``MSSQL_SHM_SIZE``).
* ``mssql_mem_limit``: Optional container memory limit (default ``None``, env ``MSSQL_MEM_LIMIT``).
* ``mssql_tmpfs``: Optional tmpfs mount mapping (default ``None``).
* ``mssql_env``: Optional extra container environment variables (default ``None``; readiness checks honor ``MSSQL_SA_PASSWORD`` overrides).
* ``mssql_command``: Optional container command override (default ``None``, env ``MSSQL_COMMAND`` parsed with ``shlex.split``).
* ``mssql_platform``: Optional target platform such as ``"linux/amd64"`` (default ``None``, env ``MSSQL_PLATFORM``).
* ``mssql_init_sql``: Optional one-shot T-SQL statements or ``.sql`` paths run after database setup (default ``None``).
* ``xdist_mssql_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.
* ``mssql_service``: Default SQL Server service. Shares the ``mssql_2022_service`` container unless ``mssql_image`` is overridden.
* ``mssql_2022_service`` and ``mssql_2025_service``: Version-specific SQL Server 2022 and 2025 services.

Service API
-----------

.. automodule:: pytest_databases.docker.mssql
   :members:
   :undoc-members:
   :show-inheritance:
