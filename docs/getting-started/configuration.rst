Configuration
=============

``pytest-databases`` reads its settings from pytest options, ``pyproject.toml`` / ``pytest.ini`` settings, and
environment variables. They cover the container runtime (Docker or Podman), container ownership and teardown, and
``pytest-xdist`` isolation.

Container Runtime
~~~~~~~~~~~~~~~~~

Containers run on Docker or Podman. In ``auto`` mode, Docker is preferred when both are reachable.

* ``--container-runtime`` (``auto``, ``docker``, or ``podman``): runtime for this run. Overrides the
  ``container_runtime`` ini setting.
* ``container_runtime`` (ini): default runtime when ``--container-runtime`` is omitted.
* ``PYTEST_DATABASES_CONTAINER_RUNTIME`` (falls back to ``CONTAINER_RUNTIME``): runtime when neither the CLI option nor
  the ini setting is set. Defaults to ``auto``.
* ``PYTEST_DATABASES_CONTAINER_RUNTIME_ENDPOINT``, ``DOCKER_HOST``, or ``CONTAINER_HOST`` (checked in that order):
  explicit daemon endpoint, such as ``unix:///run/user/1000/podman/podman.sock``. ``CONTAINER_HOST`` marks the endpoint
  as Podman.
* ``PYTEST_DATABASES_HOST``: reachable hostname or IP override returned when resolving container ports (useful in
  Docker-in-Docker setups connecting via ``unix://`` sockets to a sibling service host).

Without an explicit endpoint, ``pytest-databases`` checks the current Docker context, the default Docker socket, Podman
connection files, and the rootless and rootful Podman sockets.

* ``--skip-unavailable-runtime`` / ``skip_unavailable_runtime`` (ini) / ``PYTEST_DATABASES_SKIP_UNAVAILABLE``:
  skip tests instead of failing setup when no Docker or Podman daemon is reachable. Defaults to ``False``.

.. code-block:: toml

   [tool.pytest.ini_options]
   container_runtime = "podman"

Podman
------

Start the Podman API socket before running the tests. ``auto`` mode finds the rootless socket
(``$XDG_RUNTIME_DIR/podman/podman.sock``) and the rootful socket (``/run/podman/podman.sock``):

.. code-block:: bash

   systemctl --user enable --now podman.socket
   pytest --container-runtime=podman

The ``container_runtime``, ``container_client`` and ``container_service`` fixtures expose the resolved runtime, a
Docker SDK client connected to it, and the session's container manager. ``docker_client`` and ``docker_service``
remain as aliases.

Container Ownership and Teardown
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Each session derives an owner ID from the pytest root path. Containers are named
``pytest_databases_<service>_<owner>`` and carry the labels ``pytest_databases``, ``pytest_databases.owner``, and
``pytest_databases.service``.

:class:`~pytest_databases._service.ContainerService` guards every container creation and reuse with a per-service
``filelock.FileLock`` inside ``temp_dir``. That lock protects ``pytest-xdist`` workers, non-xdist runs, and threads.
On an HTTP ``409`` name conflict, :meth:`~pytest_databases._service.ContainerService.run_container` inspects the
existing container once. It force-removes non-running orphans (``created``, ``exited``, ``dead``, or ``stopped``) and
retries. Running, restarting, or paused containers stay untouched and the ``409`` error is re-raised.

At session start and end, ``pytest-databases`` removes only containers and networks with the current session's
``pytest_databases.owner`` label. Separate checkouts never stop each other's containers. Transient containers
(``transient=True``) are killed and force-removed on context exit unless ``--keep-containers`` is active.

Each active session holds an OS file lease under its owner ID. If two ``pytest`` processes run against the same
checkout at once, shared containers stay up until the last session exits. When a process crashes or gets ``SIGKILL``,
the kernel releases its lease and the next run cleans up.

* ``--session-id`` / ``session_id`` (ini) / ``PYTEST_DATABASES_NAMESPACE``: suffix appended to the owner ID (checked in
  that order). Set it to run multiple sessions from the same checkout without sharing containers.
* ``--keep-containers`` or ``PYTEST_DATABASES_KEEP_CONTAINERS`` (``1``, ``true``, ``yes``, ``on``, ...): leave
  containers running after the session. The next session with the same owner ID reuses them.

Cleanup and lease helpers exported from ``pytest_databases``:

* :func:`~pytest_databases._service.has_active_owner_sessions` checks whether another live session holds a lease for
  ``owner_id``.
* :func:`~pytest_databases._service.stop_owned_containers` stops owned containers and removes owned networks with
  :func:`~pytest_databases._service.remove_owned_networks`.
* :func:`~pytest_databases._service.remove_owned_networks` removes owned networks, retrying briefly while endpoints
  detach.
* :func:`~pytest_databases._service.stop_all_containers` removes every container and network labelled
  ``pytest_databases``, regardless of owner.

Container Networks and Readiness
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Multi-container fixtures share session-scoped Docker or Podman networks created with
:meth:`~pytest_databases._service.ContainerService.ensure_network`. It acquires a per-network ``filelock.FileLock``
inside ``temp_dir`` and reuses existing networks that match by exact name. New networks carry ``pytest_databases=true``,
``pytest_databases.owner``, and ``pytest_databases.network`` (:data:`~pytest_databases._service.NETWORK_LABEL`) so
session teardown removes them with the containers.

Both :meth:`~pytest_databases._service.ContainerService.run` and
:meth:`~pytest_databases._service.ContainerService.run_container` accept ``network`` and ``network_aliases``.
Containers attach at creation time and register DNS aliases through ``EndpointConfig`` before the entrypoint starts.
``network_aliases`` requires ``network``. Do not combine ``network`` with ``network_mode``:

.. code-block:: python

   from pytest_databases._service import ContainerService

   def start_paired_services(container_service: ContainerService) -> str:
       network_name = container_service.ensure_network("app-mesh")
       with container_service.run(
           image="postgres:19",
           container_port=5432,
           name="mesh-primary",
           wait_for_log="database system is ready to accept connections",
           network=network_name,
           network_aliases=["primary-db"],
       ):
           return network_name

Built-in streaming read-replica fixtures use these helpers to pair primary and replica containers on an isolated
network. See ``postgres_replication_service`` in :doc:`../supported-databases/postgres` and
``mysql_replication_service`` in :doc:`../supported-databases/mysql`.

During ``wait_for_log`` checks, :meth:`~pytest_databases._service.ContainerService.run` polls the last ``200`` log
lines (``logs(tail=200)``). When reusing a container (under ``--keep-containers`` or across ``pytest-xdist`` workers),
a first tail miss falls back once to the full log. A final full-log check also runs before timeout.

If ``wait_for_log`` or ``check`` does not pass within ``timeout`` seconds, ``run()`` raises
:class:`~pytest_databases._service.ServiceReadinessTimeoutError`. It is also exported from ``pytest_databases``,
inherits from ``TimeoutError`` and ``ValueError``, and includes the last ``50`` lines of container logs.

Custom Container Options and File Transfers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``container_service`` (aliased as ``docker_service``) exposes :attr:`~pytest_databases._service.ContainerService.temp_dir`.
This session-scoped :class:`pathlib.Path` holds cross-worker ``filelock.FileLock`` files and session state.

Custom fixtures calling ``container_service.run(...)`` forward runtime flags such as ``user``, ``tmpfs``,
``extra_hosts``, ``volumes``, ``shm_size``, ``mem_limit``, ``entrypoint``, ``command``, ``privileged``, ``ipc_mode``,
``cap_add``, ``devices``, ``hostname``, ``network``, and ``network_aliases``. On shared containers,
``exec_after_start`` runs once under a cross-worker file lock and raises ``RuntimeError`` on a non-zero exit code.

Every container-backed service inherits from :class:`~pytest_databases.types.ServiceContainer`. It provides ``host``,
the published host ``port``, the keyword-only :attr:`~pytest_databases.types.ServiceContainer.container_port`
(``int | None = None``), and standard-library tar transfers and command execution without ``docker cp``.
:meth:`~pytest_databases._service.ContainerService.run`,
:class:`~pytest_databases.docker.postgres.PostgresService`, and :class:`~pytest_databases.docker.mysql.MySQLService`
populate ``container_port``. Other provider dataclasses leave it as ``None`` until wired.

``ServiceContainer`` also provides these transfer and command helpers:

* ``service.copy_to(source, destination_dir, *, arcname=None, mode=None, uid=None, gid=None)``
  (:func:`~pytest_databases.types.copy_to_container`): upload a host file or directory into the running container,
  creating missing parent directories automatically.
* ``service.copy_from(source, destination, *, strip_components=False)``
  (:func:`~pytest_databases.types.copy_from_container`): extract a file or directory from the container into a host
  directory while rejecting path traversal, special device entries, and escaping links.
* ``service.exec_command(command, *, user=None, workdir=None, env=None)``
  (:func:`~pytest_databases.types.exec_container_command`): execute a command inside the container and return
  ``(exit_code, output_bytes)``.

PostgreSQL Backend Selection
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Suites targeting ``postgres_any_service`` (:class:`~pytest_databases.types.PostgresServiceProtocol`) can switch
between containerized PostgreSQL (``"docker"``) and local embedded binaries (``"embedded"``):

* ``--postgres-backend`` (``docker`` or ``embedded``): CLI option with highest precedence.
* ``postgres_backend`` (ini): ``[tool.pytest.ini_options]`` setting used when ``--postgres-backend`` is omitted.
* ``PYTEST_DATABASES_POSTGRES_BACKEND``: environment variable fallback before defaulting to ``"docker"``.

``resolve_postgres_backend(config)`` returns the active :data:`~pytest_databases.types.PostgresBackend` and raises
``pytest.UsageError`` for unsupported values. Selecting ``"embedded"`` uses embedded PostgreSQL directly without
probing Docker or Podman.

Proxy-Free Readiness Helpers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``pytest_databases.send_http_request``, ``pytest_databases.helpers.http_request``, and
``pytest_databases.create_s3_bucket`` use Python's standard library and bypass ``HTTP_PROXY``, ``HTTPS_PROXY``, and
``ALL_PROXY``. Local container and emulator probes never route through corporate proxies.

Parallel Execution and xdist Isolation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Services expose a session-scoped ``xdist_<backend>_isolation_level`` fixture that returns ``"database"``,
``"server"``, or (for PostgreSQL) ``"template"``:

* ``"database"`` (default for most providers): workers share one container and each worker gets its own database,
  schema, bucket, virtual host, or resource prefix.
* ``"server"``: each worker starts its own transient container.
* ``"template"`` (PostgreSQL family only, typed as ``PostgresXdistIsolationLevel``): workers share one container. A
  template database is built once, and each worker clones it with ``CREATE DATABASE ... TEMPLATE``. See
  :doc:`../supported-databases/postgres`.

BigQuery, Elasticsearch, MailDotNull, Mailpit, and Teradata default to ``"server"`` (one container per worker).
SAP SQL Anywhere supports only ``"server"``, which is also its default.

Override the fixture in ``conftest.py`` to change the level:

.. code-block:: python

   import pytest
   from pytest_databases.types import XdistIsolationLevel

   @pytest.fixture(scope="session")
   def xdist_postgres_isolation_level() -> XdistIsolationLevel:
       return "server"

Accessing Configuration in Tests
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

The effective configuration values are available as attributes on the service fixture objects:

.. code-block:: python

   from pytest_databases.docker.postgres import PostgresService

   def test_postgres_config_access(postgres_service: PostgresService) -> None:
       assert postgres_service.user == "postgres"
       assert postgres_service.password == "super-secret"
       assert isinstance(postgres_service.port, int)
       assert postgres_service.port > 0
