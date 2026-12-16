Embedded PostgreSQL
===================

Runs a local `PostgreSQL <https://www.postgresql.org/>`_ server without Docker or Podman.

Overview
--------

``pytest_databases.embedded.postgres`` runs ``initdb`` and ``postgres`` in a temporary
directory on a loopback TCP port. When ``embedded_postgres_locale`` is unset, it tries
``--locale=C.UTF-8``, then ``en_US.UTF-8``, then ``--no-locale`` on locale errors.
Setting ``embedded_postgres_locale`` (or ``EMBEDDED_POSTGRES_LOCALE``) passes that
locale directly with no fallback.

The cluster uses ``trust`` auth with an empty default ``password`` and disables Unix
sockets. It appends throwaway speed defaults from ``DEFAULT_EMBEDDED_POSTGRES_CONF``
(``fsync = off``, ``synchronous_commit = off``, ``full_page_writes = off``,
``shared_buffers = 32MB``, ``max_connections = 100``). Override or extend them through
``embedded_postgres_conf``.

SQL helpers run over the stdlib PostgreSQL v3 wire client, which supports ``trust``,
cleartext, MD5, and ``SCRAM-SHA-256``. Neither ``psql`` nor a Python driver is needed.
``EmbeddedPostgresService`` implements
:class:`~pytest_databases.types.PostgresServiceProtocol`, matching Docker and external
services in :doc:`postgres`.

Installation
------------

Install the ``embedded-postgres`` extra (see :doc:`../getting-started/installation` for
other installers). It pulls in ``pgembed`` on Python 3.12+ and ``pgserver`` on Python
3.11 for the server binaries:

.. code-block:: bash

    pip install "pytest-databases[embedded-postgres]"

Without the extra, binary lookup checks these locations in order:

1. The ``embedded_postgres_bin_dir`` fixture.
2. The ``PG_BIN_DIR`` environment variable.
3. The ``pgembed`` or ``pgserver`` packages.
4. ``PATH``, then ``pg_config --bindir``.
5. Common install paths (``/usr/lib/postgresql/*/bin``, Homebrew ``postgresql@*``, and ``/usr/pgsql-*``).

Only ``initdb`` and ``postgres`` are required. ``pg_ctl`` is used for shutdown when present.

Usage Example
-------------

.. code-block:: python

    import psycopg
    from pytest_databases.embedded.postgres import EmbeddedPostgresService

    pytest_plugins = ["pytest_databases.embedded.postgres"]


    def test_embedded_postgres(embedded_postgres_service: EmbeddedPostgresService) -> None:
        with psycopg.connect(embedded_postgres_service.dsn) as conn:
            row = conn.execute("SELECT 1").fetchone()
            assert row is not None and row[0] == 1


    def test_exec_sql(embedded_postgres_service: EmbeddedPostgresService) -> None:
        exit_code, output = embedded_postgres_service.exec_sql("SELECT current_database()", tuples_only=True)
        assert exit_code == 0
        assert output.strip().decode() == embedded_postgres_service.database

``exec_sql`` returns ``(exit_code, output)`` as ``tuple[int, bytes]``, matching
:meth:`~pytest_databases.docker.postgres.PostgresService.exec_sql`. Rows are separated
by newlines with ``|`` between columns. Exit code ``1`` marks an SQL error and ``2``
marks a connection failure.

Portable PostgreSQL Backend Switching
-------------------------------------

Use ``postgres_any_service`` typed as
:class:`~pytest_databases.types.PostgresServiceProtocol` to target either Docker or
embedded PostgreSQL:

.. code-block:: python

    from pytest_databases import PostgresServiceProtocol

    pytest_plugins = ["pytest_databases.embedded.postgres"]


    def test_portable_postgres(postgres_any_service: PostgresServiceProtocol) -> None:
        exit_code, output = postgres_any_service.exec_sql("SELECT 1", tuples_only=True, timeout=30.0)
        assert exit_code == 0
        assert output.strip() == b"1"

Switch backends with ``--postgres-backend=embedded``, ini
``postgres_backend = "embedded"``, or ``PYTEST_DATABASES_POSTGRES_BACKEND=embedded``.
Precedence runs from CLI flag, to ini option, to environment variable, to ``"docker"``.

Both plugins delegate to
:func:`~pytest_databases.embedded.postgres.provide_postgres_any_service`. Suites that
register only ``pytest_databases.docker.postgres`` still resolve local binaries lazily
without probing Docker or Podman. If ``embedded_postgres_conf`` is unset under the
embedded backend, it falls back to ``postgres_gucs`` when registered.

Isolation and Template Databases
--------------------------------

``xdist_embedded_postgres_isolation_level`` controls database creation:

* ``"template"`` (default): builds a template once from
  ``embedded_postgres_template_setup`` and clones each worker database from it. Workers
  share one cluster and get ``pytest_databases_<worker>`` (or ``pytest_databases``
  without xdist).
* ``"database"``: shares one cluster, with an empty database per worker.
* ``"server"``: starts a separate cluster per worker.

Under xdist ``"template"`` or ``"database"`` isolation, each worker holds a ``filelock``
lease file beside the shared cluster state. When a worker exits or crashes under
``SIGKILL``, surviving workers remove stale leases and drop the worker database. The
shared postmaster stops and deletes its data directory only after the last lease clears.
Template creation, cloning, and drops share a cluster lock so workers do not race.

.. code-block:: python

    import pytest
    from pytest_databases.embedded.postgres import EmbeddedPostgresService

    pytest_plugins = ["pytest_databases.embedded.postgres"]


    @pytest.fixture(scope="session")
    def embedded_postgres_template_setup() -> list[str]:
        return [
            "CREATE TABLE users (id serial PRIMARY KEY, username text NOT NULL)",
            "INSERT INTO users (username) VALUES ('alice')",
        ]


    def test_worker_database(embedded_postgres_service: EmbeddedPostgresService) -> None:
        exit_code, output = embedded_postgres_service.exec_sql("SELECT count(*) FROM users")
        assert exit_code == 0
        assert output == b"1"

Setup can also be a list of ``.sql`` paths or a callable that receives the staging
service:

.. code-block:: python

    from collections.abc import Callable

    import pytest
    from pytest_databases.embedded.postgres import EmbeddedPostgresService


    @pytest.fixture(scope="session")
    def embedded_postgres_template_setup() -> Callable[[EmbeddedPostgresService], None]:
        def setup(service: EmbeddedPostgresService) -> None:
            exit_code, output = service.exec_sql("CREATE TABLE users (id serial PRIMARY KEY)")
            assert exit_code == 0, output

        return setup

SQL text and file contents are hashed into the template name, so schema changes build a
new template. Callables cannot be hashed; return their inputs from
``embedded_postgres_template_fingerprint_sources``. The template helpers work as
described in :doc:`postgres`.

Available Fixtures
------------------

* ``embedded_postgres_service``: Yields an :class:`~pytest_databases.embedded.postgres.EmbeddedPostgresService` for this process's database (default ``password=""`` with ``trust`` auth).
* ``postgres_any_service``: Cross-backend session fixture yielding a :class:`~pytest_databases.types.PostgresServiceProtocol` (uses ``embedded_postgres_service`` under ``--postgres-backend=embedded``).
* ``embedded_postgres_user``: Superuser name (default ``"postgres"``).
* ``embedded_postgres_database``: Base database name (default ``"pytest_databases"``, or ``pytest_databases_<worker>`` under xdist).
* ``embedded_postgres_port``: Server port (default ``0``, picks a free port).
* ``embedded_postgres_startup_timeout``: Startup timeout in seconds (default ``30.0``, env ``EMBEDDED_POSTGRES_STARTUP_TIMEOUT``).
* ``embedded_postgres_locale``: Optional ``initdb --locale=...`` override passed with no fallback (default ``None``, env ``EMBEDDED_POSTGRES_LOCALE``).
* ``embedded_postgres_conf``: Optional ``postgresql.conf`` mapping merged over ``DEFAULT_EMBEDDED_POSTGRES_CONF`` (default ``None``). Parameter names are validated, newlines are rejected, and values are quoted. Falls back to ``postgres_gucs`` under ``postgres_any_service --postgres-backend=embedded``.
* ``embedded_postgres_init_sql``: Optional SQL statements or ``.sql`` paths run against the provisioned database (default ``None``). Falls back to ``postgres_init_sql`` under ``postgres_any_service --postgres-backend=embedded``.
* ``embedded_postgres_initdb_args``: Optional extra CLI flags appended to ``initdb`` when initializing the cluster (default ``None``).
* ``embedded_postgres_bin_dir``: Directory holding ``initdb`` and ``postgres`` (default ``None``).
* ``xdist_embedded_postgres_isolation_level``: ``"template"`` (default), ``"database"``, or ``"server"``.
* ``embedded_postgres_template_name``: Template name prefix (``None`` means ``"pytest_databases_template"``).
* ``embedded_postgres_template_setup``: SQL statements, ``.sql`` paths, or a callable that builds the template.
* ``embedded_postgres_template_fingerprint_sources``: Extra strings, bytes, files, or directories hashed into the template name.
* ``embedded_postgres_template_lock_dir``: Directory for the template lock file (``None`` means the system temp directory).

To start a cluster outside pytest fixtures, call
:func:`~pytest_databases.embedded.postgres.provide_embedded_postgres_service` (default
``timeout=15.0``). It accepts ``password``, ``init_sql``, ``locale``, and
``postgresql_conf``. Set ``cleanup_mode="delete"`` to remove a temporary data directory
on exit, or ``"keep"`` to inspect it. A ``data_dir`` you pass is never deleted.

For custom backend switching, call
:func:`~pytest_databases.embedded.postgres.provide_postgres_any_service`.

Service API
-----------

.. automodule:: pytest_databases.embedded.postgres
    :members:
    :undoc-members:
    :show-inheritance:
    :exclude-members: PostgresServiceProtocol
