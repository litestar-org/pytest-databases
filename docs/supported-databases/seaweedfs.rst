SeaweedFS
=========

Container fixtures for `SeaweedFS <https://seaweedfs.com>`_, an S3-compatible distributed object store running in
single-process ``weed mini`` mode.

The fixture manages the SeaweedFS container with no extra Python dependencies in the base package.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install your own S3 client, such as ``boto3`` or ``minio``, to connect from tests.

Docker Image
------------

* `Official SeaweedFS Docker Image <https://hub.docker.com/r/chrislusf/seaweedfs>`_ (override via ``seaweedfs_image``)

The fixture starts ``weed mini -dir=/data -ip.bind=0.0.0.0``, polls ``/readyz`` on port ``8333``, and creates the
default bucket with a signed S3 ``PUT`` request before yielding.

Usage Example
-------------

Using ``boto3``:

.. code-block:: python

    import boto3
    from pytest_databases.docker.seaweedfs import SeaweedFSService

    pytest_plugins = ["pytest_databases.docker.seaweedfs"]

    def test_seaweedfs_with_boto3(
        seaweedfs_service: SeaweedFSService,
        seaweedfs_default_bucket_name: str,
    ) -> None:
        s3 = boto3.client(
            "s3",
            endpoint_url=seaweedfs_service.endpoint_url,
            aws_access_key_id=seaweedfs_service.access_key,
            aws_secret_access_key=seaweedfs_service.secret_key,
            region_name="us-east-1",
        )

        response = s3.list_buckets()
        bucket_names = [b["Name"] for b in response["Buckets"]]
        assert seaweedfs_default_bucket_name in bucket_names

Available Fixtures
------------------

* ``seaweedfs_image``: Container image (default ``chrislusf/seaweedfs:latest``, env ``SEAWEEDFS_IMAGE``).
* ``seaweedfs_access_key``: Access key (default ``pytest-databases-seaweedfs``, env ``SEAWEEDFS_ACCESS_KEY``).
* ``seaweedfs_secret_key``: Secret key (default ``pytest-databases-seaweedfs-secret``, env ``SEAWEEDFS_SECRET_KEY``).
* ``seaweedfs_secure``: Enable HTTPS (default ``False``, env ``SEAWEEDFS_SECURE``).
* ``seaweedfs_default_bucket_name``: Default bucket created on startup (default ``pytest-databases``, env
  ``SEAWEEDFS_DEFAULT_BUCKET_NAME``). Under xdist ``"database"`` isolation, ``-<worker>`` is appended even when the
  env var is set. Serial runs, ``"server"`` env overrides, and fixture overrides keep the exact name.
* ``seaweedfs_port``: Optional pinned host TCP port for port ``8333`` (default ``None``, env ``SEAWEEDFS_PORT``).
* ``seaweedfs_startup_timeout``: Startup timeout in seconds (default ``60``, env ``SEAWEEDFS_STARTUP_TIMEOUT``).
* ``seaweedfs_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``seaweedfs_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``SEAWEEDFS_MEM_LIMIT``).
* ``seaweedfs_env``: Optional extra container environment variables (default ``None``).
* ``seaweedfs_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env
  ``SEAWEEDFS_PLATFORM``).
* ``xdist_seaweedfs_isolation_level``: Worker isolation mode: ``"database"`` (default, shared container) or
  ``"server"`` (one transient container per worker).
* ``seaweedfs_service``: Yields a running :class:`~pytest_databases.docker.seaweedfs.SeaweedFSService` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.seaweedfs
   :members:
   :undoc-members:
