SAP SQL Anywhere
================

Container fixtures for `SAP SQL Anywhere <https://www.sap.com/products/technology-platform/sql-anywhere.html>`_.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install ``sqlanydb`` if your tests connect from the host. Readiness uses a TCP probe
and the container's ``dbisqlc`` client, so no driver is needed to start the service.
The ``sqlanywhere_client_libs`` fixture extracts SAP's native client libraries from the
container for ``sqlanydb``.

Usage Example
-------------

.. code-block:: python

   import sqlanydb
   from pytest_databases.docker.sqlanywhere import SQLAnywhereService

   pytest_plugins = ["pytest_databases.docker.sqlanywhere"]


   def test_sqlanywhere_connection(
       sqlanywhere_service: SQLAnywhereService,
       sqlanywhere_client_libs: object,
   ) -> None:
       del sqlanywhere_client_libs
       conn = sqlanydb.connect(
           uid=sqlanywhere_service.user,
           pwd=sqlanywhere_service.password,
           eng=sqlanywhere_service.server_name,
           dbn=sqlanywhere_service.database,
           host=f"{sqlanywhere_service.host}:{sqlanywhere_service.port}",
       )
       with conn.cursor() as cur:
           cur.execute("SELECT 1")
           res = cur.fetchone()[0]
           assert res == 1

Parallel Execution
------------------

Only ``server`` isolation is supported. Each ``pytest-xdist`` worker starts its own
container (``sqlanywhere_<worker>``). Returning ``database`` from
``xdist_sqlanywhere_isolation_level`` raises ``ValueError`` because the default image
serves one database file.

The default image serves the ``demo`` database on server ``demo`` as ``dba`` / ``sql``.
Overriding the credential or database fixtures changes only how the fixture connects.
Use an image that matches those values.

Available Fixtures
------------------

* ``sqlanywhere_image``: Docker image tag (default ``jaschweder/sybase:latest``, env ``SQLANYWHERE_IMAGE``).
* ``sqlanywhere_user``: Login user (default ``dba``, env ``SQLANYWHERE_USER``).
* ``sqlanywhere_password``: Login password (default ``sql``, env ``SQLANYWHERE_PASSWORD``).
* ``sqlanywhere_database``: Database name (default ``demo``, env ``SQLANYWHERE_DATABASE``).
* ``sqlanywhere_server``: Server or engine name (default ``demo``, env ``SQLANYWHERE_SERVER``).
* ``sqlanywhere_startup_timeout``: Startup timeout in seconds (default ``60``, env ``SQLANYWHERE_STARTUP_TIMEOUT``).
* ``xdist_sqlanywhere_isolation_level``: Worker isolation mode (default and only supported value: ``server``).
* ``sqlanywhere_service``: Yields a :class:`~pytest_databases.docker.sqlanywhere.SQLAnywhereService` container.
* ``sqlanywhere_client_libs``: Extracts ``lib64`` and ``res`` from the container, preloads them, and sets ``SQLANY16`` and ``SQLANY_API_DLL``. Restores both variables at session end.

Service API
-----------

.. automodule:: pytest_databases.docker.sqlanywhere
   :members:
   :undoc-members:
   :show-inheritance:
