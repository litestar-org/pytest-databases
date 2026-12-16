Redis
=====

Integration with `Redis <https://redis.io/>`_, `KeyDB <https://docs.keydb.dev/>`_, and `Dragonfly <https://www.dragonflydb.io/>`_. KeyDB and Dragonfly speak the Redis wire protocol, so a ``redis.Redis`` client works with all three.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Startup checks send a RESP ``PING`` over a Python standard-library TCP socket. You do not need the ``redis`` package or a sidecar container to start these services. Install ``redis`` (or ``pytest-databases[redis]``) if your tests import it.

Usage Example
-------------

.. code-block:: python

    import redis
    from pytest_databases.docker.redis import RedisService

    pytest_plugins = ["pytest_databases.docker.redis"]

    def test_redis(redis_service: RedisService) -> None:
        client = redis.Redis(
            host=redis_service.host,
            port=redis_service.port,
            db=redis_service.db,
        )
        client.set("test_key", "test_value")
        assert client.get("test_key") == b"test_value"

    def test_keydb(keydb_service: RedisService) -> None:
        client = redis.Redis(host=keydb_service.host, port=keydb_service.port, db=keydb_service.db)
        client.set("test_key", "test_value")
        assert client.get("test_key") == b"test_value"

    def test_dragonfly(dragonfly_service: RedisService) -> None:
        client = redis.Redis(host=dragonfly_service.host, port=dragonfly_service.port, db=dragonfly_service.db)
        client.set("test_key", "test_value")
        assert client.get("test_key") == b"test_value"

Available Fixtures
------------------

* ``redis_port``: Host port for the Redis service.
* ``redis_host``: Host address for the Redis service.
* ``redis_image``: Container image for Redis (default: ``"redis:latest"``).
* ``redis_service``: Returns a ``RedisService`` with ``host``, ``port``, ``container``, ``db``, and ``url``.

Compatible services share the same fixture pattern:

* ``dragonfly_port``, ``dragonfly_host``, ``dragonfly_image``, ``dragonfly_service``: Default image is
  ``"docker.dragonflydb.io/dragonflydb/dragonfly"``.
* ``keydb_port``, ``keydb_host``, ``keydb_image``, ``keydb_service``: Default image is ``"eqalpha/keydb"``.
* ``xdist_redis_isolation_level``: ``"database"`` (default) or ``"server"``, shared by Redis, KeyDB, and Dragonfly.

Under ``pytest-xdist`` with ``"database"`` isolation, workers share one container and each uses its own logical
database (``RedisService.db``). A new shared container starts for every 16 workers. With ``"server"`` isolation,
each worker gets its own container.

Service API
-----------

.. automodule:: pytest_databases.docker.redis
   :members:
   :undoc-members:
   :show-inheritance:
