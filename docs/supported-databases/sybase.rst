Sybase ASE
==========

Container fixtures for `SAP Sybase Adaptive Server Enterprise (ASE) <https://www.sap.com/products/technology-platform/sybase-ase.html>`_.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install ``pymssql`` (built with FreeTDS TDS 5.0) if your tests connect from the host.
Readiness uses a TCP probe and the container's ``isql`` client, so no driver is needed
to start the service.

Usage Example
-------------

.. code-block:: python

   import pymssql
   from pytest_databases.docker.sybase import SybaseService

   pytest_plugins = ["pytest_databases.docker.sybase"]


   def test_sybase_freetds_alias(sybase_service: SybaseService, sybase_freetds_alias: str) -> None:
       with pymssql.connect(
           server=sybase_freetds_alias,
           user=sybase_service.user,
           password=sybase_service.password,
           database=sybase_service.database,
           autocommit=True,
       ) as conn, conn.cursor() as cur:
           cur.execute("SELECT 1")
           res = cur.fetchone()[0]
           assert res == 1

FreeTDS 5.0 Client Configuration
--------------------------------

FreeTDS builds targeting TDS 7.x need ``tds version = 5.0`` to talk to SAP ASE.
``sybase_freetds_alias`` writes a server block via
:meth:`~pytest_databases.docker.sybase.SybaseService.write_freetds_conf`. It keeps
existing ``FREETDSCONF`` sections and leaves ``[global]`` unchanged. The fixture sets
``FREETDSCONF`` for the session and restores it at teardown.

Parallel Execution
------------------

Under default ``database`` isolation, xdist workers share one container and get
separate databases. Names use ``<sybase_database>_<worker>`` (or ``pytestdb_<worker>``
when ``sybase_database`` is ``master``) and must be 30 characters or fewer.

Each database gets a 48 MB ``<database>_dev`` device next to ``master`` because
``master`` lacks free space for a copy of ``model``. Under ``server`` isolation, each
worker starts its own container and uses ``sybase_database``.

``exec_isql`` and ``SybaseService.exec_sql`` run ``isql --retserverror -b`` against
``127.0.0.1:5000`` inside the container. They return a non-zero exit code for server
errors of severity 11 or higher.

Set ``SYBASE_ENABLE_MONITORING=1`` (or override ``sybase_enable_monitoring`` to
``True``) to run :func:`~pytest_databases.docker.sybase.configure_sybase_monitoring`
once. It enables ASE ``mon*`` MDA parameters and grants ``mon_role`` to non-``sa``
logins. Custom fixtures calling
:func:`~pytest_databases.docker.sybase.provide_sybase_service` accept ``host_port``,
``shm_size``, ``mem_limit``, ``tmpfs``, ``env``, ``command``, ``platform``, and
one-shot ``init_sql``.

Available Fixtures
------------------

* ``sybase_image``: Docker image tag (default ``datagrip/sybase:16.0``, env ``SYBASE_IMAGE``).
* ``sybase_user``: Login user (default ``sa``, env ``SYBASE_USER``).
* ``sybase_password``: Login password (default ``myPassword``, env ``SYBASE_PASSWORD``). The default image fixes ``sa`` to ``myPassword``.
* ``sybase_database``: Database name (default ``master``, env ``SYBASE_DATABASE``). Any value other than ``master`` is created at startup.
* ``sybase_port``: Optional pinned host port (default ``None``, env ``SYBASE_PORT``).
* ``sybase_shm_size``: Optional ``/dev/shm`` size such as ``"256m"`` (default ``None``, env ``SYBASE_SHM_SIZE``).
* ``sybase_mem_limit``: Optional memory limit such as ``"1g"`` (default ``None``, env ``SYBASE_MEM_LIMIT``).
* ``sybase_tmpfs``: Optional tmpfs mount mapping (default ``None``).
* ``sybase_env``: Optional extra container environment variables (default ``None``).
* ``sybase_command``: Optional command override or argument list (default ``None``, env ``SYBASE_COMMAND``).
* ``sybase_platform``: Optional target platform such as ``"linux/amd64"`` (default ``None``, env ``SYBASE_PLATFORM``).
* ``sybase_enable_monitoring``: Enable SAP ASE ``mon*`` MDA tables at startup (default ``False``, env ``SYBASE_ENABLE_MONITORING``).
* ``sybase_startup_timeout``: Startup timeout in seconds (default ``300``, env ``SYBASE_STARTUP_TIMEOUT``).
* ``xdist_sybase_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.
* ``sybase_service``: Yields a :class:`~pytest_databases.docker.sybase.SybaseService` container.
* ``sybase_freetds_alias``: Session server alias configured in ``FREETDSCONF`` with ``tds version = 5.0``.

Service API
-----------

.. automodule:: pytest_databases.docker.sybase
   :members:
   :undoc-members:
   :show-inheritance:
