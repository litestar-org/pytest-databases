Dolt
====

Container fixtures for `Dolt <https://www.dolthub.com/>`_.

Dolt is a MySQL-compatible database with Git-style versioning for tables and data.

Installation
------------

The fixture starts Dolt and checks readiness with the container's bundled tools. Connect
using whichever MySQL client or ORM your app uses.

Usage Example
-------------

.. code-block:: python

    import mysql.connector
    from pytest_databases.docker.dolt import DoltService

    pytest_plugins = ["pytest_databases.docker.dolt"]

    def test(dolt_service: DoltService) -> None:
        with mysql.connector.connect(
            host=dolt_service.host,
            port=dolt_service.port,
            user=dolt_service.user,
            database=dolt_service.db,
            password=dolt_service.password,
        ) as conn, conn.cursor() as cursor:
            cursor.execute("select 1 as is_available")
            resp = cursor.fetchone()
            assert resp is not None and resp[0] == 1

Available Fixtures
------------------

* ``dolt_service``: Yields a :class:`~pytest_databases.docker.dolt.DoltService` container.
* ``dolt_image``: Container image (default ``"dolthub/dolt-sql-server:latest"``).
* ``dolt_platform``: Optional target platform override (default ``None`` for native multi-arch).
* ``dolt_user``: Application user (default ``"app"``, env ``DOLT_USER``).
* ``dolt_password``: Application user password (default ``"super-secret"``, env ``DOLT_PASSWORD``).
* ``dolt_root_password``: Root password (default ``"super-secret"``, env ``DOLT_ROOT_PASSWORD``).
* ``dolt_database``: Value passed as ``DOLT_DATABASE`` at container startup (default ``"db"``, env ``DOLT_DATABASE``). ``DoltService.db`` uses ``pytest_databases`` (or ``pytest_databases_<worker>`` under xdist ``"database"`` isolation).

Isolation Level
---------------

By default, ``dolt_service`` uses ``"database"`` isolation so workers share one server
with separate databases. Override ``xdist_dolt_isolation_level`` to return ``"server"``
for one container per worker:

.. code-block:: python

    import pytest


    @pytest.fixture(scope="session")
    def xdist_dolt_isolation_level():
        return "server"

Service API
-----------

.. automodule:: pytest_databases.docker.dolt
   :members:
   :undoc-members:
   :show-inheritance:
