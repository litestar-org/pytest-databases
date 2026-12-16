MariaDB
=======

Container fixtures for `MariaDB <https://mariadb.org>`_.

Installation
------------

The fixture starts MariaDB and checks readiness with the container's bundled tools.
Connect using whichever MariaDB client or ORM your app uses.

Usage Example
-------------

.. code-block:: python

    import mariadb
    from pytest_databases.docker.mariadb import MariaDBService

    pytest_plugins = ["pytest_databases.docker.mariadb"]

    def test(mariadb_service: MariaDBService) -> None:
        with mariadb.connect(
            host=mariadb_service.host,
            port=mariadb_service.port,
            user=mariadb_service.user,
            database=mariadb_service.db,
            password=mariadb_service.password,
        ) as conn, conn.cursor() as cursor:
            cursor.execute("select 1 as is_available")
            resp = cursor.fetchone()
            assert resp is not None and resp[0] == 1
        exit_code, output = mariadb_service.exec_sql("SELECT DATABASE()")
        assert exit_code == 0
        assert output.strip().decode() == mariadb_service.db

Containers start with ``--performance-schema=ON`` and grant global privileges to
``mariadb_user``. When ``mariadb_user`` is ``"root"``, the fixture connects as ``root``.
Under ``pytest-xdist`` with default ``"database"`` isolation, workers share one
container per version and use ``<mariadb_database>_<worker>``.

Custom fixtures calling :func:`~pytest_databases.docker.mariadb.provide_mariadb_service`
accept ``command``, ``env``, ``shm_size``, ``mem_limit``, ``tmpfs``, ``platform``,
``timeout``, ``host_port``, and one-shot ``init_sql``.

Available Fixtures
------------------

* ``mariadb_service``: Default MariaDB service (11.4 LTS).
* ``mariadb_image``: Container image (default ``"mariadb:11.4"``, env ``MARIADB_IMAGE`` or ``MARIADB_VERSION``).
* ``mariadb_user``: Application user (default ``"app"``, env ``MARIADB_USER``).
* ``mariadb_password``: Application user password (default ``"super-secret"``, env ``MARIADB_PASSWORD``).
* ``mariadb_root_password``: Root password (default ``"super-secret"``, env ``MARIADB_ROOT_PASSWORD``).
* ``mariadb_database``: Base database name (default ``"db"``, env ``MARIADB_DATABASE``; ``<mariadb_database>_<worker>`` under xdist ``"database"`` isolation).
* ``mariadb_port``: Optional pinned host port (default ``None``, env ``MARIADB_PORT``).
* ``mariadb_startup_timeout``: Startup timeout in seconds (default ``120``, env ``MARIADB_STARTUP_TIMEOUT``).
* ``mariadb_shm_size``: Optional ``/dev/shm`` size such as ``"256m"`` (default ``None``, env ``MARIADB_SHM_SIZE``).
* ``mariadb_mem_limit``: Optional memory limit such as ``"1g"`` (default ``None``, env ``MARIADB_MEM_LIMIT``).
* ``mariadb_tmpfs``: Optional tmpfs mount mapping (default ``None``).
* ``mariadb_env``: Optional extra container environment variables (default ``None``).
* ``mariadb_command``: Optional ``mariadbd`` flags or argument sequence (default ``None``, env ``MARIADB_COMMAND``).
* ``mariadb_platform``: Optional container platform override (default ``None``, env ``MARIADB_PLATFORM``).
* ``mariadb_init_sql``: Optional SQL statements or ``.sql`` paths run once per database (default ``None``).
* ``xdist_mariadb_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.

Version-specific fixtures are also available:

* ``mariadb_113_service``: MariaDB 11.3
* ``mariadb_114_service``: MariaDB 11.4 LTS
* ``mariadb_118_service``: MariaDB 11.8 LTS
* ``mariadb_122_service``: MariaDB 12.2 Rolling
* ``mariadb_123_service``: MariaDB 12.3 Rolling
* ``mariadb_130_service``: MariaDB 13.0 Rolling
* ``mariadb_131_service``: MariaDB 13.1 Rolling

Service API
-----------

.. automodule:: pytest_databases.docker.mariadb
   :members:
   :undoc-members:
   :show-inheritance:
