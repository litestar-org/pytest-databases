Doltgres
========

Container fixtures for `Doltgres <https://www.dolthub.com/blog/2023-11-01-announcing-doltgresql/>`_ using the `dolthub/doltgresql Docker image <https://hub.docker.com/r/dolthub/doltgresql>`_.

Doltgres is a PostgreSQL-compatible database with Git-style versioning for tables and
schemas.

Installation
------------

The fixture starts Doltgres and checks readiness with the container's bundled ``psql``
CLI. No Python driver is needed to start the service:

.. code-block:: bash

    pip install pytest-databases

Usage Example
-------------

.. code-block:: python

    import psycopg
    from pytest_databases.docker.doltgres import DoltgresService

    pytest_plugins = ["pytest_databases.docker.doltgres"]


    def test_doltgres(doltgres_service: DoltgresService) -> None:
        with psycopg.connect(
            host=doltgres_service.host,
            port=doltgres_service.port,
            user=doltgres_service.user,
            password=doltgres_service.password,
            dbname=doltgres_service.database,
        ) as conn:
            row = conn.execute("SELECT 1").fetchone()
            assert row is not None and row[0] == 1

Available Fixtures
------------------

* ``doltgres_service``: Yields a :class:`~pytest_databases.docker.doltgres.DoltgresService` container.
* ``doltgres_image``: Container image (default ``"dolthub/doltgresql:latest"``, env ``DOLTGRES_IMAGE``).
* ``doltgres_user``: Application user (default ``"doltgres"``, env ``DOLTGRES_USER``).
* ``doltgres_password``: Application user password (default ``"super-secret"``, env ``DOLTGRES_PASSWORD``).
* ``doltgres_root_password``: ``postgres`` superuser password (default ``"super-secret"``, env ``DOLTGRES_ROOT_PASSWORD``).
* ``doltgres_database``: Initial database name (default ``"pytest_databases"``, env ``DOLTGRES_DATABASE``).
* ``doltgres_port``: Optional pinned host port (default ``None``, env ``DOLTGRES_PORT``).

Isolation Level
---------------

By default, ``doltgres_service`` uses ``"database"`` isolation so workers share one
server with separate databases. Override ``xdist_doltgres_isolation_level`` to return
``"server"`` for one container per worker:

.. code-block:: python

    import pytest


    @pytest.fixture(scope="session")
    def xdist_doltgres_isolation_level():
        return "server"

Service API
-----------

.. automodule:: pytest_databases.docker.doltgres
   :members:
   :undoc-members:
   :show-inheritance:
