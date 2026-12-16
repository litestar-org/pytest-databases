Redpanda
========

Integration with `Redpanda <https://www.redpanda.com/>`_, a Kafka-compatible
streaming platform. The fixture starts a single development broker without
installing or importing a Python Kafka client.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install the Kafka client your application uses separately if your tests need
one. Startup checks run ``rpk`` inside the container and probe Kafka metadata
over a standard-library socket. No Kafka client package is required to start the
broker.

Docker Image
------------

The default image is ``docker.redpanda.com/redpandadata/redpanda:v26.3.2``. It
works with Docker and Podman through the active container runtime. See
:doc:`../getting-started/configuration`.

Configuration
-------------

* ``REDPANDA_IMAGE``: Environment override for the container image (default:
  ``docker.redpanda.com/redpandadata/redpanda:v26.3.2``).
* ``REDPANDA_PORT``: Optional environment override for a fixed host port. By
  default, the runtime picks a free port.
* ``xdist_redpanda_isolation_level``: Fixture returning ``"database"`` (default)
  or ``"server"``.

Usage Example
-------------

``RedpandaService.bootstrap_servers`` holds the host-reachable Kafka endpoint
for your Kafka client. ``topic_prefix`` gives each xdist worker a unique prefix
under ``"database"`` isolation.

This smoke test stays clientless by running ``rpk`` inside the container:

.. code-block:: python

   from pytest_databases.docker.redpanda import RedpandaService

   pytest_plugins = ["pytest_databases.docker.redpanda"]


   def test_redpanda(redpanda_service: RedpandaService) -> None:
       topic = f"{redpanda_service.topic_prefix}events"
       result = redpanda_service.container.exec_run(
           [
               "rpk",
               "topic",
               "create",
               topic,
               "-X",
               "brokers=127.0.0.1:9092",
           ]
       )
       assert result.exit_code == 0
       assert redpanda_service.bootstrap_servers == (
           f"{redpanda_service.host}:{redpanda_service.port}"
       )

Parallel Testing (xdist)
------------------------

With default ``"database"`` isolation, workers share one broker. Each worker
gets a topic prefix such as ``pytest_databases_0_``. Without xdist, the prefix
is ``pytest_databases_``. Prefix every topic your tests create with
``redpanda_service.topic_prefix``.

Override the fixture to return ``"server"`` when each worker needs a separate
broker:

.. code-block:: python

   import pytest


   @pytest.fixture(scope="session")
   def xdist_redpanda_isolation_level():
       return "server"

Server isolation starts one transient container per worker and sets
``topic_prefix`` to an empty string.

Available Fixtures
------------------

* ``redpanda_image``: Container image reference (env ``REDPANDA_IMAGE``).
* ``redpanda_port``: Optional fixed host port (env ``REDPANDA_PORT``).
* ``redpanda_service``: Returns a ``RedpandaService`` with ``host``, ``port``,
  ``container``, ``bootstrap_servers``, and ``topic_prefix``.
* ``xdist_redpanda_isolation_level``: ``"database"`` (default) or ``"server"``
  isolation.

.. note::

   This fixture exposes Redpanda by name. It does not define a ``kafka_service``
   alias or claim full Apache Kafka compatibility.

Service API
-----------

.. automodule:: pytest_databases.docker.redpanda
   :members:
   :undoc-members:
   :show-inheritance:
