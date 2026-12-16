PgBouncer
=========

Container fixtures for `PgBouncer <https://www.pgbouncer.org/>`_ fronting a running
:class:`~pytest_databases.docker.postgres.PostgresService` over an isolated session network
via ``ContainerService.ensure_network()``. The default image is ``edoburu/pgbouncer:v1.26.1-p1``.

Readiness uses a stdlib PostgreSQL ``SSLRequest`` probe over TCP. No PostgreSQL driver
is needed in the base package.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

Enable both the PostgreSQL and PgBouncer plugins in ``conftest.py``:

.. code-block:: python

   import psycopg
   from pytest_databases.docker.pgbouncer import PgBouncerService

   pytest_plugins = [
       "pytest_databases.docker.postgres",
       "pytest_databases.docker.pgbouncer",
   ]


   def test_pgbouncer_transaction_pool(pgbouncer_transaction_service: PgBouncerService) -> None:
       with psycopg.connect(pgbouncer_transaction_service.uri, autocommit=True) as conn:
           assert conn.execute("SELECT 1").fetchone() == (1,)

Available Fixtures
------------------

* ``pgbouncer_image``: Container image (default ``edoburu/pgbouncer:v1.26.1-p1``, env ``PGBOUNCER_IMAGE``).
* ``pgbouncer_pool_mode``: Pool mode for ``pgbouncer_service`` (default ``"transaction"``, env ``PGBOUNCER_POOL_MODE``).
* ``pgbouncer_port``: Optional pinned host TCP port (env ``PGBOUNCER_PORT``).
* ``pgbouncer_service``: :class:`~pytest_databases.docker.pgbouncer.PgBouncerService` using ``pgbouncer_pool_mode``.
* ``pgbouncer_transaction_service``: PgBouncer service in ``"transaction"`` pool mode.
* ``pgbouncer_statement_service``: PgBouncer service in ``"statement"`` pool mode.

Service API
-----------

.. automodule:: pytest_databases.docker.pgbouncer
   :members:
   :show-inheritance:
