RustFS
======

Container fixtures for `RustFS <https://rustfs.com>`_, an S3-compatible object storage server written in Rust.

The fixture manages the RustFS container with no extra Python dependencies in the base package.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install your own S3 client, such as ``boto3`` or ``minio``, to connect from tests.

Docker Image
------------

* `Official RustFS Docker Image <https://hub.docker.com/r/rustfs/rustfs>`_ (override via ``rustfs_image``)

.. note::

   ``rustfs/rustfs:latest`` refuses to start with documented default credentials
   such as ``rustfsadmin`` / ``rustfsadmin``. The fixture defaults use other
   values so the container starts without extra config.

The fixture creates the default bucket with a signed S3 ``PUT`` request before yielding. Use ``endpoint_url`` for your
S3 client and ``ensure_bucket(name)`` to create more buckets.

Usage Example
-------------

Using ``minio``:

.. code-block:: python

    from minio import Minio
    from pytest_databases.docker.rustfs import RustfsService

    pytest_plugins = ["pytest_databases.docker.rustfs"]

    def test_rustfs_with_minio(rustfs_service: RustfsService, rustfs_default_bucket_name: str) -> None:
        client = Minio(
            endpoint=rustfs_service.endpoint,
            access_key=rustfs_service.access_key,
            secret_key=rustfs_service.secret_key,
            secure=rustfs_service.secure,
        )
        assert client.bucket_exists(rustfs_default_bucket_name)

Using ``boto3``:

.. code-block:: python

    import boto3
    from pytest_databases.docker.rustfs import RustfsService

    pytest_plugins = ["pytest_databases.docker.rustfs"]

    def test_rustfs_with_boto3(rustfs_service: RustfsService, rustfs_default_bucket_name: str) -> None:
        s3 = boto3.client(
            "s3",
            endpoint_url=rustfs_service.endpoint_url,
            aws_access_key_id=rustfs_service.access_key,
            aws_secret_access_key=rustfs_service.secret_key,
            region_name="us-east-1",
        )

        response = s3.list_buckets()
        bucket_names = [b["Name"] for b in response["Buckets"]]
        assert rustfs_default_bucket_name in bucket_names

Available Fixtures
------------------

* ``rustfs_image``: Container image (default ``rustfs/rustfs:latest``).
* ``rustfs_access_key``: Access key (default ``pytest-databases-rustfs``, env ``RUSTFS_ACCESS_KEY``).
* ``rustfs_secret_key``: Secret key (default ``pytest-databases-rustfs-secret``, env ``RUSTFS_SECRET_KEY``).
* ``rustfs_secure``: Enable HTTPS (default ``False``, env ``RUSTFS_SECURE``).
* ``rustfs_default_bucket_name``: Default bucket created on startup (default ``pytest-databases``, env
  ``RUSTFS_DEFAULT_BUCKET_NAME``). Under xdist ``"database"`` isolation, ``-<worker>`` is appended even when the env
  var is set. Serial runs, ``"server"`` env overrides, and fixture overrides keep the exact name.
* ``rustfs_port``: Optional pinned host TCP port for port ``9000`` (default ``None``, env ``RUSTFS_PORT``).
* ``rustfs_startup_timeout``: Startup timeout in seconds (default ``30``, env ``RUSTFS_STARTUP_TIMEOUT``).
* ``rustfs_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``rustfs_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``RUSTFS_MEM_LIMIT``).
* ``rustfs_env``: Optional extra container environment variables (default ``None``).
* ``rustfs_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env
  ``RUSTFS_PLATFORM``).
* ``xdist_rustfs_isolation_level``: Worker isolation mode: ``"database"`` (default, shared container) or ``"server"``
  (one transient container per worker).
* ``rustfs_service``: Yields a running :class:`~pytest_databases.docker.rustfs.RustfsService` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.rustfs
   :members:
   :undoc-members:
   :show-inheritance:
