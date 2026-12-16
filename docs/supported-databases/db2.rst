IBM Db2
=======

Container fixtures for `IBM Db2 Community Edition <https://www.ibm.com/products/db2-database>`_
using ``icr.io/db2_community/db2:12.1.6.0``. Readiness and worker database setup run
through the container's ``db2`` CLI, so ``ibm-db`` is not required in the base package.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install ``ibm-db`` or your preferred Db2 driver if your tests connect from the host.

Docker Image & Runtime Capabilities
-----------------------------------

The default image is ``icr.io/db2_community/db2:12.1.6.0`` on container port ``50000``.
Db2 allocates large SysV IPC semaphores at startup, so ``db2_service`` runs with
``privileged=True`` and defaults ``db2_ipc_mode`` to ``"host"``. Set ``DB2_IPC_MODE=""``
(or override ``db2_ipc_mode`` to ``None``) if you use isolated IPC namespaces with
larger ``sysctls``. Sample databases are disabled (``SAMPLEDB="false"``,
``AUTOCONFIG="false"``) for faster startup.

Storage with 4096-byte logical sectors (such as overlay2 on 4Kn or dm-crypt) makes
Db2's direct I/O fail with ``SQL0293N``. By default, ``db2_service`` patches the setup
script to set ``DB2_4K_DEVICE_SUPPORT=ON`` and ``DB2_DIRECT_IO=NO`` before ``db2start``.

If the initial database is still missing (``SQL1013N`` or SQLSTATE ``42705``), the
recovery path runs once under host and container locks. It restarts Db2 with those
registry settings and creates the database. Both settings also work on 512-byte
storage. Override ``db2_4k_device_support`` to ``False`` (or set
``DB2_4K_DEVICE_SUPPORT=off``) to keep the image default.

Startup fails fast with ``RuntimeError`` on fatal errors such as ``SQL1042C``,
``SQL5005C``, ``SQL1084C``, ``SQL1220C``, or non-transient ``SQLSTATE=57019``.

``Db2Service.exec_sql`` runs statements through the in-container ``db2`` CLI. Exit codes
``0`` through ``3`` count as success (``1`` means no rows, ``2`` means warnings) and
include warning text in the output. Exit codes ``4`` and above raise ``RuntimeError``.

``db2_activate_database`` defaults to ``True`` and runs ``db2 activate database`` via
:func:`~pytest_databases.docker.db2.activate_db2_database` so ``MON_GET_*`` metrics
survive short-lived disconnects. Custom fixtures calling
:func:`~pytest_databases.docker.db2.provide_db2_service` accept ``registry_vars``,
``env``, ``host_port``, ``ipc_mode``, ``volumes``, ``shm_size``, ``mem_limit``,
``tmpfs``, ``platform``, and one-shot ``init_sql``.

.. note::

   Db2 database names are limited to 8 characters. Both ``db2_dbname`` (default
   ``pytestdb``) and xdist names (``ptdb_0``, ``ptdb_1``, ...) enforce that limit. Under
   xdist ``"database"`` isolation, worker ``0`` uses ``DBNAME=ptdb_0`` directly from
   startup. Additional workers create ``ptdb_<n>`` under a cross-worker lock.

Usage Example
-------------

.. code-block:: python

   from pytest_databases.docker.db2 import Db2Service

   pytest_plugins = ["pytest_databases.docker.db2"]


   def test_db2_query(db2_service: Db2Service) -> None:
       output = db2_service.exec_sql("SELECT 1 FROM SYSIBM.SYSDUMMY1")
       assert "1" in output
       assert db2_service.connection_config["database"] == db2_service.db_name
       assert "PROTOCOL=TCPIP;" in db2_service.dsn

Available Fixtures
------------------

* ``db2_image``: Container image (default ``icr.io/db2_community/db2:12.1.6.0``, env ``DB2_IMAGE``).
* ``db2_dbname``: 8-character database name (default ``pytestdb``, env ``DB2_DBNAME``).
* ``db2_username``: Instance owner username (default ``db2inst1``, env ``DB2_USER``).
* ``db2_password``: Instance owner password (default ``pytest_db2_pwd``, env ``DB2_PASSWORD``).
* ``db2_port``: Optional pinned host port for Db2 port ``50000`` (default ``None``, env ``DB2_PORT``).
* ``db2_startup_timeout``: Startup timeout in seconds (default ``600``, env ``DB2_STARTUP_TIMEOUT``).
* ``db2_4k_device_support``: Apply ``DB2_4K_DEVICE_SUPPORT=ON`` and ``DB2_DIRECT_IO=NO`` (default ``True``, env ``DB2_4K_DEVICE_SUPPORT``).
* ``db2_activate_database``: Activate the database so ``MON_GET_*`` metrics persist across disconnects (default ``True``, env ``DB2_ACTIVATE_DATABASE``).
* ``db2_ipc_mode``: Container IPC mode (default ``"host"``, env ``DB2_IPC_MODE``; set ``""`` or ``None`` to disable).
* ``db2_volumes``: Optional volume mount mapping or sequence (default ``None``).
* ``db2_shm_size``: Optional ``/dev/shm`` size such as ``"1g"`` (default ``None``, env ``DB2_SHM_SIZE``).
* ``db2_mem_limit``: Optional memory limit such as ``"4g"`` (default ``None``, env ``DB2_MEM_LIMIT``).
* ``db2_tmpfs``: Optional tmpfs mount mapping (default ``None``).
* ``db2_env``: Optional extra container environment variables (default ``None``).
* ``db2_platform``: Optional target platform such as ``"linux/amd64"`` (default ``None``, env ``DB2_PLATFORM``).
* ``xdist_db2_isolation_level``: ``"database"`` (default, shared container with ``ptdb_<n>`` databases) or ``"server"`` (one transient container per worker).
* ``db2_service``: Yields a :class:`~pytest_databases.docker.db2.Db2Service` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.db2
   :members:
   :undoc-members:
   :show-inheritance:
