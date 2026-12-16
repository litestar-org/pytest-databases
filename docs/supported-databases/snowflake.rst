Snowflake (Embucket)
====================

Container fixtures for `Embucket <https://github.com/embucket/embucket>`_, a Snowflake-compatible SQL and Apache Iceberg
engine. The default image is ``embucket/embucket:0.2.2`` on HTTP port ``3000``. Readiness checks, login, and SQL
queries use the Python standard library, so ``snowflake-connector-python`` is not required.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install ``snowflake-connector-python`` separately if your app uses the Snowflake Python connector.

Usage Example
-------------

Embucket requires a login. ``SnowflakeService.query()`` logs in through ``/session/v1/login-request`` on first use and
caches the token. It sends SQL to ``/queries/v1/query-request`` using ``snowflake_database`` and ``snowflake_schema``.
Pass ``SnowflakeService.connection_kwargs`` to ``snowflake.connector.connect``:

.. code-block:: python

   from pytest_databases.docker.snowflake import SnowflakeService

   pytest_plugins = ["pytest_databases.docker.snowflake"]


   def test_snowflake(snowflake_service: SnowflakeService) -> None:
       response = snowflake_service.query("SELECT 1")
       assert response["success"] is True
       assert response["data"]["rowset"] == [["1"]]
       assert snowflake_service.connection_kwargs["protocol"] == "http"

``query()`` raises ``RuntimeError`` with the emulator message when a statement fails. By default,
``snowflake_wire_compat`` (env ``SNOWFLAKE_WIRE_COMPAT``, default ``True``) runs a loopback REST v1 proxy in front of
Embucket. It decompresses gzip requests, fills positional ``?`` bindings, and turns non-``None`` ``rowset`` cells into
strings (such as ``[["1"]]``) for ``snowflake-connector-python``.

Set ``SNOWFLAKE_WIRE_COMPAT=0`` to connect to the raw Embucket port directly (where rows stay typed, such as
``[[1]]``). You can also override ``snowflake_wire_compat`` to ``False`` and pass ``wire_compat=False`` to
``provide_snowflake_service``.

The container logs in with ``snowflake_user`` and ``snowflake_password`` (``AUTH_DEMO_USER`` and
``AUTH_DEMO_PASSWORD``). Its in-memory volume seeds ``embucket`` (or ``snowflake_database`` in single-process and
``"server"`` modes). Data is lost when the container restarts.

Isolation
---------

With default ``"database"`` isolation, all ``pytest-xdist`` workers share one container. Each worker gets its own
database (``<db>_<worker>``, default ``embucket_<worker>``) and schema (``public_<worker>``, or ``SNOWFLAKE_SCHEMA`` if
set).

A per-container file lock serializes ``CREATE DATABASE IF NOT EXISTS`` and ``CREATE SCHEMA IF NOT EXISTS`` before the
fixture yields. Unqualified tables in ``query()`` resolve to that worker's database and schema. With ``"server"``
isolation, each worker starts a ``snowflake_<worker>`` container and uses unsuffixed database and schema names.

Available Fixtures
------------------

* ``snowflake_image``: Container image (default ``embucket/embucket:0.2.2``, env ``SNOWFLAKE_IMAGE``).
* ``snowflake_user``: Login user name (default ``embucket``, env ``SNOWFLAKE_USER``).
* ``snowflake_password``: Login password (default ``embucket``, env ``SNOWFLAKE_PASSWORD``).
* ``snowflake_account``: Account identifier (default ``embucket``, env ``SNOWFLAKE_ACCOUNT``).
* ``snowflake_database``: Database name (default ``embucket``, env ``SNOWFLAKE_DATABASE``). Appends ``_<worker>`` under
  xdist ``"database"`` isolation.
* ``snowflake_schema``: Schema name (default ``public``, env ``SNOWFLAKE_SCHEMA``). Uses ``public_<worker>`` under
  xdist ``"database"`` isolation when unset.
* ``snowflake_warehouse``: Warehouse name (default ``embucket``, env ``SNOWFLAKE_WAREHOUSE``).
* ``snowflake_role``: Role name (default ``sysadmin``, env ``SNOWFLAKE_ROLE``).
* ``snowflake_wire_compat``: Enable the loopback REST v1 compatibility proxy (default ``True``, env
  ``SNOWFLAKE_WIRE_COMPAT``).
* ``snowflake_port``: Optional pinned host TCP port for port ``3000`` (default ``None``, env ``SNOWFLAKE_PORT``).
* ``snowflake_startup_timeout``: Startup timeout in seconds (default ``90``, env ``SNOWFLAKE_STARTUP_TIMEOUT``).
* ``snowflake_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``snowflake_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env
  ``SNOWFLAKE_MEM_LIMIT``).
* ``snowflake_env``: Optional extra container environment variables (default ``None``).
* ``snowflake_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env
  ``SNOWFLAKE_PLATFORM``).
* ``xdist_snowflake_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.
* ``snowflake_service``: Yields a :class:`~pytest_databases.docker.snowflake.SnowflakeService` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.snowflake
   :members:
   :undoc-members:
   :show-inheritance:
