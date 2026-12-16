MongoDB
=======

Integration with `MongoDB <https://www.mongodb.com/>`_, a document database.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

The fixture starts MongoDB and checks readiness with the container's bundled ``mongosh`` shell. Install the client library your application uses, such as `PyMongo <https://pymongo.readthedocs.io/>`_. The ``mongodb`` extra is empty, so install your client directly.

Usage Example
-------------

.. code-block:: python

    import pymongo
    from pytest_databases.docker.mongodb import MongoDBService

    pytest_plugins = ["pytest_databases.docker.mongodb"]

    def test_mongodb_service(mongodb_service: MongoDBService) -> None:
        client = pymongo.MongoClient(mongodb_service.uri)
        try:
            client.admin.command("ping")
            db = client[mongodb_service.database]
            collection = db["mycollection"]
            collection.insert_one({"name": "test_document", "value": 1})
            result = collection.find_one({"name": "test_document"})
            assert result is not None
            assert result["value"] == 1
        finally:
            client.close()

Replica Sets and Query Profiling
--------------------------------

To start a single-node replica set, set ``MONGODB_REPLICA_SET`` or override ``mongodb_replica_set`` with a name such as ``"rs0"``. The fixture initializes the replica set and waits until a writable primary is elected.

When authentication is enabled, startup creates an internal ``0400`` ``--keyFile`` automatically. ``mongodb_service.uri`` adds ``replicaSet`` and ``directConnection=true`` for transactions, change streams, status checks, and oplog reads.

To run without authentication, set ``MONGODB_USER=""`` or override ``mongodb_username`` to return ``None``.

Use :meth:`~pytest_databases.docker.mongodb.MongoDBService.exec_js` to run JavaScript inside the container with ``mongosh``. The module also exports :func:`~pytest_databases.docker.mongodb.exec_mongosh` for direct container calls. Call :meth:`~pytest_databases.docker.mongodb.MongoDBService.set_profiling_level` to configure query profiling in ``system.profile``.

Custom fixtures built on :func:`~pytest_databases.docker.mongodb.provide_mongodb_service` accept these options:

* Startup options: ``command``, ``env``, ``platform``, and ``timeout``.
* Resource limits: ``shm_size``, ``mem_limit``, and ``tmpfs``.
* Initialization and profiling: ``init_js``, ``profiling_level``, and ``slow_ms``.

Available Fixtures
------------------

* ``mongodb_service``: Returns a :class:`~pytest_databases.docker.mongodb.MongoDBService` with ``host``, ``port``,
  ``container``, ``uri``, ``username``, ``password``, ``database``, ``replica_set``, ``exec_js()``, and
  ``set_profiling_level()``.
* ``mongodb_image``: Container image name (default: ``"mongo:latest"``, env ``MONGODB_IMAGE``).
* ``mongodb_username``: Root username (default: ``"mongo_user"``, env ``MONGODB_USER``). Set ``MONGODB_USER=""`` to
  disable authentication and return ``None``.
* ``mongodb_password``: Root password (default: ``"mongo_password"``, env ``MONGODB_PASSWORD``).
* ``mongodb_database_name``: Base database name (default: ``"pytest_db"``, env ``MONGODB_DATABASE``). Under
  ``pytest-xdist`` ``"database"`` isolation, each worker uses ``<mongodb_database_name>_<worker>``.
* ``mongodb_port``: Optional pinned host TCP port (default: ``None``, env ``MONGODB_PORT``).
* ``mongodb_startup_timeout``: Startup timeout in seconds (default: ``120``, env ``MONGODB_STARTUP_TIMEOUT``).
* ``mongodb_shm_size``: Optional ``/dev/shm`` size such as ``"256m"`` (default: ``None``, env ``MONGODB_SHM_SIZE``).
* ``mongodb_mem_limit``: Optional memory limit such as ``"1g"`` (default: ``None``, env ``MONGODB_MEM_LIMIT``).
* ``mongodb_tmpfs``: Optional tmpfs mount mapping (default: ``None``).
* ``mongodb_env``: Optional extra environment variables merged into the container environment (default: ``None``).
* ``mongodb_command``: Optional ``mongod`` flags or argument list combined with ``mongodb_replica_set`` (default:
  ``None``, env ``MONGODB_COMMAND``).
* ``mongodb_platform``: Optional platform override such as ``"linux/amd64"`` (default: ``None``, env
  ``MONGODB_PLATFORM``).
* ``mongodb_replica_set``: Optional single-node replica set name (default: ``None``, env ``MONGODB_REPLICA_SET``).
* ``xdist_mongodb_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.
* ``mongodb_connection`` and ``mongodb_database``: Deprecated ``pymongo`` client and database fixtures, removed in
  v1.0.0. Use ``mongodb_service`` and create your client directly.

Service API
-----------

.. automodule:: pytest_databases.docker.mongodb
   :members:
   :undoc-members:
   :show-inheritance:
