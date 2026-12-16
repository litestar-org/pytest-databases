BigQuery
========

Container fixtures for `BigQuery <https://cloud.google.com/bigquery>`_ using the `BigQuery Emulator <https://github.com/goccy/bigquery-emulator>`_.

Installation
------------

The fixture checks readiness over the emulator REST API using the Python standard library. You do not need the Google Cloud SDK to start the container:

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

.. code-block:: python

    from google.api_core.client_options import ClientOptions
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import bigquery
    from pytest_databases.docker.bigquery import BigQueryService

    pytest_plugins = ["pytest_databases.docker.bigquery"]


    def test_bigquery(bigquery_service: BigQueryService) -> None:
        assert bigquery_service.is_healthy() is True
        client = bigquery.Client(
            project=bigquery_service.project,
            client_options=ClientOptions(api_endpoint=bigquery_service.endpoint),
            credentials=AnonymousCredentials(),
        )

        job = client.query(query="SELECT 1 as one")
        resp = list(job.result())
        assert resp[0].one == 1

Available Fixtures
------------------

* ``bigquery_image``: Container image (default ``ghcr.io/goccy/bigquery-emulator:0.8.1`` via ``DEFAULT_BIGQUERY_IMAGE``, env ``BIGQUERY_IMAGE``). The tag omits a leading ``v``.
* ``bigquery_platform``: Target container platform (default ``"linux/x86_64"``). The legacy ``platform`` fixture is deprecated. Removal in ``v1.0.0``.
* ``bigquery_port``: Optional pinned host TCP port for port ``9050`` (default ``None``, env ``BIGQUERY_PORT``).
* ``bigquery_startup_timeout``: Startup timeout in seconds (default ``60`` via ``DEFAULT_BIGQUERY_STARTUP_TIMEOUT``, env ``BIGQUERY_STARTUP_TIMEOUT``).
* ``bigquery_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``bigquery_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``BIGQUERY_MEM_LIMIT``).
* ``bigquery_env``: Optional extra container environment variables (default ``None``).
* ``bigquery_service``: Yields a :class:`~pytest_databases.docker.bigquery.BigQueryService` instance. Call ``is_healthy(timeout=5.0)`` to run a ``SELECT 1`` check.
* ``bigquery_client``: Deprecated fixture returning a ``google.cloud.bigquery.Client``. Use ``bigquery_service`` instead. Removal in ``v1.0.0``.
* ``xdist_bigquery_isolation_level``: Worker isolation mode: ``"server"`` (default) or ``"database"``.

Under the default ``"server"`` isolation, single-process runs reuse one container. With ``pytest-xdist``, each worker gets its own container to avoid SQLite catalog races in ``goccy/bigquery-emulator``. With opt-in ``"database"`` isolation, workers share one emulator and each gets ``test_dataset_<worker>`` in ``BigQueryService.dataset``. Read ``bigquery_service.dataset`` instead of hard-coding it. The default ``test_dataset`` name uses an underscore so Standard SQL needs no backtick quoting.

Service API
-----------

.. automodule:: pytest_databases.docker.bigquery
   :members:
   :undoc-members:
   :show-inheritance:
