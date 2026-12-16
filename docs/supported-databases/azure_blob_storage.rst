Azure Blob Storage
==================

Container fixtures for `Azure Blob Storage <https://azure.microsoft.com/en-us/products/storage/blobs>`_ using the `Azurite <https://github.com/Azure/Azurite>`_ emulator image.

Installation
------------

The fixture creates the default container with a ``SharedKey`` HMAC-SHA256 HTTP request from the standard library. You do not need the Azure SDK or a CLI sidecar container:

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

.. code-block:: python

    from azure.storage.blob import ContainerClient
    from pytest_databases.docker.azure_blob import AzureBlobService

    pytest_plugins = ["pytest_databases.docker.azure_blob"]


    def test_azure_blob(
        azure_blob_service: AzureBlobService,
        azure_blob_default_container_name: str,
    ) -> None:
        with ContainerClient.from_connection_string(
            azure_blob_service.connection_string,
            container_name=azure_blob_default_container_name,
        ) as container_client:
            assert container_client.exists()

``azure_blob_service`` creates ``azure_blob_default_container_name`` before yielding. Calling ``create_container()`` with
that name raises ``ResourceExistsError``. Call ``exists()`` instead, or pick a different container name.

Available Fixtures
------------------

* ``azurite_in_memory``: Run Azurite with in-memory storage (default ``True``).
* ``azure_blob_image``: Container image for Azurite (default ``mcr.microsoft.com/azure-storage/azurite``, env ``AZURE_BLOB_IMAGE``).
* ``azure_blob_port``: Optional pinned host TCP port for port ``10000`` (default ``None``, env ``AZURE_BLOB_PORT``).
* ``azure_blob_startup_timeout``: Startup timeout in seconds (default ``60``, env ``AZURE_BLOB_STARTUP_TIMEOUT``).
* ``azure_blob_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``azure_blob_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``AZURE_BLOB_MEM_LIMIT``).
* ``azure_blob_env``: Optional extra container environment variables (default ``None``).
* ``azure_blob_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env ``AZURE_BLOB_PLATFORM``).
* ``xdist_azure_blob_isolation_level``: Worker isolation mode: ``"database"`` (default, per-worker default blob container on ``devstoreaccount1``) or ``"server"`` (per-worker container).
* ``azure_blob_xdist_isolation_level``: Deprecated alias for ``xdist_azure_blob_isolation_level``. Removal in ``v1.0.0``.
* ``azure_blob_service``: Yields an :class:`~pytest_databases.docker.azure_blob.AzureBlobService` instance.
* ``azure_blob_default_container_name``: Default container created on startup (default ``"pytest-databases"``, env ``AZURE_BLOB_DEFAULT_CONTAINER_NAME``). Under xdist ``"database"`` isolation, ``-<worker>`` is appended.
* ``azure_blob_container_client``: Deprecated synchronous ``ContainerClient`` fixture. Use ``azure_blob_service`` instead. Removal in ``v1.0.0``.
* ``azure_blob_async_container_client``: Deprecated asynchronous ``ContainerClient`` fixture. Use ``azure_blob_service`` instead. Removal in ``v1.0.0``.

Service API
-----------

.. automodule:: pytest_databases.docker.azure_blob
   :members:
   :undoc-members:
   :show-inheritance:
