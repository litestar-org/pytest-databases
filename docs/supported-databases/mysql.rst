MySQL
=====

Container fixtures for `MySQL <https://www.mysql.com/>`_.

Installation
------------

The fixture starts MySQL and checks readiness with the container's bundled tools. Connect
using whichever MySQL client or ORM your app uses.

Usage Example
-------------

.. code-block:: python

    import mysql.connector
    from pytest_databases.docker.mysql import MySQLService

    pytest_plugins = ["pytest_databases.docker.mysql"]

    def test(mysql_service: MySQLService) -> None:
        with mysql.connector.connect(
            host=mysql_service.host,
            port=mysql_service.port,
            user=mysql_service.user,
            database=mysql_service.db,
            password=mysql_service.password,
        ) as conn, conn.cursor() as cursor:
            cursor.execute("select 1 as is_available")
            resp = cursor.fetchone()
            assert resp is not None and resp[0] == 1
        exit_code, output = mysql_service.exec_sql("SELECT DATABASE()")
        assert exit_code == 0
        assert output.strip().decode() == mysql_service.db

Containers start with ``--performance-schema=ON`` and grant global privileges to
``mysql_user``. When ``mysql_user`` is ``"root"``, the fixture connects as ``root``.
Under ``pytest-xdist`` with default ``"database"`` isolation, workers share one
container per version and use ``<mysql_database>_<worker>``.

Custom fixtures calling :func:`~pytest_databases.docker.mysql.provide_mysql_service`
accept ``command``, ``env``, ``shm_size``, ``mem_limit``, ``tmpfs``, ``timeout``,
``host_port``, ``network``, ``network_aliases``, and one-shot ``init_sql``.

Streaming Read Replicas
-----------------------

Use ``mysql_replication_service`` to test read/write splitting and GTID lag without
extra drivers. It targets **MySQL 8.0.23+**, **8.4 LTS** (default ``mysql:8.4``), and
**9.x**. MySQL 5.6 and 5.7 are not supported.

Replication uses GTID auto-positioning (``SOURCE_AUTO_POSITION=1`` and
``GET_SOURCE_PUBLIC_KEY=1``) and ``performance_schema`` status tables.

.. code-block:: python

    from pytest_databases.docker.mysql import MySQLReplicationService

    pytest_plugins = ["pytest_databases.docker.mysql"]


    def test_mysql_streaming_replication(
        mysql_replication_service: MySQLReplicationService,
    ) -> None:
        create_code, _ = mysql_replication_service.primary.exec_sql(
            "CREATE TABLE items (id INT PRIMARY KEY, name VARCHAR(64)); "
            "INSERT INTO items (id, name) VALUES (1, 'widget');",
        )
        assert create_code == 0

        mysql_replication_service.wait_for_sync()

        read_code, output = mysql_replication_service.replica.exec_sql(
            "SELECT name FROM items WHERE id = 1",
        )
        assert read_code == 0
        assert output.strip() == b"widget"

        write_code, _ = mysql_replication_service.replica.exec_sql(
            "INSERT INTO items (id, name) VALUES (2, 'blocked')",
        )
        assert write_code != 0

The primary starts with ``--server-id=1``, ``--gtid-mode=ON``,
``--enforce-gtid-consistency=ON``, and ``--log-bin=mysql-bin``. The replica starts with
``--server-id=2``, GTID flags, and ``--read-only=ON``. It omits ``MYSQL_DATABASE``,
``MYSQL_USER``, and ``MYSQL_PASSWORD`` so schema and users arrive only through the
binlog.

After ``START REPLICA``, the replica sets ``read_only = ON`` and
``super_read_only = ON``. Even ``mysql_user`` cannot write to the replica while the
applier threads apply primary changes.

:class:`~pytest_databases.docker.mysql.MySQLReplicationService` exposes ``primary`` and
``replica`` as :class:`~pytest_databases.docker.mysql.MySQLService` instances on port
``3306``. It also exposes ``network``, ``replication_user``, ``replication_password``,
and ``root_password``. Call
:meth:`~pytest_databases.docker.mysql.MySQLReplicationService.wait_for_sync` (default
``timeout=15.0``) to wait until ``replica`` runs the primary's ``gtid_executed`` set.

Under ``pytest-xdist``, ``mysql_replication_service`` honors
``xdist_mysql_isolation_level``:

* ``"database"`` (default): workers share one primary/replica pair and network. Each
  worker connects to ``<mysql_database>_<worker>``.
* ``"server"``: each worker gets its own transient primary/replica pair and network.
  Pinned port fixtures are ignored under xdist workers so ports do not collide.

Pin host ports with ``mysql_replication_primary_port`` and
``mysql_replication_replica_port``. Build custom replication fixtures with
:func:`~pytest_databases.docker.mysql.provide_mysql_replication_service`.

Available Fixtures
------------------

* ``mysql_service``: Default MySQL service (8.4 LTS).
* ``mysql_image``: Container image (default ``"mysql:8.4"``, env ``MYSQL_IMAGE`` or ``MYSQL_VERSION``).
* ``mysql_user``: Application user (default ``"app"``, env ``MYSQL_USER``).
* ``mysql_password``: Application user password (default ``"super-secret"``, env ``MYSQL_PASSWORD``).
* ``mysql_root_password``: Root password (default ``"super-secret"``, env ``MYSQL_ROOT_PASSWORD``).
* ``mysql_database``: Base database name (default ``"db"``, env ``MYSQL_DATABASE``; ``<mysql_database>_<worker>`` under xdist ``"database"`` isolation).
* ``mysql_port``: Optional pinned host port (default ``None``, env ``MYSQL_PORT``).
* ``mysql_startup_timeout``: Startup timeout in seconds (default ``120``, env ``MYSQL_STARTUP_TIMEOUT``).
* ``mysql_shm_size``: Optional ``/dev/shm`` size such as ``"256m"`` (default ``None``, env ``MYSQL_SHM_SIZE``).
* ``mysql_mem_limit``: Optional memory limit such as ``"1g"`` (default ``None``, env ``MYSQL_MEM_LIMIT``).
* ``mysql_tmpfs``: Optional tmpfs mount mapping (default ``None``).
* ``mysql_env``: Optional extra container environment variables (default ``None``).
* ``mysql_command``: Optional ``mysqld`` flags or argument sequence for standalone and versioned containers (default ``None``, env ``MYSQL_COMMAND``; not applied to ``mysql_replication_service``).
* ``mysql_init_sql``: Optional SQL statements or ``.sql`` paths run once per database (default ``None``).
* ``mysql_replication_primary_port``: Optional pinned host port for the replication primary (default ``None``, env ``MYSQL_REPLICATION_PRIMARY_PORT``).
* ``mysql_replication_replica_port``: Optional pinned host port for the replication replica (default ``None``, env ``MYSQL_REPLICATION_REPLICA_PORT``).
* ``mysql_replication_service``: Session fixture yielding a :class:`~pytest_databases.docker.mysql.MySQLReplicationService` primary and GTID replica pair.
* ``mysql_platform``: Container platform for MySQL 5.6 and 5.7 (default ``"linux/x86_64"``).
* ``xdist_mysql_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.

Version-specific fixtures are also available:

* ``mysql_56_service``: MySQL 5.6
* ``mysql_57_service``: MySQL 5.7
* ``mysql_8_service``: MySQL 8.0
* ``mysql_84_service``: MySQL 8.4 LTS
* ``mysql_96_service``: MySQL 9.6 Innovation
* ``mysql_97_service``: MySQL 9.7 Innovation
* ``mysql_2610_service``: MySQL 26.10 Innovation

Service API
-----------

.. automodule:: pytest_databases.docker.mysql
   :members:
   :undoc-members:
   :show-inheritance:
