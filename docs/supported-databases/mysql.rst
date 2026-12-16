MySQL
=====

Integration with `MySQL <https://www.mysql.com/>`_

Installation
------------

The fixture provides a running MySQL service and validates availability with the container's bundled tools. Use the
service attributes with the MySQL client, ORM, or application configuration you normally use.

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

MySQL containers start with ``--performance-schema=ON`` by default and grant global privileges to ``mysql_user`` (or
use ``root`` directly when ``mysql_user`` is ``"root"``). Under ``pytest-xdist`` with the default ``"database"``
isolation level, workers share one container per version and connect to ``<mysql_database>_<worker>``. Custom
fixtures calling :func:`~pytest_databases.docker.mysql.provide_mysql_service` can pass extra ``mysqld`` ``command``
flags, ``env`` variables, ``host_port``, ``network``, ``network_aliases``, and one-shot ``init_sql`` statements or
``.sql`` files.

Streaming Read Replicas
-----------------------

Use ``mysql_replication_service`` (:class:`~pytest_databases.docker.mysql.MySQLReplicationService`) to test
read/write splitting and GTID replication lag without any third-party driver dependencies. Streaming replication targets
**MySQL 8.0.23+**, **8.4 LTS** (the default ``mysql_image`` is ``"mysql:8.4"``), and **9.x** using GTID
auto-positioning (``CHANGE REPLICATION SOURCE TO``, ``SOURCE_AUTO_POSITION=1``, ``GET_SOURCE_PUBLIC_KEY=1``,
``START REPLICA``) and ``performance_schema`` replication status tables; MySQL 5.6 and 5.7 are not supported.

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

The primary boots with ``--server-id=1 --gtid-mode=ON --enforce-gtid-consistency=ON --log-bin=mysql-bin``. The replica
boots with ``--server-id=2 --gtid-mode=ON --enforce-gtid-consistency=ON --read-only=ON`` and omits ``MYSQL_DATABASE``,
``MYSQL_USER``, and ``MYSQL_PASSWORD`` from its environment so schema and users arrive solely through primary binlog
replication with zero local GTID divergence. After ``START REPLICA``, the replica enables ``GLOBAL read_only = ON`` and
``GLOBAL super_read_only = ON`` so even the privileged ``mysql_user`` cannot write to the replica while replication
applier threads continue applying primary changes.

:class:`~pytest_databases.docker.mysql.MySQLReplicationService` exposes ``primary`` and ``replica``
(:class:`~pytest_databases.docker.mysql.MySQLService` instances with ``container_port=3306``), ``network`` (the
session-scoped container network name), ``replication_user``, ``replication_password``, ``root_password``, and
:meth:`~pytest_databases.docker.mysql.MySQLReplicationService.wait_for_sync`
(``wait_for_sync(*, timeout=15.0, user=None, password=None)``), which reads ``@@GLOBAL.gtid_executed`` on ``primary``
and blocks on ``WAIT_FOR_EXECUTED_GTID_SET`` on ``replica``.

Under ``pytest-xdist``, ``mysql_replication_service`` honors ``xdist_mysql_isolation_level``:

* ``"database"`` (the default): workers share one primary/replica container pair and session network while each worker
  connects to ``<mysql_database>_<worker>``.
* ``"server"``: each worker runs its own transient primary/replica pair and isolated network (with pinned port fixtures
  ignored under ``pytest-xdist`` workers so parallel workers never collide).

Pin host ports with ``mysql_replication_primary_port`` (env ``MYSQL_REPLICATION_PRIMARY_PORT``) and
``mysql_replication_replica_port`` (env ``MYSQL_REPLICATION_REPLICA_PORT``), or build custom replication fixtures with
:func:`~pytest_databases.docker.mysql.provide_mysql_replication_service`.

Available Fixtures
------------------

* ``mysql_service``: A fixture that provides a MySQL service (8.4 LTS).
* ``mysql_user``: The application user configured in the container (default: ``"app"``, env ``MYSQL_USER``).
* ``mysql_password``: The application user password configured in the container (default: ``"super-secret"``, env ``MYSQL_PASSWORD``).
* ``mysql_root_password``: The root password configured in the container (default: ``"super-secret"``, env ``MYSQL_ROOT_PASSWORD``).
* ``mysql_database``: The base database configured in the container (default: ``"db"``, env ``MYSQL_DATABASE``; ``<mysql_database>_<worker>`` under ``pytest-xdist`` ``"database"`` isolation).
* ``mysql_port``: Optional pinned host port for MySQL containers (default: ``None``, env ``MYSQL_PORT``).
* ``mysql_replication_primary_port``: Optional pinned host port for the primary container of ``mysql_replication_service`` (default: ``None``, env ``MYSQL_REPLICATION_PRIMARY_PORT``).
* ``mysql_replication_replica_port``: Optional pinned host port for the replica container of ``mysql_replication_service`` (default: ``None``, env ``MYSQL_REPLICATION_REPLICA_PORT``).
* ``mysql_replication_service``: Session fixture yielding a :class:`~pytest_databases.docker.mysql.MySQLReplicationService` primary and GTID streaming read-replica pair.
* ``mysql_platform``: Container platform for MySQL 5.6 and 5.7 (default: ``"linux/x86_64"``).
* ``xdist_mysql_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.

The following version-specific fixtures are also available:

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
