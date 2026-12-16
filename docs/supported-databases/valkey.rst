Valkey
======

Integration with `Valkey <https://valkey.io/>`_ using the `Valkey Docker Image <https://hub.docker.com/_/valkey>`_.

Installation
------------

.. code-block:: bash

   pip install pytest-databases valkey

Startup checks send a RESP ``PING`` over a Python standard-library TCP socket, so no client package is needed to start the container. The ``valkey`` extra is empty for compatibility, so install ``valkey`` directly if your tests import it.

Usage Example
-------------

.. code-block:: python

    from valkey import Valkey
    from pytest_databases.docker.valkey import ValkeyService

    pytest_plugins = ["pytest_databases.docker.valkey"]

    def test_valkey(valkey_service: ValkeyService) -> None:
        client = Valkey(
            host=valkey_service.host,
            port=valkey_service.port,
            db=valkey_service.db,
        )
        client.set("test_key", "test_value")
        assert client.get("test_key") == b"test_value"

Available Fixtures
------------------

* ``valkey_port``: Host port for the Valkey service.
* ``valkey_host``: Host address for the Valkey service.
* ``valkey_image``: Container image for Valkey (default: ``"valkey/valkey:latest"``).
* ``valkey_service``: Returns a ``ValkeyService`` with ``host``, ``port``, ``container``, ``db``, and ``url``.
* ``xdist_valkey_isolation_level``: ``"database"`` (default) or ``"server"``.

Under ``pytest-xdist`` with ``"database"`` isolation, workers share one container and each uses its own logical
database (``ValkeyService.db``). A new shared container starts for every 16 workers. With ``"server"`` isolation,
each worker gets its own container.

Service API
-----------

.. automodule:: pytest_databases.docker.valkey
   :members:
   :undoc-members:
   :show-inheritance:
