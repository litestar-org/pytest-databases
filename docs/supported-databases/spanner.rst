Spanner
=======

Container fixtures for `Spanner <https://cloud.google.com/spanner>`_ using the `Spanner Emulator <https://cloud.google.com/spanner/docs/emulator>`_.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install your own client, such as ``google-cloud-spanner``. The fixture creates the test instance and database over the emulator REST API on port ``9020``. It does not pull a ``cloud-sdk`` sidecar image.

Usage Example
-------------

.. code-block:: python

    from google.api_core.client_options import ClientOptions
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import spanner
    from pytest_databases.docker.spanner import SpannerService

    pytest_plugins = ["pytest_databases.docker.spanner"]


    def test_spanner_service(spanner_service: SpannerService, monkeypatch) -> None:
        monkeypatch.setenv("SPANNER_EMULATOR_HOST", spanner_service.emulator_host)
        client = spanner.Client(
            project=spanner_service.project,
            credentials=AnonymousCredentials(),
            client_options=ClientOptions(api_endpoint=spanner_service.endpoint),
        )
        instance = client.instance(spanner_service.instance_name)
        database = instance.database(spanner_service.database_name)
        with database.snapshot() as snapshot:
            row = next(iter(snapshot.execute_sql("SELECT 1")))
        assert row[0] == 1

``SpannerService.emulator_host`` formats ``host:port`` for ``SPANNER_EMULATOR_HOST``.
During ``pytest_configure`` and session startup in
:func:`~pytest_databases.docker.spanner.configure_spanner_emulator_client_guards`, ``SPANNER_DISABLE_BUILTIN_METRICS``
defaults to ``"true"`` when unset. The guard uses reference counting so nested callers share one guard.

The guard lowers sync and async ``DatabaseSessionsManager._MAINTENANCE_THREAD_POLLING_INTERVAL`` to ``0.1`` seconds
and restores it on exit. It raises session-manager loggers to ``WARNING`` and suppresses
``Created multiplexed session.`` logs by default. Closed-stream ``callHandlers`` guards stay active until
``pytest_unconfigure`` runs.

Available Fixtures
------------------

* ``spanner_image``: Container image (default ``gcr.io/cloud-spanner-emulator/emulator:latest``).
* ``spanner_project``: Google Cloud project ID (default ``emulator-test-project``).
* ``spanner_instance_name``: Spanner instance ID (default ``emulator-test-instance``).
* ``spanner_database_name``: Spanner database ID (default ``emulator-test-database``).
* ``spanner_port``: Optional pinned host TCP port for gRPC port ``9010`` (default ``None``, env ``SPANNER_PORT``).
* ``spanner_startup_timeout``: Startup timeout in seconds (default ``60`` via ``DEFAULT_SPANNER_STARTUP_TIMEOUT``, env
  ``SPANNER_STARTUP_TIMEOUT``).
* ``spanner_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``spanner_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``SPANNER_MEM_LIMIT``).
* ``spanner_env``: Optional extra container environment variables (default ``None``).
* ``spanner_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env
  ``SPANNER_PLATFORM``).
* ``xdist_spanner_isolation_level``: Worker isolation mode: ``"database"`` (default, per-worker database in one shared
  emulator) or ``"server"`` (per-worker container).
* ``spanner_service``: Yields a running :class:`~pytest_databases.docker.spanner.SpannerService` instance.
* ``spanner_connection``: Deprecated client fixture returning ``google.cloud.spanner.Client``. Use ``spanner_service``
  instead. Removal in ``v1.0.0``.

Service API
-----------

.. automodule:: pytest_databases.docker.spanner
   :members:
   :undoc-members:
   :show-inheritance:
