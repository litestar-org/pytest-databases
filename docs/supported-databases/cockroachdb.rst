CockroachDB
===========

Container fixtures for `CockroachDB <https://www.cockroachlabs.com/>`_.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

The fixture checks readiness without a Python client. Install whichever client your app
uses, such as ``psycopg`` or ``sqlalchemy``. The ``cockroachdb`` extra does not install
``psycopg``.

Usage Example
-------------

.. code-block:: python

    import psycopg
    from pytest_databases.docker.cockroachdb import CockroachDBService

    pytest_plugins = ["pytest_databases.docker.cockroachdb"]


    def test_cockroachdb(cockroachdb_service: CockroachDBService) -> None:
        exit_code, output = cockroachdb_service.exec_sql("SELECT 1")
        assert exit_code == 0
        assert isinstance(output, bytes)
        assert cockroachdb_service.connection_config["database"] == cockroachdb_service.database
        with psycopg.connect(cockroachdb_service.dsn) as conn:
            db_open = conn.execute("SELECT 1").fetchone()
            assert db_open is not None and db_open[0] == 1

``CockroachDBService`` exposes ``user`` (default ``"root"``), ``dsn``, and
``connection_config``. Its ``exec_sql`` method returns ``(exit_code, output_bytes)`` via
:func:`~pytest_databases.docker.cockroachdb.exec_cockroach_sql`.

Available Fixtures
------------------

* ``cockroachdb_image``: Container image (default ``"cockroachdb/cockroach:latest"``).
* ``cockroachdb_port``: Optional pinned host port for port ``26257`` (default ``None``, env ``COCKROACHDB_PORT``).
* ``cockroachdb_command``: Optional command override (default ``None``, runs ``"start-single-node --insecure"``; env ``COCKROACHDB_COMMAND``).
* ``cockroachdb_driver_opts``: Default PostgreSQL wire options (default ``{"sslmode": "disable"}``).
* ``cockroachdb_shm_size``: Optional ``/dev/shm`` size such as ``"256m"`` (default ``None``, env ``COCKROACHDB_SHM_SIZE``).
* ``cockroachdb_mem_limit``: Optional memory limit such as ``"1g"`` (default ``None``, env ``COCKROACHDB_MEM_LIMIT``).
* ``cockroachdb_tmpfs``: Optional tmpfs mount mapping (default ``None``).
* ``cockroachdb_env``: Optional extra container environment variables (default ``None``).
* ``cockroachdb_platform``: Optional target platform such as ``"linux/amd64"`` (default ``None``, env ``COCKROACHDB_PLATFORM``).
* ``cockroachdb_startup_timeout``: Startup timeout in seconds (default ``60``, env ``COCKROACHDB_STARTUP_TIMEOUT``).
* ``xdist_cockroachdb_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.
* ``cockroachdb_service``: Yields a :class:`~pytest_databases.docker.cockroachdb.CockroachDBService` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.cockroachdb
   :members:
   :undoc-members:
   :show-inheritance:
