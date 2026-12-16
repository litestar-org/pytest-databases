Garage
======

Container fixtures for `Garage <https://garagehq.deuxfleurs.fr>`_, a lightweight S3-compatible distributed object
store running in single-node mode.

The fixture manages the Garage container with no extra Python dependencies in the base package.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Install your own S3 client, such as ``boto3`` or ``minio``, to connect from tests.

Docker Image
------------

* `Official Garage Docker Image <https://hub.docker.com/r/dxflrs/garage>`_ (default ``dxflrs/garage:v2.6.0``, override via
  ``garage_image``)

The fixture writes a single-node configuration file, launches ``/garage server --single-node --default-bucket``, polls
``/health`` on admin port ``3903``, and ensures the default bucket exists before yielding. Access keys follow Garage's
``GK`` prefix format with a 24-hex suffix and a 64-hex secret key.

Usage Example
-------------

Using ``boto3``:

.. code-block:: python

    import boto3
    from pytest_databases.docker.garage import GarageService

    pytest_plugins = ["pytest_databases.docker.garage"]

    def test_garage_with_boto3(garage_service: GarageService, garage_default_bucket_name: str) -> None:
        s3 = boto3.client(
            "s3",
            endpoint_url=garage_service.endpoint_url,
            aws_access_key_id=garage_service.access_key,
            aws_secret_access_key=garage_service.secret_key,
            region_name=garage_service.region,
        )

        response = s3.list_buckets()
        bucket_names = [b["Name"] for b in response["Buckets"]]
        assert garage_default_bucket_name in bucket_names

Available Fixtures
------------------

* ``garage_image``: Container image (default ``dxflrs/garage:v2.6.0``, env ``GARAGE_IMAGE``).
* ``garage_access_key``: S3 access key ID (default ``GK0123456789abcdef01234567``, env ``GARAGE_ACCESS_KEY``).
* ``garage_secret_key``: S3 secret key (default ``DEFAULT_GARAGE_SECRET_KEY``, env ``GARAGE_SECRET_KEY``).
* ``garage_region``: S3 signing region configured in ``[s3_api]`` (default ``us-east-1``, env ``GARAGE_REGION``).
* ``garage_admin_token``: Bearer token for the Admin HTTP API (env ``GARAGE_ADMIN_TOKEN``).
* ``garage_default_bucket_name``: Default bucket created on startup (default ``pytest-databases``, env
  ``GARAGE_DEFAULT_BUCKET_NAME``). Under xdist ``"database"`` isolation, ``-<worker>`` is appended even when the env
  var is set. Serial runs, ``"server"`` env overrides, and fixture overrides keep the exact name.
* ``garage_port``: Optional pinned host TCP port for S3 port ``3900`` (default ``None``, env ``GARAGE_PORT``).
* ``garage_admin_port``: Optional pinned host TCP port for Admin API port ``3903`` (default ``None``, env
  ``GARAGE_ADMIN_PORT``).
* ``garage_startup_timeout``: Startup timeout in seconds (default ``60``, env ``GARAGE_STARTUP_TIMEOUT``).
* ``garage_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``garage_mem_limit``: Optional container memory limit such as ``"1g"`` (default ``None``, env ``GARAGE_MEM_LIMIT``).
* ``garage_env``: Optional extra container environment variables (default ``None``).
* ``garage_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env
  ``GARAGE_PLATFORM``).
* ``xdist_garage_isolation_level``: Worker isolation mode: ``"database"`` (default, shared container) or ``"server"``
  (one transient container per worker).
* ``garage_service``: Yields a running :class:`~pytest_databases.docker.garage.GarageService` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.garage
   :members:
   :undoc-members:
