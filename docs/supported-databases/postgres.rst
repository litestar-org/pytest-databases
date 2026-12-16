PostgreSQL
==========

Integration with `PostgreSQL <https://www.postgresql.org/>`_ using the `PostgreSQL Docker Image <https://hub.docker.com/_/postgres>`_, Google's `AlloyDB Omni <https://cloud.google.com/alloydb/omni?hl=en>`_, `pgvector Docker Image <https://hub.docker.com/r/pgvector/pgvector>`_, or `ParadeDB Docker Image <https://hub.docker.com/r/paradedb/paradedb>`_.

Installation
------------

The PostgreSQL service fixtures precheck that the published host port accepts TCP connections via
:func:`~pytest_databases.helpers.tcp_port_open` before validating readiness and creating per-worker databases with the
``psql`` CLI bundled inside the container image, so no Python client driver is required to start the service:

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

:meth:`~pytest_databases.docker.postgres.PostgresService.exec_sql`
(``exec_sql(sql, *, database=None, tuples_only=False, timeout=30.0)``) and
:func:`~pytest_databases.docker.postgres.exec_psql`
(``exec_psql(..., timeout=30.0)``) enforce ``PGCONNECT_TIMEOUT`` and ``statement_timeout`` inside the container
(pass ``timeout=None`` to disable both).

Portable Suites Across Docker and Embedded Backends
---------------------------------------------------

Use ``postgres_any_service`` typed as :class:`~pytest_databases.PostgresServiceProtocol` (with :data:`~pytest_databases.PostgresBackend`)
to share tests between containerized PostgreSQL and :doc:`embedded_postgres`:

.. code-block:: python

    from pytest_databases import PostgresServiceProtocol

    pytest_plugins = ["pytest_databases.docker.postgres"]


    def test_portable_postgres(postgres_any_service: PostgresServiceProtocol) -> None:
        exit_code, output = postgres_any_service.exec_sql("SELECT 1", tuples_only=True, timeout=30.0)
        assert exit_code == 0
        assert output.strip() == b"1"

Pass ``--postgres-backend=embedded``, configure ``postgres_backend = "embedded"`` in ``[tool.pytest.ini_options]``,
or set ``PYTEST_DATABASES_POSTGRES_BACKEND=embedded`` (precedence ``CLI -> ini -> env -> "docker"``) to run
against local binaries without requesting ``docker_service`` or probing Docker or Podman.

Template Database Acceleration
------------------------------

Suites with heavy migrations or seed data can build the schema once and clone it for each test database. PostgreSQL
creates the clone with ``CREATE DATABASE ... TEMPLATE``, a file-level copy of the template database, so no
migration runs again.

Set ``xdist_postgres_isolation_level`` to ``"template"`` and return the schema from ``postgres_template_setup``. The
first process to reach the container builds the template under a file lock; every other worker waits and clones it.
The service database (``pytest_databases``, or ``pytest_databases_<worker>`` under ``pytest-xdist``) is a fresh
clone, with or without ``pytest-xdist``. Every PostgreSQL family service (versioned PostgreSQL, pgvector, ParadeDB,
AlloyDB Omni) honors these fixtures.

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

``postgres_template_setup`` accepts SQL statements, ``pathlib.Path`` objects pointing at ``.sql`` files, or a callable
that receives a :class:`~pytest_databases.docker.postgres.PostgresService` pointed at the staging database. Provider
``init_sql`` statements (for example ``CREATE EXTENSION IF NOT EXISTS vector`` on ``pgvector_*_service`` or AlloyDB
Omni extension DDL) run on the staging template database via ``ensure_template(..., init_sql=...)`` prior to user
``postgres_template_setup`` across both containerized and external PostgreSQL endpoints, so clones inherit enabled
extensions without re-running ``init_sql`` per worker. The SQL
text, provider ``init_sql``, and file contents are hashed into the template name (``pytest_databases_template_<digest>``),
so a changed schema builds a new template even when the container is reused with ``--keep-containers``. A callable cannot be
hashed; return its inputs (migration directories, files, or a version string) from
``postgres_template_fingerprint_sources`` so they become part of the name.

The same helpers are available on :class:`~pytest_databases.docker.postgres.PostgresService` for custom fixtures:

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

``sweep_worker_databases(prefix)`` drops every non-template database whose name starts with ``prefix`` (``_`` is
matched literally, ``*_staging`` databases are kept). It also drops databases that other workers are still using, so
call it only at the end of a session.

Under ``"template"`` isolation, cross-worker template cloning and ``pytest-xdist`` teardown cleanup of each worker's
cloned database are serialized per cluster and template under a file lock (retrying transient template contention), so
concurrent workers do not race on ``CREATE DATABASE ... TEMPLATE`` or teardown drops.

Each PostgreSQL flavor also exposes dedicated isolation and template override fixtures that inherit the generic
``postgres_*`` values whenever unset (``None``):

* ``xdist_pgvector_isolation_level``, ``xdist_paradedb_isolation_level``, and ``xdist_alloydb_omni_isolation_level``
  default to ``xdist_postgres_isolation_level``.
* ``pgvector_template_{name,setup,lock_dir,fingerprint_sources,options}``,
  ``paradedb_template_{name,setup,lock_dir,fingerprint_sources,options}``, and
  ``alloydb_omni_template_{name,setup,lock_dir,fingerprint_sources,options}`` fall back field-by-field to
  ``postgres_template_options`` when ``None``; returning an explicit empty value such as ``()`` overrides rather than
  falling back.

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

Use ``postgres_replication_service`` (:class:`~pytest_databases.docker.postgres.PostgresReplicationService`) to test
read/write splitting and streaming replication lag without any third-party client drivers. The fixture creates a
session-owned network, starts a primary server with ``wal_level=replica`` (``max_wal_senders=8``,
``max_replication_slots=8``, ``hot_standby=on``), bootstraps a read-only standby via ``pg_basebackup``, provisions the
target database (plus any ``postgres_template_options`` or ``init_sql``) on ``primary``, and waits for initial WAL sync:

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

:class:`~pytest_databases.docker.postgres.PostgresReplicationService` exposes ``primary`` and ``replica``
(:class:`~pytest_databases.docker.postgres.PostgresService` instances with ``container_port=5432``), ``network`` (the
session-scoped container network name), ``replication_user``, ``replication_password``, and
:meth:`~pytest_databases.docker.postgres.PostgresReplicationService.wait_for_sync`
(``wait_for_sync(*, timeout=15.0, pause=0.1)``), which reads ``pg_current_wal_lsn()`` on ``primary`` and polls
``pg_last_wal_replay_lsn()`` on ``replica`` until WAL replay catches up.

Under ``pytest-xdist``, ``postgres_replication_service`` honors ``xdist_postgres_isolation_level``:

* ``"database"`` (the default) and ``"template"``: workers share one primary/replica container pair and session network
  while each worker receives its own database (``<postgres_database>_<worker>``); template setup and ``init_sql`` run
  on ``primary`` and sync to ``replica`` before yielding.
* ``"server"``: each worker runs its own transient primary/replica pair and isolated network (with pinned port fixtures
  ignored under ``pytest-xdist`` workers so parallel workers never collide).

Pin host ports with ``postgres_replication_primary_port`` (env ``POSTGRES_REPLICATION_PRIMARY_PORT``) and
``postgres_replication_replica_port`` (env ``POSTGRES_REPLICATION_REPLICA_PORT``), or build custom replication fixtures
with :func:`~pytest_databases.docker.postgres.provide_postgres_replication_service`. Standalone fixtures calling
:func:`~pytest_databases.docker.postgres.provide_postgres_service` also accept ``network`` and ``network_aliases``.

Attaching to an External PostgreSQL Server
------------------------------------------

When CI jobs or shared environments pre-start a PostgreSQL or AlloyDB Omni server outside ``pytest-databases``, use
``postgres_external_service`` or :func:`~pytest_databases.docker.postgres.provide_external_postgres_service` to attach
without requiring a container runtime, ``psql``, or ``psycopg``. Readiness probes, ``"database"`` and ``"template"``
``pytest-xdist`` isolation, and one-shot ``init_sql`` bootstrap run directly over the stdlib PostgreSQL v3 wire
protocol (supporting ``trust``, cleartext, MD5, and ``SCRAM-SHA-256`` authentication).

Set ``POSTGRES_EXTERNAL_HOST`` (and optionally ``POSTGRES_EXTERNAL_PORT``, ``POSTGRES_USER``, and
``POSTGRES_DATABASE``) or call :func:`~pytest_databases.docker.postgres.provide_external_postgres_service` directly in
a custom fixture. Custom container fixtures calling :func:`~pytest_databases.docker.postgres.provide_postgres_service`
can also forward server ``command`` arguments (or compose GUC flags via
:func:`~pytest_databases.docker.postgres.build_postgres_command`), extra ``env`` variables, ``shm_size``,
``mem_limit``, ``tmpfs``, ``gucs``, ``volumes``, ``database``, ``timeout``, and ``init_sql``.

Available Fixtures
------------------

* ``postgres_host``: The PostgreSQL host address (defaults to ``"127.0.0.1"``, can be overridden with ``POSTGRES_HOST`` environment variable).
* ``postgres_user``: The PostgreSQL superuser name (defaults to ``"postgres"``, env ``POSTGRES_USER``).
* ``postgres_password``: The PostgreSQL superuser password (defaults to ``"super-secret"``).
* ``postgres_database``: Base database name created for family services (defaults to ``"pytest_databases"``, env ``POSTGRES_DATABASE``; ``<postgres_database>_<worker>`` under ``pytest-xdist`` ``"database"`` or ``"template"`` isolation).
* ``postgres_image``: The Docker image to use for PostgreSQL (defaults to ``"postgres:19"``).
* ``postgres_port``: Optional host-side port pin (default ``None``, override via ``POSTGRES_PORT`` env).
* ``postgres_startup_timeout``: Startup readiness timeout in seconds for containerized PostgreSQL services (default ``60``, env ``POSTGRES_STARTUP_TIMEOUT``).
* ``postgres_command``: Optional postmaster command or argument list passed to PostgreSQL containers (default ``None``, env ``POSTGRES_COMMAND``).
* ``postgres_gucs``: Optional mapping of PostgreSQL GUC parameters validated and appended as ``-c key=value`` flags via :func:`~pytest_databases.docker.postgres.build_postgres_command` (default ``None``).
* ``postgres_shm_size``: Optional container ``/dev/shm`` size such as ``"256m"`` (default ``None``, env ``POSTGRES_SHM_SIZE``).
* ``postgres_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``POSTGRES_MEM_LIMIT``).
* ``postgres_tmpfs``: Optional container tmpfs mount mapping (default ``None``). Note that ``postgres:19`` stores its data directory under ``PGDATA=/var/lib/postgresql/19/docker`` (whereas versions through ``18`` use ``/var/lib/postgresql/data``) when targeting ``PGDATA`` with a custom ``postgres_tmpfs`` mount; default ``postgres_19_service`` boots without a conflicting volume mount.
* ``postgres_env``: Optional extra environment variables merged into the container environment (default ``None``).
* ``postgres_any_service``: Cross-backend session fixture returning a :class:`~pytest_databases.PostgresServiceProtocol` (``PostgresService``, ``ExternalPostgresService``, or lazily imported ``EmbeddedPostgresService`` controlled by ``--postgres-backend`` / ``postgres_backend`` / ``PYTEST_DATABASES_POSTGRES_BACKEND``).
* ``postgres_external_host``: Optional hostname or IP of a pre-started PostgreSQL endpoint (default ``None``, env ``POSTGRES_EXTERNAL_HOST``).
* ``postgres_external_port``: Optional TCP port for ``postgres_external_service`` (default ``None``, falling back to ``5432``; env ``POSTGRES_EXTERNAL_PORT``).
* ``postgres_external_service``: Yields an :class:`~pytest_databases.docker.postgres.ExternalPostgresService` connected to ``postgres_external_host`` (skips when unset).
* ``postgres_template_name``: Template name prefix for ``"template"`` isolation (``None`` means ``"pytest_databases_template"``).
* ``postgres_template_setup``: SQL statements, ``.sql`` paths, or a callable that builds the template (default ``None``).
* ``postgres_template_fingerprint_sources``: Extra strings, bytes, files, or directories hashed into the template name (default ``()``).
* ``postgres_template_lock_dir``: Directory for the template lock file (``None`` means the system temp directory).
* ``postgres_template_options``: A :class:`~pytest_databases.docker.postgres.PostgresTemplateOptions` combining the four fixtures above; every family service requests it.
* ``postgres_service``: A fixture that provides a :class:`~pytest_databases.docker.postgres.PostgresService` instance (with ``dsn``, ``connection_config``, and ``exec_sql()``).
* ``postgres_replication_primary_port``: Optional pinned host port for the primary container of ``postgres_replication_service`` (default ``None``, env ``POSTGRES_REPLICATION_PRIMARY_PORT``).
* ``postgres_replication_replica_port``: Optional pinned host port for the replica container of ``postgres_replication_service`` (default ``None``, env ``POSTGRES_REPLICATION_REPLICA_PORT``).
* ``postgres_replication_service``: Session fixture yielding a :class:`~pytest_databases.docker.postgres.PostgresReplicationService` primary and streaming read-replica pair.
* ``postgres_connection``: Deprecated fixture that yields a ``psycopg.Connection``.

The following version-specific fixtures are also available. Each has its own
``*_port`` fixture and matching env var so multiple versions can be pinned in
the same session without colliding:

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

All ``pgvector_service`` and ``pgvector_13_service`` through ``pgvector_19_service`` fixtures automatically execute
``CREATE EXTENSION IF NOT EXISTS vector;`` during database (or staging template) provisioning so vector types and
operators are ready immediately.

* ``pgvector_image``, ``pgvector_service``, ``pgvector_connection``, ``pgvector_port`` (env: ``PGVECTOR_PORT``) — default image ``pgvector/pgvector:pg19``
* ``pgvector_startup_timeout`` (defaults to ``postgres_startup_timeout``, env: ``PGVECTOR_STARTUP_TIMEOUT``)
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

* ``paradedb_image``, ``paradedb_service``, ``paradedb_connection``, ``paradedb_port`` (env: ``PARADEDB_PORT``) — default image ``paradedb/paradedb:latest-pg19``
* ``paradedb_startup_timeout`` (defaults to ``postgres_startup_timeout``, env: ``PARADEDB_STARTUP_TIMEOUT``)
* ``xdist_paradedb_isolation_level``, ``paradedb_template_name``, ``paradedb_template_setup``, ``paradedb_template_lock_dir``, ``paradedb_template_fingerprint_sources``, ``paradedb_template_options``
* ``paradedb_15_service``, ``paradedb_15_connection``, ``paradedb_15_port`` (env: ``PARADEDB_15_PORT``)
* ``paradedb_16_service``, ``paradedb_16_connection``, ``paradedb_16_port`` (env: ``PARADEDB_16_PORT``)
* ``paradedb_17_service``, ``paradedb_17_connection``, ``paradedb_17_port`` (env: ``PARADEDB_17_PORT``)
* ``paradedb_18_service``, ``paradedb_18_connection``, ``paradedb_18_port`` (env: ``PARADEDB_18_PORT``)
* ``paradedb_19_service``, ``paradedb_19_connection``, ``paradedb_19_port`` (env: ``PARADEDB_19_PORT``)

AlloyDB Omni
^^^^^^^^^^^^

``alloydb_omni_service`` and ``alloydb_omni_15_service`` through ``alloydb_omni_18_service`` configure shared memory
(``alloydb_omni_shm_size = "512m"``, env ``ALLOYDB_OMNI_SHM_SIZE``), a ``90``-second readiness timeout
(``alloydb_omni_startup_timeout``, env ``ALLOYDB_OMNI_STARTUP_TIMEOUT``), postmaster startup GUCs
(``alloydb_omni_command`` via :func:`~pytest_databases.docker.postgres.build_alloydb_omni_command` for versions ``17``
and ``18``, automatically adapting when ``alloydb_omni_image`` resolves to a ``:15`` or ``:16`` tag, and
``alloydb_omni_legacy_command`` for ``15`` and ``16``; override via ``ALLOYDB_OMNI_COMMAND`` or
``ALLOYDB_OMNI_LEGACY_COMMAND``), and default extension DDL so ``google_columnar_engine``, ``pg_stat_statements``,
``vector``, ``alloydb_scann``, ``google_ml_integration``, and ``alloydb_ai_nl`` are enabled out of the box across
versions ``15``–``18``, with ``pg_textsearch`` BM25 indexes enabled additionally on versions ``17`` and ``18``.
Overriding the ``alloydb_omni_command`` fixture applies to ``alloydb_omni_service``, ``alloydb_omni_17_service``, and
``alloydb_omni_18_service`` without leaking ``alloydb_omni_image`` overrides into ``17`` or ``18``. AlloyDB Omni
services keep ``alloydb_omni_shm_size`` (``"512m"``) by default while honoring ``postgres_mem_limit``,
``postgres_tmpfs``, ``postgres_env``, and ``postgres_gucs``. Local
extension DDL and GUC inspection require no cloud credentials, while remote Vertex AI or Gemini model invocations stay
in user SQL.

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

* ``alloydb_omni_image``, ``alloydb_omni_service``, ``alloydb_omni_connection``, ``alloydb_omni_port`` (env: ``ALLOYDB_OMNI_PORT``) — default image ``gcr.io/alloydb-omni/alloydbomni:18``
* ``alloydb_omni_15_service``, ``alloydb_omni_15_connection``, ``alloydb_omni_15_port`` (env: ``ALLOYDB_OMNI_15_PORT``)
* ``alloydb_omni_16_service``, ``alloydb_omni_16_connection``, ``alloydb_omni_16_port`` (env: ``ALLOYDB_OMNI_16_PORT``)
* ``alloydb_omni_17_service``, ``alloydb_omni_17_connection``, ``alloydb_omni_17_port`` (env: ``ALLOYDB_OMNI_17_PORT``)
* ``alloydb_omni_18_service``, ``alloydb_omni_18_connection``, ``alloydb_omni_18_port`` (env: ``ALLOYDB_OMNI_18_PORT``)

Configuration
-------------

PostgreSQL services can be configured using environment variables:

* ``POSTGRES_HOST``: The host address for the PostgreSQL container (default: ``"127.0.0.1"``)
* ``POSTGRES_USER``: Superuser name configured in PostgreSQL containers and ``postgres_external_service`` (default: ``"postgres"``)
* ``POSTGRES_DATABASE``: Base database name created for PostgreSQL family services and ``postgres_external_service`` (default: ``"pytest_databases"``)
* ``POSTGRES_EXTERNAL_HOST`` and ``POSTGRES_EXTERNAL_PORT``: Hostname/IP and optional TCP port (default ``5432``) used by ``postgres_external_service`` to attach to an existing server
* ``POSTGRES_STARTUP_TIMEOUT`` / ``PGVECTOR_STARTUP_TIMEOUT`` / ``PARADEDB_STARTUP_TIMEOUT`` / ``ALLOYDB_OMNI_STARTUP_TIMEOUT``: Readiness timeouts in seconds for PostgreSQL (``60``), pgvector and ParadeDB (defaulting to ``POSTGRES_STARTUP_TIMEOUT``), and AlloyDB Omni (``90``)
* ``POSTGRES_COMMAND`` / ``POSTGRES_SHM_SIZE`` / ``POSTGRES_MEM_LIMIT``: Optional postmaster command override, container ``/dev/shm`` size, and memory limit for Docker PostgreSQL services
* ``ALLOYDB_OMNI_SHM_SIZE`` / ``ALLOYDB_OMNI_COMMAND`` / ``ALLOYDB_OMNI_LEGACY_COMMAND``: Shared memory size (``"512m"``) and postmaster command overrides for AlloyDB Omni
* ``PYTEST_DATABASES_POSTGRES_BACKEND``: Default backend selector for ``postgres_any_service`` (``"docker"`` or ``"embedded"``)
* ``POSTGRES_PORT`` / ``POSTGRES_NN_PORT`` / ``PGVECTOR_PORT`` / ``PGVECTOR_NN_PORT`` / ``PARADEDB_PORT`` / ``PARADEDB_NN_PORT`` / ``ALLOYDB_OMNI_PORT`` / ``ALLOYDB_OMNI_NN_PORT``: Pin a specific host-side port for the matching service fixture. When unset, the container runtime allocates a free ephemeral port.
* ``POSTGRES_REPLICATION_PRIMARY_PORT`` / ``POSTGRES_REPLICATION_REPLICA_PORT``: Pin host-side ports for the ``postgres_replication_service`` primary and replica containers.

Service API
-----------

.. automodule:: pytest_databases.docker.postgres
    :members:
    :undoc-members:
    :show-inheritance:
