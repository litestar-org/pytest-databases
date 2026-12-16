Oracle
======

Container fixtures for `Oracle AI Database <https://www.oracle.com/database/>`_ (18c
XE and 26ai Free) and Oracle Autonomous AI Database Free (``adb-free:latest-26ai``).

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install ``oracledb`` in your project if your tests connect from the host. The fixtures
check readiness using ``sqlplus`` inside the container, so ``oracledb`` is not required
in the base package.

Usage Example
-------------

.. code-block:: python

   import oracledb
   from pytest_databases.docker.oracle import OracleService

   pytest_plugins = ["pytest_databases.docker.oracle"]


   def test(oracle_service: OracleService) -> None:
       conn = oracledb.connect(
           user=oracle_service.user,
           password=oracle_service.password,
           service_name=oracle_service.service_name,
           host=oracle_service.host,
           port=oracle_service.port,
       )
       with conn.cursor() as cur:
           cur.execute("SELECT 1 FROM dual")
           res = cur.fetchone()[0]
           assert res == 1

Autonomous AI Database Free (26ai)
----------------------------------

``oracle_adb_service`` starts
``container-registry.oracle.com/database/adb-free:latest-26ai``. It exposes four ports:
``1521`` (TLS), ``1522`` (mTLS), ``8443`` (ORDS, APEX, and SQL Developer Web), and
``27017`` (MongoDB API).

During startup, the fixture creates the test user via ``ADMIN`` on the ``DATA``
tablespace with ``DWROLE``. It then REST-enables the schema with ``ORDS.ENABLE_SCHEMA``
and extracts the wallet to ``oracle_adb_service.wallet_dir``. Both ``tnsnames.ora`` and
``sqlnet.ora`` are rewritten for the mapped host and ports.

User provisioning or ORDS errors fail the fixture with the SQL*Plus output. An unknown
``oracle_adb_workload_type`` raises ``ValueError``. The container runs with
``SYS_ADMIN`` and no devices by default; override ``oracle_adb_devices`` (for example
``["/dev/fuse"]``) when the runtime host provides them.

The image sets ``filesystemio_options`` to direct I/O. That fails on storage with
4096-byte logical sectors (such as overlay2 on 4Kn or dm-crypt), raising ``ORA-27072``,
``ORA-00202``, and ``ORA-01034``.

``oracle_adb_service`` rewrites the server parameter file to
``filesystemio_options='NONE'`` before the database starts. It round-trips the file
with ``CREATE PFILE FROM SPFILE`` and ``CREATE SPFILE FROM PFILE`` inside the container.
``NONE`` also works on 512-byte storage. Override ``oracle_adb_filesystemio_options`` to
pick another value, or return ``None`` to keep the image default:

.. code-block:: python

   import pytest


   @pytest.fixture(scope="session")
   def oracle_adb_filesystemio_options() -> str | None:
       return None

The wallet and endpoints are available on the service:

.. code-block:: python

   from pathlib import Path
   from pytest_databases.docker.oracle import OracleADBService, parse_tnsnames

   pytest_plugins = ["pytest_databases.docker.oracle"]


   def test_adb_wallet_and_endpoints(oracle_adb_service: OracleADBService, tmp_path: Path) -> None:
       assert oracle_adb_service.wallet_dir is not None
       assert oracle_adb_service.mtls_alias is not None
       assert oracle_adb_service.ca_cert_path is not None
       assert oracle_adb_service.ords_url.startswith("https://")
       assert oracle_adb_service.apex_url.endswith("/ords/apex")
       assert oracle_adb_service.sql_developer_url.endswith("/ords/sql-developer")
       assert "authMechanism=PLAIN" in oracle_adb_service.mongo_uri
       entries = parse_tnsnames((oracle_adb_service.wallet_dir / "tnsnames.ora").read_text(encoding="utf-8"))
       assert oracle_adb_service.mtls_alias in entries
       wallet_zip = oracle_adb_service.build_wallet_zip(
           tmp_path / "wallet.zip",
           wallet_password=oracle_adb_service.password,
       )
       assert wallet_zip.is_file()

These wallet helpers handle mTLS setup:

* :attr:`~pytest_databases.docker.oracle.OracleADBService.mtls_alias` selects the
  ``TCPS`` alias whose ``service_name`` matches the service. If none matches, it checks
  ``<stem>_tp``, ``<stem>_low``, and ``<stem>_high``, then any ``*_tp``, ``*_low``, or
  ``*_high`` alias, and finally the first ``TCPS`` entry.
* :attr:`~pytest_databases.docker.oracle.OracleADBService.mtls_connection_config`
  returns keyword arguments for ``oracledb.connect(**...)``: ``user``, ``password``,
  ``dsn``, ``config_dir``, ``wallet_location``, and ``wallet_password``.
* :meth:`~pytest_databases.docker.oracle.OracleADBService.build_wallet_zip` archives
  host-mapped wallet files. It includes ``cwallet.sso`` when ``include_sso=True``. When
  ``ewallet.p12`` is missing and ``cryptography`` is installed, it builds ``ewallet.p12``
  from ``ewallet.pem``; otherwise it omits ``ewallet.p12``.

To connect over mTLS with the extracted wallet:

.. code-block:: python

   import oracledb
   from pytest_databases.docker.oracle import OracleADBService


   def test_adb_mtls_connection(oracle_adb_service: OracleADBService) -> None:
       with oracledb.connect(**oracle_adb_service.mtls_connection_config) as conn:
           with conn.cursor() as cur:
               cur.execute("SELECT 1 FROM dual")
               assert cur.fetchone()[0] == 1

Parallel Execution
------------------

``xdist_oracle_isolation_level`` defaults to ``"database"``. Under ``pytest-xdist``,
workers share one container per flavor (``oracle26ai``, ``oracle18c``, and
``oracle_adb``) and one pluggable database. Each worker gets its own schema user named
``<oracle_user>_<worker>`` (for example ``app_0`` and ``app_1``).

Both single-process and xdist runs provision the user via
:func:`~pytest_databases.docker.oracle.ensure_oracle_user` under a file lock. Users get
``CONNECT``, ``RESOURCE``, and ``DBA`` roles plus ``QUOTA UNLIMITED ON USERS``.
Existing users tolerate ``ORA-01920`` and retry transient startup or lock errors.

Because workers share one pluggable database under ``"database"`` isolation, PDB-wide
state is also shared. Override ``xdist_oracle_isolation_level`` to ``"server"`` to
isolate public synonyms, ``ALTER SYSTEM`` changes, and listener sessions.

:meth:`~pytest_databases.docker.oracle.OracleService.exec_sql`,
:func:`~pytest_databases.docker.oracle.exec_oracle_sql`, and
:func:`~pytest_databases.docker.oracle.exec_sqlplus` run SQL or PL/SQL through
in-container ``sqlplus``. Pass ``cdb_root=True`` to target ``CDB$ROOT`` via OS auth.
Custom fixtures calling :func:`~pytest_databases.docker.oracle.provide_oracle_service`
or :func:`~pytest_databases.docker.oracle.provide_oracle_adb_service` accept
``host_port``, ``env``, ``volumes``, ``shm_size``, ``mem_limit``, ``tmpfs``,
``platform``, and one-shot ``init_sql``.

Opening many unpooled connections (for example SQLAlchemy ``NullPool`` without retry
settings) can exhaust TNS listener handlers with ``ORA-12516`` (``DPY-6000``). Fix that
in either of two ways:

1. Use connection pooling, or set ``retry_count`` and ``retry_delay`` on ``oracledb``
   connections so transient refusals retry.
2. Override ``xdist_oracle_isolation_level`` to ``"server"`` so each worker runs its own
   container and listener (with higher memory and startup cost):

.. code-block:: python

   import pytest
   from pytest_databases.types import XdistIsolationLevel


   @pytest.fixture(scope="session")
   def xdist_oracle_isolation_level() -> XdistIsolationLevel:
       return "server"

Available Fixtures
------------------

* ``oracle_user``: Application username (default ``"app"``, env ``ORACLE_USER``).
* ``oracle_password``: Application password (default ``"super-secret"``, env ``ORACLE_PASSWORD``).
* ``oracle_system_password``: System password (default ``"super-secret"``, env ``ORACLE_SYSTEM_PASSWORD``).
* ``oracle_port``: Optional pinned host port for the default container (default ``None``, env ``ORACLE_PORT``).
* ``xdist_oracle_isolation_level``: Worker isolation mode: ``"database"`` (default, shared container with per-worker users) or ``"server"`` (one container per worker).
* ``oracle_startup_timeout``: Startup timeout in seconds for ``oracle_18c_service`` and ``oracle_26ai_service`` (default ``180``, env ``ORACLE_STARTUP_TIMEOUT``; invalid values raise ``ValueError``).
* ``oracle_adb_startup_timeout``: Startup timeout in seconds for ``oracle_adb_service`` (default ``420``, env ``ORACLE_ADB_STARTUP_TIMEOUT``; invalid values raise ``ValueError``).
* ``oracle_processes``: Optional positive integer for Oracle's ``processes`` SPFILE parameter on ``oracle_18c_service`` and ``oracle_26ai_service`` (default ``None``, env ``ORACLE_PROCESSES``).
* ``oracle_shm_size``: Optional ``/dev/shm`` size (default ``None``, env ``ORACLE_SHM_SIZE``).
* ``oracle_mem_limit``: Optional container memory limit (default ``None``, env ``ORACLE_MEM_LIMIT``).
* ``oracle_tmpfs``: Optional tmpfs mount mapping (default ``None``).
* ``oracle_env``: Optional extra container environment variables (default ``None``).
* ``oracle_command``: Optional command override for ``oracle_18c_service`` and ``oracle_26ai_service`` (default ``None``, env ``ORACLE_COMMAND`` parsed with ``shlex.split``). ``oracle_adb_service`` ignores it and uses ``oracle_adb_filesystemio_options``.
* ``oracle_platform``: Optional target platform such as ``"linux/amd64"`` (default ``None``, env ``ORACLE_PLATFORM``).
* ``oracle_init_sql``: Optional one-shot SQL, PL/SQL, or ``.sql`` paths run after user provisioning on ``oracle_18c_service``, ``oracle_26ai_service``, and ``oracle_adb_service`` (default ``None``).
* ``oracle_service``: Alias for the latest Oracle service (``oracle_26ai_service``).

Version-specific and Autonomous Database fixtures:

* ``oracle_18c_image``, ``oracle_18c_service_name``, ``oracle_18c_port`` (env ``ORACLE_18C_PORT``), ``oracle_18c_service``: Oracle 18c XE.
* ``oracle_26ai_image`` (default ``gvenzl/oracle-free:23-slim-faststart``, env ``ORACLE_26AI_IMAGE``), ``oracle_26ai_service_name`` (default ``FREEPDB1``, env ``ORACLE_26AI_SERVICE_NAME``), ``oracle_26ai_port`` (env ``ORACLE_26AI_PORT``, falls back to ``oracle_port``), ``oracle_26ai_service``: Oracle AI Database 26ai Free.
* ``oracle_23ai_image``, ``oracle_23ai_service_name``, ``oracle_23ai_service``, and ``oracle_23ai_connection`` remain as deprecated aliases for ``oracle_26ai_*`` (removal in ``v1.0.0``).
* ``oracle_adb_image``, ``oracle_adb_workload_type`` (``ATP``, ``ADW``, ``AJD``, ``APEX``), ``oracle_adb_hostname``, ``oracle_adb_tz``, ``oracle_adb_password``, ``oracle_adb_admin_password``, ``oracle_adb_wallet_password``, ``oracle_adb_wallet_dir``, ``oracle_adb_volumes``, ``oracle_adb_devices``, ``oracle_adb_filesystemio_options`` (default ``NONE``, env ``ORACLE_ADB_FILESYSTEMIO_OPTIONS``), ``oracle_adb_port`` (env ``ORACLE_ADB_PORT``), ``oracle_adb_service``: Oracle Autonomous AI Database Free (26ai).

Service API
-----------

.. automodule:: pytest_databases.docker.oracle
   :members:
   :undoc-members:
   :show-inheritance:
