Configuration
=============

``pytest-databases`` reads its settings from pytest options, ``pyproject.toml`` / ``pytest.ini`` settings, and
environment variables. They cover the container runtime (Docker or Podman), container ownership and teardown, and
``pytest-xdist`` isolation.

Container Runtime
~~~~~~~~~~~~~~~~~

Containers run on Docker or Podman. In ``auto`` mode Docker is preferred when both are reachable.

* ``--container-runtime`` (``auto``, ``docker`` or ``podman``): runtime for this run. Takes precedence over the
  ``container_runtime`` ini setting.
* ``container_runtime`` (ini): default runtime when ``--container-runtime`` is not given.
* ``PYTEST_DATABASES_CONTAINER_RUNTIME`` (falls back to ``CONTAINER_RUNTIME``): runtime when neither the option nor
  the ini setting is set. The default is ``auto``.
* ``PYTEST_DATABASES_CONTAINER_RUNTIME_ENDPOINT``, ``DOCKER_HOST`` or ``CONTAINER_HOST`` (checked in that order):
  explicit daemon endpoint, for example ``unix:///run/user/1000/podman/podman.sock``. ``CONTAINER_HOST`` marks the
  endpoint as Podman.

Without an explicit endpoint, the runtime is resolved from the current Docker context, the default Docker socket,
Podman connection files, and the rootless and rootful Podman sockets.

* ``--skip-unavailable-runtime`` / ``skip_unavailable_runtime`` (ini) / ``PYTEST_DATABASES_SKIP_UNAVAILABLE``:
  skip tests instead of failing setup when no Docker or Podman daemon is reachable (defaults to ``False``).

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
``pytest_databases_<service>_<owner>`` and carry the labels ``pytest_databases``, ``pytest_databases.owner`` (the owner
ID) and ``pytest_databases.service``. Container creation and reuse in
:class:`~pytest_databases._service.ContainerService` are serialized unconditionally by a per-service
``filelock.FileLock`` inside ``temp_dir``, protecting both ``pytest-xdist`` workers and non-xdist or threaded runs.
When :meth:`~pytest_databases._service.ContainerService.run_container` hits an HTTP ``409`` name conflict, it inspects
the existing container once and force-removes non-running orphans (``created``, ``exited``, ``dead``, or ``stopped``)
before retrying, while leaving ``running``, ``restarting``, or ``paused`` containers untouched and re-raising the
``409`` error.

At session start and end, ``pytest-databases`` only removes containers and networks whose ``pytest_databases.owner``
label matches the current session, so separate checkouts never stop each other's containers. Transient containers
(``transient=True``) are immediately killed and force-removed on context exit rather than waiting for a grace period,
unless ``--keep-containers`` is active. Each active session also holds an advisory OS file lease under its owner ID: if
two local ``pytest`` processes run against the same checkout at the same time, shared containers remain running until
the final active session exits, while stale leases from crashed processes or processes terminated with ``SIGKILL`` are
released by the kernel and cleaned up on the next run.

* ``PYTEST_DATABASES_NAMESPACE``: suffix appended to the owner ID. Set it to run two sessions from the same checkout
  at the same time without sharing containers.
* ``--keep-containers`` or ``PYTEST_DATABASES_KEEP_CONTAINERS`` (``1``, ``true``, ``yes``, ``on``, ...): leave the
  containers running after the session. The next session with the same owner ID reuses them.

:func:`~pytest_databases._service.has_active_owner_sessions` (``pytest_databases.has_active_owner_sessions(owner_id)``)
inspects whether another live session currently holds a lease for ``owner_id``.
:func:`~pytest_databases._service.stop_owned_containers` (``pytest_databases.stop_owned_containers(client, owner_id)``)
stops owned containers and automatically reaps owned networks via
:func:`~pytest_databases._service.remove_owned_networks`
(``pytest_databases.remove_owned_networks(client, owner_id)``), retrying briefly if endpoints are still detaching.
:func:`~pytest_databases._service.stop_all_containers` (``pytest_databases.stop_all_containers(client)``) removes every
container and network labelled ``pytest_databases`` regardless of owner.

Container Networks and Readiness
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Multi-container fixtures share session-scoped Docker or Podman networks created via
:meth:`~pytest_databases._service.ContainerService.ensure_network` (``ensure_network(name, *, driver="bridge",
internal=False) -> str``). ``ensure_network`` acquires a per-network ``filelock.FileLock`` inside ``temp_dir``,
matches existing networks by exact name, and applies ``pytest_databases=true``, ``pytest_databases.owner``, and
``pytest_databases.network`` (:data:`~pytest_databases._service.NETWORK_LABEL`) so owned networks are cleaned up
automatically alongside containers.

Both :meth:`~pytest_databases._service.ContainerService.run` and
:meth:`~pytest_databases._service.ContainerService.run_container` accept ``network`` and ``network_aliases`` to attach
containers at creation time and register DNS aliases via ``EndpointConfig`` before the container entrypoint starts.
``network_aliases`` requires ``network`` to be set, and ``network`` cannot be combined with ``network_mode``:

.. code-block:: python

   from pytest_databases._service import ContainerService

   def start_paired_services(container_service: ContainerService) -> str:
       network_name = container_service.ensure_network("app-mesh")
       with container_service.run(
           image="postgres:18",
           container_port=5432,
           name="mesh-primary",
           wait_for_log="database system is ready to accept connections",
           network=network_name,
           network_aliases=["primary-db"],
       ):
           return network_name

During ``wait_for_log`` readiness checks, :meth:`~pytest_databases._service.ContainerService.run` polls the trailing
``200`` log lines (``logs(tail=200)``) instead of fetching full container logs on every iteration. When reusing an
existing container (for example under ``--keep-containers`` or across ``pytest-xdist`` workers), a first tail miss
falls back once to the full container log, and a final full-log check runs before timing out. If ``wait_for_log`` or
``check`` still does not pass within ``timeout`` seconds, ``run()`` raises
:class:`~pytest_databases._service.ServiceReadinessTimeoutError` (also exported as
``pytest_databases.ServiceReadinessTimeoutError``), which inherits from both ``TimeoutError`` and ``ValueError`` (keeping
``except ValueError`` handlers compatible) and includes the trailing ``50`` lines of container logs.

Custom Container Options and File Transfers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``container_service`` (aliased as ``docker_service``) exposes ``temp_dir`` (:attr:`~pytest_databases._service.ContainerService.temp_dir`), a session-scoped temporary :class:`pathlib.Path` for cross-worker ``filelock.FileLock`` coordination and session state files.

Custom fixtures calling ``container_service.run(...)`` can pass ``user``, ``tmpfs``, ``extra_hosts``, ``volumes``,
``shm_size``, ``mem_limit``, ``entrypoint``, ``command``, ``privileged``, ``ipc_mode``, ``cap_add``, ``devices``,
``hostname``, ``network`` and ``network_aliases`` directly to the container runtime. When ``exec_after_start`` is set on
a shared container, it runs once per container under a cross-worker file lock and raises ``RuntimeError`` if the command
exits with a non-zero status.

Every container-backed service inherits from :class:`~pytest_databases.types.ServiceContainer`, which exposes ``host``,
the published host ``port``, the keyword-only :attr:`~pytest_databases.types.ServiceContainer.container_port`
(``int | None = None``) internal port, and stdlib tar-archive transfer and command helpers without requiring
``docker cp`` or host client CLIs. :meth:`~pytest_databases._service.ContainerService.run`,
:class:`~pytest_databases.docker.postgres.PostgresService`, and :class:`~pytest_databases.docker.mysql.MySQLService`
populate ``container_port``, while other provider dataclasses keep ``container_port=None`` until wired:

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

Suites targeting ``postgres_any_service`` (:class:`~pytest_databases.PostgresServiceProtocol`) can switch
between containerized PostgreSQL (``"docker"``) and local embedded binaries (``"embedded"``):

* ``--postgres-backend`` (``docker`` or ``embedded``): CLI option with highest precedence.
* ``postgres_backend`` (ini): ``[tool.pytest.ini_options]`` setting used when ``--postgres-backend`` is omitted.
* ``PYTEST_DATABASES_POSTGRES_BACKEND``: environment variable fallback before defaulting to ``"docker"``.

``resolve_postgres_backend(config)`` resolves the active :data:`~pytest_databases.PostgresBackend` and raises
``pytest.UsageError`` for unsupported values. Selecting ``"embedded"`` resolves ``postgres_any_service`` directly via
embedded PostgreSQL without probing Docker or Podman.

Proxy-Free Readiness Helpers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``pytest_databases.send_http_request``, ``pytest_databases.helpers.http_request(..., ssl_context=...)``, and
``pytest_databases.create_s3_bucket(..., timeout=10.0, ssl_context=None)`` (also exported from
``pytest_databases.helpers``) use Python's standard library with ambient ``HTTP_PROXY``, ``HTTPS_PROXY``, and
``ALL_PROXY`` variables bypassed so local container and emulator probes never route through corporate proxies.

Parallel Execution and xdist Isolation
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Services expose a session-scoped ``xdist_<backend>_isolation_level`` fixture that returns ``"database"`` or
``"server"``:

* ``"database"`` (the default): workers share one container and each worker gets its own database, schema, bucket,
  virtual host, or resource prefix, depending on the service.
* ``"server"``: each worker starts its own transient container.
* ``"template"`` (PostgreSQL family only, typed as ``PostgresXdistIsolationLevel``): workers share one container; a
  template database is built once and each worker database is cloned from it with file-level template cloning
  (``CREATE DATABASE ... TEMPLATE``). See :doc:`../supported-databases/postgres`.

BigQuery defaults to ``"server"`` (creating transient per-worker containers under ``pytest-xdist``, with opt-in
``"database"`` isolation), while SAP SQL Anywhere supports only ``"server"``, which is also its default.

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
