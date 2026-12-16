Spanner
=======

Integration with `Google Cloud Spanner <https://cloud.google.com/spanner>`_ using the `Spanner Emulator <https://cloud.google.com/spanner/docs/emulator>`_

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Bring your own client (for example ``google-cloud-spanner``). The fixture provisions the test instance and database directly through the emulator's HTTP REST API on port ``9020`` without pulling a ``cloud-sdk`` sidecar image.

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

``SpannerService.emulator_host`` formats ``f"{host}:{port}"`` for ``SPANNER_EMULATOR_HOST``. Session startup calls
:func:`~pytest_databases.docker.spanner.configure_spanner_emulator_client_guards` (re-entrant via reference counting),
setting ``SPANNER_DISABLE_BUILTIN_METRICS="true"``, shortening ``google.cloud.spanner_v1`` sync and async
``DatabaseSessionsManager._MAINTENANCE_THREAD_POLLING_INTERVAL`` to ``0.1`` seconds (restored when the last active
guard exits), raising ``database_sessions_manager`` loggers to ``WARNING``, and keeping closed-stream ``ValueError``
``callHandlers`` guards installed across fixture teardown until ``pytest_unconfigure``.

Available Fixtures
------------------

* ``spanner_image``: Container image for the Spanner emulator (default: ``gcr.io/cloud-spanner-emulator/emulator:latest``).
* ``spanner_project``: Google Cloud project ID (default: ``emulator-test-project``).
* ``spanner_instance_name``: Spanner instance ID (default: ``emulator-test-instance``).
* ``spanner_database_name``: Spanner database ID (default: ``emulator-test-database``).
* ``spanner_startup_timeout``: Maximum seconds to wait for emulator readiness (default: ``60`` via ``DEFAULT_SPANNER_STARTUP_TIMEOUT``, env ``SPANNER_STARTUP_TIMEOUT``).
* ``xdist_spanner_isolation_level``: ``"database"`` (default, per-worker database in a shared emulator) or ``"server"`` (per-worker container).
* ``spanner_service``: Provides a running ``SpannerService`` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.spanner
   :members:
   :undoc-members:
   :show-inheritance:
