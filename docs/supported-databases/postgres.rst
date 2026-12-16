PostgreSQL
==========

Container fixtures for `PostgreSQL <https://www.postgresql.org/>`_, Google `AlloyDB Omni <https://cloud.google.com/alloydb/omni?hl=en>`_, `pgvector <https://hub.docker.com/r/pgvector/pgvector>`_, and `ParadeDB <https://hub.docker.com/r/paradedb/paradedb>`_.
All fixtures also work with the official `PostgreSQL Docker image <https://hub.docker.com/_/postgres>`_.

Installation
------------

The fixtures check that the host port accepts TCP connections using
:func:`~pytest_databases.helpers.tcp_port_open`. They then verify readiness and create
per-worker databases with the container's bundled ``psql`` CLI. No Python driver is
needed to start the service:

.. code-block:: bash

    pip install pytest-databases

Usage Example
-------------

.. code-block:: python

    import psycopg
    from pytest_databases.docker.postgres import PostgresService

    pytest_plugins = ["pytest_databases.docker.postgres"]


    def test_postgres(postgres_service: PostgresService) -> None:
        with psycopg.connect(postgres_service.dsn) as conn:
            db_open = conn.execute("SELECT 1").fetchone()
            assert db_open is not None and db_open[0] == 1
        exit_code, output = postgres_service.exec_sql("SELECT current_database()", tuples_only=True, timeout=30.0)
        assert exit_code == 0
        assert output.strip().decode() == postgres_service.database


    def test_template_clone(postgres_service: PostgresService) -> None:
        cloned_db = postgres_service.clone_template_database("test_clone_db")
        try:
            assert cloned_db == "test_clone_db"
        finally:
            postgres_service.drop_database_force(cloned_db)

Both :meth:`~pytest_databases.docker.postgres.PostgresService.exec_sql` and
:func:`~pytest_databases.docker.postgres.exec_psql` accept ``timeout`` (default ``30.0``
seconds). They set ``PGCONNECT_TIMEOUT`` and ``statement_timeout`` inside the container.
Pass ``timeout=None`` to disable both limits.

Portable Suites Across Docker and Embedded Backends
---------------------------------------------------

Use ``postgres_any_service`` typed as
:class:`~pytest_databases.types.PostgresServiceProtocol` to share tests between
containerized PostgreSQL and :doc:`embedded_postgres`. Backend selection uses
:data:`~pytest_databases.types.PostgresBackend`:

.. code-block:: python

    from pytest_databases import PostgresServiceProtocol

    pytest_plugins = ["pytest_databases.docker.postgres"]


    def test_portable_postgres(postgres_any_service: PostgresServiceProtocol) -> None:
        exit_code, output = postgres_any_service.exec_sql("SELECT 1", tuples_only=True, timeout=30.0)
        assert exit_code == 0
        assert output.strip() == b"1"

Select the embedded backend in any of three ways:

* Pass ``--postgres-backend=embedded`` on the command line.
* Set ``postgres_backend = "embedded"`` under ``[tool.pytest.ini_options]``.
* Export ``PYTEST_DATABASES_POSTGRES_BACKEND=embedded``.

Precedence runs from CLI flag, to ini option, to environment variable, to ``"docker"``.
The embedded mode runs local binaries and does not request ``docker_service`` or probe
Docker or Podman.

Template Database Acceleration
------------------------------

Suites with heavy migrations or seed data can build the schema once and clone it.
PostgreSQL runs ``CREATE DATABASE ... TEMPLATE`` as a file-level copy, so migrations do
not run again.

Set ``xdist_postgres_isolation_level`` to ``"template"`` and return schema setup from
``postgres_template_setup``. The first process builds the template under a file lock.
Other workers wait and clone it into ``pytest_databases`` (or
``pytest_databases_<worker>`` under ``pytest-xdist``). Every PostgreSQL flavor honors
these fixtures.

.. code-block:: python

    import pytest
    from pytest_databases.docker.postgres import PostgresService
    from pytest_databases.types import PostgresXdistIsolationLevel

    pytest_plugins = ["pytest_databases.docker.postgres"]


    @pytest.fixture(scope="session")
    def xdist_postgres_isolation_level() -> PostgresXdistIsolationLevel:
        return "template"


    @pytest.fixture(scope="session")
    def postgres_template_setup() -> list[str]:
        return [
            "CREATE TABLE users (id serial PRIMARY KEY, name text)",
            "INSERT INTO users (name) VALUES ('alice'), ('bob')",
        ]


    def test_worker_database(postgres_service: PostgresService) -> None:
        assert postgres_service.database.startswith("pytest_databases")

``postgres_template_setup`` accepts SQL statements, ``.sql`` file paths, or a callable
that takes the staging :class:`~pytest_databases.docker.postgres.PostgresService`.
Provider ``init_sql`` runs on the staging database via ``ensure_template`` before user
setup, across both container and external servers. Clones inherit extensions such as
``vector`` without re-running ``init_sql`` per worker.

The SQL text, provider ``init_sql``, and file contents are hashed into the template name
(``pytest_databases_template_<digest>``). Schema changes build a new template even with
``--keep-containers``. Callables cannot be hashed, so return their inputs from
``postgres_template_fingerprint_sources`` to version them.

The same template helpers are available on
:class:`~pytest_databases.docker.postgres.PostgresService` for custom fixtures:

.. code-block:: python

    from pytest_databases.docker.postgres import PostgresService


    def test_custom_template(postgres_service: PostgresService) -> None:
        template = postgres_service.ensure_template(
            "app_template",
            setup_sql="CREATE TABLE items (id serial PRIMARY KEY)",
        )
        worker_db = postgres_service.create_worker_database_from_template(template, "items_test")
        try:
            assert worker_db == "items_test"
        finally:
            postgres_service.drop_database_force(worker_db)

``sweep_worker_databases(prefix)`` drops non-template databases whose name starts with
``prefix``. It matches ``_`` literally and keeps ``*_staging`` databases. Call it only
at session end because it also drops databases that other workers still use.

Under ``"template"`` isolation, cloning and ``pytest-xdist`` teardown drops share a file
lock per cluster and template. Transient template contention is retried automatically so
parallel workers do not race.

Each PostgreSQL flavor also has its own isolation and template override fixtures. When
unset (``None``), they inherit the generic ``postgres_*`` values:

* ``xdist_pgvector_isolation_level``, ``xdist_paradedb_isolation_level``,
  ``xdist_alloydb_omni_isolation_level``, and
  ``xdist_postgres_logical_isolation_level`` default to
  ``xdist_postgres_isolation_level``.
* ``pgvector_template_{name,setup,lock_dir,fingerprint_sources,options}``,
  ``paradedb_template_{name,setup,lock_dir,fingerprint_sources,options}``,
  ``alloydb_omni_template_{name,setup,lock_dir,fingerprint_sources,options}``, and
  ``postgres_logical_template_{name,setup,lock_dir,fingerprint_sources,options}`` fall
  back per field to ``postgres_template_options``. An explicit empty value such as
  ``()`` overrides instead of falling back.

.. code-block:: python

    import pytest
    from pytest_databases.types import PostgresXdistIsolationLevel


    @pytest.fixture(scope="session")
    def xdist_pgvector_isolation_level() -> PostgresXdistIsolationLevel:
        return "template"


    @pytest.fixture(scope="session")
    def pgvector_template_setup() -> list[str]:
        return ["CREATE TABLE embeddings (id serial PRIMARY KEY, vec vector(3))"]

Streaming Read Replicas
-----------------------

Use ``postgres_replication_service`` to test read/write splitting and replication lag
without third-party drivers. It returns a
:class:`~pytest_databases.docker.postgres.PostgresReplicationService` on a session-owned
network.

The primary starts with ``wal_level=replica``, ``max_wal_senders=8``,
``max_replication_slots=8``, and ``hot_standby=on``. A read-only standby bootstraps via
``pg_basebackup``. The fixture creates the target database (plus any template or
``init_sql``) on ``primary`` and waits for initial WAL sync:

.. code-block:: python

    from pytest_databases.docker.postgres import PostgresReplicationService

    pytest_plugins = ["pytest_databases.docker.postgres"]


    def test_postgres_streaming_replication(
        postgres_replication_service: PostgresReplicationService,
    ) -> None:
        create_code, _ = postgres_replication_service.primary.exec_sql(
            "CREATE TABLE items (id int PRIMARY KEY, name text); "
            "INSERT INTO items (id, name) VALUES (1, 'widget');",
        )
        assert create_code == 0

        postgres_replication_service.wait_for_sync()

        read_code, output = postgres_replication_service.replica.exec_sql(
            "SELECT name FROM items WHERE id = 1",
            tuples_only=True,
        )
        assert read_code == 0
        assert output.strip() == b"widget"

        write_code, _ = postgres_replication_service.replica.exec_sql(
            "INSERT INTO items (id, name) VALUES (2, 'blocked')",
        )
        assert write_code != 0

:class:`~pytest_databases.docker.postgres.PostgresReplicationService` exposes
``primary`` and ``replica`` as
:class:`~pytest_databases.docker.postgres.PostgresService` instances on container port
``5432``. It also provides ``network``, ``replication_user``, and
``replication_password``. Call
:meth:`~pytest_databases.docker.postgres.PostgresReplicationService.wait_for_sync`
(default ``timeout=15.0``, ``pause=0.1``) to wait until ``pg_last_wal_replay_lsn()`` on
``replica`` reaches the current WAL position on ``primary``.

Under ``pytest-xdist``, ``postgres_replication_service`` honors
``xdist_postgres_isolation_level``:

* ``"database"`` (default) and ``"template"``: workers share one primary/replica pair
  and network. Each worker gets ``<postgres_database>_<worker>``. Template setup and
  ``init_sql`` run on ``primary`` and sync to ``replica`` before tests run.
* ``"server"``: each worker gets its own transient primary/replica pair and network.
  Pinned port fixtures are ignored under xdist workers so ports do not collide.

Pin host ports with ``postgres_replication_primary_port`` and
``postgres_replication_replica_port``. Custom fixtures can call
:func:`~pytest_databases.docker.postgres.provide_postgres_replication_service`.
Standalone fixtures calling
:func:`~pytest_databases.docker.postgres.provide_postgres_service` also accept
``network`` and ``network_aliases``.

For logical replication and change data capture, use ``postgres_logical_service`` or
:func:`~pytest_databases.docker.postgres.provide_postgres_logical_service`. It starts
PostgreSQL with ``wal_level=logical`` and verifies ``SHOW wal_level`` during readiness.
Use ``xdist_postgres_logical_isolation_level`` and
``postgres_logical_template_{name,setup,lock_dir,fingerprint_sources,options}`` to
override isolation or template settings for logical replication without changing other
PostgreSQL services.

Attaching to an External PostgreSQL Server
------------------------------------------

Use ``postgres_external_service`` when CI or a shared environment already runs
PostgreSQL or AlloyDB Omni. It needs no container runtime, ``psql``, or ``psycopg``.

Readiness checks, ``"database"`` and ``"template"`` xdist isolation, and one-shot
``init_sql`` run over the stdlib PostgreSQL v3 wire protocol. That client supports
``trust``, cleartext, MD5, and ``SCRAM-SHA-256`` authentication.

Set ``POSTGRES_EXTERNAL_HOST`` (and optionally ``POSTGRES_EXTERNAL_PORT``,
``POSTGRES_USER``, and ``POSTGRES_DATABASE``), or call
:func:`~pytest_databases.docker.postgres.provide_external_postgres_service` in a custom
fixture.

Custom container fixtures calling
:func:`~pytest_databases.docker.postgres.provide_postgres_service` accept extra tuning
options. Pass ``command``, ``gucs`` (validated via
:func:`~pytest_databases.docker.postgres.build_postgres_command`), ``env``,
``shm_size``, ``mem_limit``, ``tmpfs``, ``volumes``, ``database``, ``timeout``, and
``init_sql``.

Available Fixtures
------------------

* ``postgres_host``: Host address for PostgreSQL containers (default ``"127.0.0.1"``, env ``POSTGRES_HOST``).
* ``postgres_user``: Superuser name (default ``"postgres"``, env ``POSTGRES_USER``).
* ``postgres_password``: Superuser password (default ``"super-secret"``).
* ``postgres_database``: Base database name (default ``"pytest_databases"``, env ``POSTGRES_DATABASE``). Under xdist ``"database"`` or ``"template"`` isolation, each worker gets ``<postgres_database>_<worker>``.
* ``postgres_image``: Container image (default ``"postgres:19"``, env ``POSTGRES_IMAGE`` or ``POSTGRES_VERSION``).
* ``postgres_port``: Optional pinned host port (default ``None``, env ``POSTGRES_PORT``).
* ``postgres_startup_timeout``: Startup timeout in seconds for PostgreSQL containers (default ``60``, env ``POSTGRES_STARTUP_TIMEOUT``).
* ``postgres_command``: Optional postmaster command or argument list (default ``None``, env ``POSTGRES_COMMAND``).
* ``postgres_gucs``: Optional mapping of GUC parameters appended as ``-c key=value`` flags via :func:`~pytest_databases.docker.postgres.build_postgres_command` (default ``None``).
* ``postgres_init_sql``: Optional SQL statements or ``.sql`` paths run against the provisioned database across Docker PostgreSQL, pgvector, ParadeDB, AlloyDB Omni, logical, and replication fixtures (default ``None``). Also used as a fallback by ``postgres_any_service --postgres-backend=embedded``.
* ``postgres_shm_size``: Optional ``/dev/shm`` size such as ``"256m"`` (default ``None``, env ``POSTGRES_SHM_SIZE``).
* ``postgres_mem_limit``: Optional memory limit such as ``"1g"`` (default ``None``, env ``POSTGRES_MEM_LIMIT``).
* ``postgres_tmpfs``: Optional tmpfs mount mapping (default ``None``). On ``postgres:19``, data lives at ``PGDATA=/var/lib/postgresql/19/docker`` rather than ``/var/lib/postgresql/data`` (used through version ``18``).
* ``postgres_env``: Optional extra container environment variables (default ``None``).
* ``postgres_any_service``: Cross-backend session fixture yielding a :class:`~pytest_databases.types.PostgresServiceProtocol` (Docker, external, or lazily loaded embedded PostgreSQL).
* ``postgres_external_host``: Optional hostname or IP of an existing PostgreSQL server (default ``None``, env ``POSTGRES_EXTERNAL_HOST``).
* ``postgres_external_port``: Optional TCP port for ``postgres_external_service`` (defaults to ``5432`` when unset, env ``POSTGRES_EXTERNAL_PORT``).
* ``postgres_external_service``: Yields an :class:`~pytest_databases.docker.postgres.ExternalPostgresService` connected to ``postgres_external_host`` (skips when unset).
* ``postgres_template_name``: Template name prefix for ``"template"`` isolation (``None`` means ``"pytest_databases_template"``).
* ``postgres_template_setup``: SQL statements, ``.sql`` paths, or a callable that builds the template (default ``None``).
* ``postgres_template_fingerprint_sources``: Extra strings, bytes, files, or directories hashed into the template name (default ``()``).
* ``postgres_template_lock_dir``: Directory for the template lock file (``None`` means the system temp directory).
* ``postgres_template_options``: :class:`~pytest_databases.docker.postgres.PostgresTemplateOptions` combining the four template fixtures above.
* ``postgres_service``: Session fixture yielding a :class:`~pytest_databases.docker.postgres.PostgresService` (with ``dsn``, ``connection_config``, and ``exec_sql()``).
* ``postgres_logical_port``: Optional pinned host port for ``postgres_logical_service`` (default ``None``, env ``POSTGRES_LOGICAL_PORT``).
* ``postgres_logical_service``: Session fixture yielding a :class:`~pytest_databases.docker.postgres.PostgresService` configured with ``wal_level=logical``.
* ``postgres_logical_command`` / ``postgres_logical_shm_size``: Postmaster command and ``/dev/shm`` size overrides for ``postgres_logical_service`` (env ``POSTGRES_LOGICAL_COMMAND`` / ``POSTGRES_LOGICAL_SHM_SIZE``, defaulting to ``postgres_command`` / ``postgres_shm_size``).
* ``xdist_postgres_logical_isolation_level``, ``postgres_logical_template_name``, ``postgres_logical_template_setup``, ``postgres_logical_template_lock_dir``, ``postgres_logical_template_fingerprint_sources``, ``postgres_logical_template_options``: Isolation and template overrides for ``postgres_logical_service`` (each defaults to the matching ``postgres_*`` fixture).
* ``postgres_replication_primary_port``: Optional pinned host port for the replication primary (default ``None``, env ``POSTGRES_REPLICATION_PRIMARY_PORT``).
* ``postgres_replication_replica_port``: Optional pinned host port for the replication replica (default ``None``, env ``POSTGRES_REPLICATION_REPLICA_PORT``).
* ``postgres_replication_service``: Session fixture yielding a :class:`~pytest_databases.docker.postgres.PostgresReplicationService` primary and streaming replica pair (honors ``postgres_shm_size``, ``postgres_mem_limit``, ``postgres_tmpfs``, and ``postgres_env``).
* ``postgres_connection``: Deprecated fixture yielding a ``psycopg.Connection`` (removal in ``v1.0.0``).

Version-specific fixtures are also available. Each has its own ``*_port`` fixture and
matching environment variable so multiple versions can run in one session:

* ``postgres_11_service``, ``postgres_11_connection``, ``postgres_11_port`` (env: ``POSTGRES_11_PORT``)
* ``postgres_12_service``, ``postgres_12_connection``, ``postgres_12_port`` (env: ``POSTGRES_12_PORT``)
* ``postgres_13_service``, ``postgres_13_connection``, ``postgres_13_port`` (env: ``POSTGRES_13_PORT``)
* ``postgres_14_service``, ``postgres_14_connection``, ``postgres_14_port`` (env: ``POSTGRES_14_PORT``)
* ``postgres_15_service``, ``postgres_15_connection``, ``postgres_15_port`` (env: ``POSTGRES_15_PORT``)
* ``postgres_16_service``, ``postgres_16_connection``, ``postgres_16_port`` (env: ``POSTGRES_16_PORT``)
* ``postgres_17_service``, ``postgres_17_connection``, ``postgres_17_port`` (env: ``POSTGRES_17_PORT``)
* ``postgres_18_service``, ``postgres_18_connection``, ``postgres_18_port`` (env: ``POSTGRES_18_PORT``)
* ``postgres_19_service``, ``postgres_19_connection``, ``postgres_19_port`` (env: ``POSTGRES_19_PORT``)

pgvector
^^^^^^^^

All ``pgvector_service`` and ``pgvector_13_service`` through ``pgvector_19_service``
fixtures run ``CREATE EXTENSION IF NOT EXISTS vector;`` during database or staging
template setup. Vector types and operators are ready right away.

* ``pgvector_image``, ``pgvector_service``, ``pgvector_connection``, ``pgvector_port`` (env: ``PGVECTOR_PORT``; default image ``pgvector/pgvector:pg19``)
* ``pgvector_startup_timeout`` (defaults to ``postgres_startup_timeout``, env: ``PGVECTOR_STARTUP_TIMEOUT``)
* ``pgvector_command``, ``pgvector_shm_size`` (default to ``postgres_command`` and ``postgres_shm_size``, env: ``PGVECTOR_COMMAND`` / ``PGVECTOR_SHM_SIZE``)
* ``xdist_pgvector_isolation_level``, ``pgvector_template_name``, ``pgvector_template_setup``, ``pgvector_template_lock_dir``, ``pgvector_template_fingerprint_sources``, ``pgvector_template_options``
* ``pgvector_13_service``, ``pgvector_13_connection``, ``pgvector_13_port`` (env: ``PGVECTOR_13_PORT``)
* ``pgvector_14_service``, ``pgvector_14_connection``, ``pgvector_14_port`` (env: ``PGVECTOR_14_PORT``)
* ``pgvector_15_service``, ``pgvector_15_connection``, ``pgvector_15_port`` (env: ``PGVECTOR_15_PORT``)
* ``pgvector_16_service``, ``pgvector_16_connection``, ``pgvector_16_port`` (env: ``PGVECTOR_16_PORT``)
* ``pgvector_17_service``, ``pgvector_17_connection``, ``pgvector_17_port`` (env: ``PGVECTOR_17_PORT``)
* ``pgvector_18_service``, ``pgvector_18_connection``, ``pgvector_18_port`` (env: ``PGVECTOR_18_PORT``)
* ``pgvector_19_service``, ``pgvector_19_connection``, ``pgvector_19_port`` (env: ``PGVECTOR_19_PORT``)

ParadeDB
^^^^^^^^

ParadeDB extends PostgreSQL with BM25 full-text search and analytics extensions.

* ``paradedb_image``, ``paradedb_service``, ``paradedb_connection``, ``paradedb_port`` (env: ``PARADEDB_PORT``; default image ``paradedb/paradedb:latest-pg19``)
* ``paradedb_startup_timeout`` (defaults to ``postgres_startup_timeout``, env: ``PARADEDB_STARTUP_TIMEOUT``)
* ``paradedb_command``, ``paradedb_shm_size`` (default to ``postgres_command`` and ``postgres_shm_size``, env: ``PARADEDB_COMMAND`` / ``PARADEDB_SHM_SIZE``)
* ``xdist_paradedb_isolation_level``, ``paradedb_template_name``, ``paradedb_template_setup``, ``paradedb_template_lock_dir``, ``paradedb_template_fingerprint_sources``, ``paradedb_template_options``
* ``paradedb_15_service``, ``paradedb_15_connection``, ``paradedb_15_port`` (env: ``PARADEDB_15_PORT``)
* ``paradedb_16_service``, ``paradedb_16_connection``, ``paradedb_16_port`` (env: ``PARADEDB_16_PORT``)
* ``paradedb_17_service``, ``paradedb_17_connection``, ``paradedb_17_port`` (env: ``PARADEDB_17_PORT``)
* ``paradedb_18_service``, ``paradedb_18_connection``, ``paradedb_18_port`` (env: ``PARADEDB_18_PORT``)
* ``paradedb_19_service``, ``paradedb_19_connection``, ``paradedb_19_port`` (env: ``PARADEDB_19_PORT``)

AlloyDB Omni
^^^^^^^^^^^^

``alloydb_omni_service`` and ``alloydb_omni_15_service`` through
``alloydb_omni_18_service`` configure shared memory, startup timeouts, GUCs, and
default extensions:

* ``alloydb_omni_shm_size`` defaults to ``"512m"`` (env ``ALLOYDB_OMNI_SHM_SIZE``).
* ``alloydb_omni_startup_timeout`` defaults to ``90`` seconds (env ``ALLOYDB_OMNI_STARTUP_TIMEOUT``).
* ``alloydb_omni_command`` builds startup GUCs via
  :func:`~pytest_databases.docker.postgres.build_alloydb_omni_command` (env
  ``ALLOYDB_OMNI_COMMAND``). It omits ``pg_textsearch`` when ``alloydb_omni_image``
  uses a ``:15`` or ``:16`` tag.
* ``alloydb_omni_legacy_command`` handles ``15`` and ``16`` without ``pg_textsearch``
  (env ``ALLOYDB_OMNI_LEGACY_COMMAND`` or ``ALLOYDB_OMNI_COMMAND``).
* Overriding ``alloydb_omni_command`` applies to ``alloydb_omni_service``,
  ``alloydb_omni_17_service``, and ``alloydb_omni_18_service`` without leaking
  ``alloydb_omni_image`` overrides into ``17`` or ``18``.

Default initialization enables ``google_columnar_engine``, ``pg_stat_statements``,
``vector``, ``alloydb_scann``, ``google_ml_integration``, and ``alloydb_ai_nl`` on
versions ``15`` through ``18``. Versions ``17`` and ``18`` also enable
``pg_textsearch``. Services honor ``postgres_mem_limit``, ``postgres_tmpfs``,
``postgres_env``, and ``postgres_gucs``. Local DDL and GUC checks need no cloud
credentials; remote Vertex AI or Gemini calls stay in user SQL.

.. code-block:: python

    from pytest_databases.docker.postgres import PostgresService


    def test_alloydb_omni_stack(alloydb_omni_service: PostgresService) -> None:
        exit_code, output = alloydb_omni_service.exec_sql(
            "SHOW google_columnar_engine.enabled;",
            tuples_only=True,
        )
        assert exit_code == 0
        assert output.strip() == b"on"

* ``alloydb_omni_shm_size``, ``alloydb_omni_startup_timeout``, ``alloydb_omni_command``, ``alloydb_omni_legacy_command``
* ``xdist_alloydb_omni_isolation_level``, ``alloydb_omni_template_name``, ``alloydb_omni_template_setup``, ``alloydb_omni_template_lock_dir``, ``alloydb_omni_template_fingerprint_sources``, ``alloydb_omni_template_options``
* ``alloydb_omni_image``, ``alloydb_omni_service``, ``alloydb_omni_connection``, ``alloydb_omni_port`` (env: ``ALLOYDB_OMNI_PORT``; default image ``gcr.io/alloydb-omni/alloydbomni:18``)
* ``alloydb_omni_15_service``, ``alloydb_omni_15_connection``, ``alloydb_omni_15_port`` (env: ``ALLOYDB_OMNI_15_PORT``)
* ``alloydb_omni_16_service``, ``alloydb_omni_16_connection``, ``alloydb_omni_16_port`` (env: ``ALLOYDB_OMNI_16_PORT``)
* ``alloydb_omni_17_service``, ``alloydb_omni_17_connection``, ``alloydb_omni_17_port`` (env: ``ALLOYDB_OMNI_17_PORT``)
* ``alloydb_omni_18_service``, ``alloydb_omni_18_connection``, ``alloydb_omni_18_port`` (env: ``ALLOYDB_OMNI_18_PORT``)

Configuration
-------------

Configure PostgreSQL services with these environment variables:

* ``POSTGRES_HOST``: Host address for PostgreSQL containers (default ``"127.0.0.1"``).
* ``POSTGRES_USER``: Superuser name for containers and ``postgres_external_service`` (default ``"postgres"``).
* ``POSTGRES_DATABASE``: Base database name for family services and ``postgres_external_service`` (default ``"pytest_databases"``).
* ``POSTGRES_IMAGE`` / ``POSTGRES_VERSION``: Override the default ``postgres:19`` container image.
* ``POSTGRES_EXTERNAL_HOST`` / ``POSTGRES_EXTERNAL_PORT``: Hostname/IP and optional TCP port (default ``5432``) for ``postgres_external_service``.
* ``POSTGRES_STARTUP_TIMEOUT`` / ``PGVECTOR_STARTUP_TIMEOUT`` / ``PARADEDB_STARTUP_TIMEOUT`` / ``ALLOYDB_OMNI_STARTUP_TIMEOUT``: Readiness timeouts in seconds. Defaults are ``60`` for PostgreSQL, ``POSTGRES_STARTUP_TIMEOUT`` for pgvector and ParadeDB, and ``90`` for AlloyDB Omni.
* ``POSTGRES_COMMAND`` / ``POSTGRES_SHM_SIZE`` / ``POSTGRES_MEM_LIMIT``: Optional postmaster command, ``/dev/shm`` size, and memory limit for Docker PostgreSQL services.
* ``ALLOYDB_OMNI_SHM_SIZE`` / ``ALLOYDB_OMNI_COMMAND`` / ``ALLOYDB_OMNI_LEGACY_COMMAND``: Shared memory size (``"512m"``) and command overrides for AlloyDB Omni.
* ``PYTEST_DATABASES_POSTGRES_BACKEND``: Default backend for ``postgres_any_service`` (``"docker"`` or ``"embedded"``).
* ``POSTGRES_PORT`` / ``POSTGRES_NN_PORT`` / ``PGVECTOR_PORT`` / ``PGVECTOR_NN_PORT`` / ``PARADEDB_PORT`` / ``PARADEDB_NN_PORT`` / ``ALLOYDB_OMNI_PORT`` / ``ALLOYDB_OMNI_NN_PORT``: Optional host port pins. When unset, the runtime picks an ephemeral port.
* ``POSTGRES_LOGICAL_PORT``: Optional host port pin for ``postgres_logical_service``.
* ``POSTGRES_REPLICATION_PRIMARY_PORT`` / ``POSTGRES_REPLICATION_REPLICA_PORT``: Optional host port pins for ``postgres_replication_service`` containers.

Service API
-----------

.. automodule:: pytest_databases.docker.postgres
    :members:
    :undoc-members:
    :show-inheritance:
