MinIO
=====

Container fixtures for `MinIO <https://min.io>`_, an S3-compatible object storage service.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install your own S3 or MinIO client, such as ``minio`` or ``boto3``, alongside ``pytest-databases``.

Docker Image
------------

* `Chainguard MinIO Docker Image <https://images.chainguard.dev/directory/image/minio/overview>`_:
  ``cgr.dev/chainguard/minio:latest`` (override via ``minio_image``)

The fixture creates the default bucket with a signed S3 ``PUT`` request before yielding. No ``mc`` client container is
needed. Use ``endpoint_url`` for your S3 client and ``ensure_bucket(name)`` to create more buckets.

Usage Example
-------------

.. code-block:: python

    from minio import Minio
    from pytest_databases.docker.minio import MinioService

    pytest_plugins = ["pytest_databases.docker.minio"]

    def test_minio_service(minio_service: MinioService, minio_default_bucket_name: str) -> None:
        client = Minio(
            endpoint=minio_service.endpoint,
            access_key=minio_service.access_key,
            secret_key=minio_service.secret_key,
            secure=minio_service.secure,
        )
        assert client.bucket_exists(minio_default_bucket_name)

Available Fixtures
------------------

* ``minio_image``: Container image (default ``cgr.dev/chainguard/minio:latest``).
* ``minio_access_key``: Access key (default ``minio``, env ``MINIO_ACCESS_KEY``).
* ``minio_secret_key``: Secret key (default ``minio123``, env ``MINIO_SECRET_KEY``).
* ``minio_secure``: Enable HTTPS (default ``False``, env ``MINIO_SECURE``).
* ``minio_default_bucket_name``: Default bucket created on startup (default ``pytest-databases``, env
  ``MINIO_DEFAULT_BUCKET_NAME``). Appends ``-<worker>`` under ``pytest-xdist`` when the env var is unset.
* ``xdist_minio_isolation_level``: Worker isolation mode: ``"database"`` (default, shared container) or ``"server"``
  (one transient container per worker).
* ``minio_service``: Yields a running :class:`~pytest_databases.docker.minio.MinioService` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.minio
   :members:
   :undoc-members:
   :show-inheritance:
