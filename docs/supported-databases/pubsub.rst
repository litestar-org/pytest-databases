Google Pub/Sub
==============

Container fixtures for `Pub/Sub <https://cloud.google.com/pubsub>`_ using the official
`Pub/Sub emulator <https://cloud.google.com/pubsub/docs/emulator>`_. The fixture runs the pinned Google Cloud CLI
emulator image and checks readiness over REST with the standard library. It does not require ``google-cloud-pubsub``
or change Google credential environment variables.

Installation
------------

Install the base package:

.. code-block:: bash

   pip install pytest-databases

Install the Pub/Sub client used by your application separately, if it needs one.

Usage
-----

Enable the plugin and pass the service details to your application. Google clients read ``PUBSUB_EMULATOR_HOST``. Set
it in your own fixture or config so your tests keep control of the process environment.

.. code-block:: python

   import pytest

   from pytest_databases.docker.pubsub import PubSubService

   pytest_plugins = ["pytest_databases.docker.pubsub"]


   @pytest.fixture
   def pubsub_environment(pubsub_service: PubSubService, monkeypatch: pytest.MonkeyPatch) -> PubSubService:
       monkeypatch.setenv("PUBSUB_EMULATOR_HOST", pubsub_service.emulator_host)
       monkeypatch.setenv("PUBSUB_PROJECT_ID", pubsub_service.project)
       return pubsub_service


   def test_publish_event(pubsub_environment: PubSubService) -> None:
       assert pubsub_environment.emulator_host == (
           f"{pubsub_environment.host}:{pubsub_environment.port}"
       )
       assert pubsub_environment.endpoint == f"http://{pubsub_environment.emulator_host}"

The fixture waits for the ``Server started`` log line. It then checks that ``GET /v1/projects/<project>/topics``
returns HTTP 200 on the mapped port. No host Google client or credentials are needed.

Available fixtures
------------------

* ``pubsub_image``: Container image (default ``gcr.io/google.com/cloudsdktool/google-cloud-cli:596.0.0-emulators``,
  env ``PUBSUB_IMAGE``). Override it to test a newer release.
* ``pubsub_project``: ``pytest-databases`` outside xdist, or ``pytest-databases-<worker>`` under xdist (for example
  ``pytest-databases-0``).
* ``pubsub_port``: Optional pinned host TCP port for port ``8085`` (default ``None``, env ``PUBSUB_PORT``).
* ``pubsub_startup_timeout``: Startup timeout in seconds (default ``60`` via ``DEFAULT_PUBSUB_STARTUP_TIMEOUT``, env
  ``PUBSUB_STARTUP_TIMEOUT``).
* ``pubsub_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``pubsub_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``PUBSUB_MEM_LIMIT``).
* ``pubsub_env``: Optional extra container environment variables (default ``None``).
* ``pubsub_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env
  ``PUBSUB_PLATFORM``).
* ``xdist_pubsub_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"`` (one transient
  ``pubsub_<worker>`` container per worker).
* ``pubsub_service``: Yields a :class:`~pytest_databases.docker.pubsub.PubSubService` with ``host``, ``port``,
  ``project``, ``emulator_host``, ``endpoint``, and ``container``.

Parallel isolation
------------------

The default ``database`` isolation shares one emulator container and assigns each xdist worker a separate project ID.
The emulator namespaces resources by project, so workers may use the same topic and subscription names. Override the
isolation fixture when a test needs a separate emulator process:

.. code-block:: python

   import pytest


   @pytest.fixture(scope="session")
   def xdist_pubsub_isolation_level() -> str:
       return "server"

Limitations
-----------

The emulator is intended for local development and can differ from the production service. IAM integration, ACL checks,
and some production features are not implemented. Data is ephemeral, and tests should not use the emulator to validate
credentials, permissions, quotas, or production delivery guarantees.

Service API
-----------

.. automodule:: pytest_databases.docker.pubsub
   :members:
   :undoc-members:
   :show-inheritance:
