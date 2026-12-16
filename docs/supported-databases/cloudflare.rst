Cloudflare KV, R2, and D1 (Miniflare)
=====================================

Container fixtures for `Miniflare <https://github.com/cloudflare/workers-sdk/tree/main/packages/miniflare>`_, the local
simulator behind ``wrangler dev``, covering Cloudflare KV, R2, and D1. The container runs Miniflare inside
``node:24-slim`` with one placeholder Worker that binds each configured store on port ``8787``:

* The Local Explorer API at ``/cdn-cgi/local/explorer/api`` returns Cloudflare v4 JSON envelopes. It mirrors the REST
  paths for KV values, R2 objects, and D1 queries.
* An S3-compatible R2 endpoint at ``/cdn-cgi/local/r2/s3`` uses AWS Signature Version 4, path-style URLs, and region
  ``auto``. It accepts ``cloudflare_access_key_id`` and ``cloudflare_secret_access_key``.

Readiness checks and ``CloudflareService`` helpers use the Python standard library. You do not need ``wrangler``, a
Cloudflare SDK, or an AWS SDK.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

``CloudflareService`` exposes its owned resource names and helper methods. ``kv_get`` and ``r2_get`` return ``None``
for missing keys. ``d1_query`` returns one dictionary per row:

.. code-block:: python

   from pytest_databases.docker.cloudflare import CloudflareService

   pytest_plugins = ["pytest_databases.docker.cloudflare"]


   def test_kv(cloudflare_service: CloudflareService) -> None:
       namespace = cloudflare_service.kv_namespaces[0]
       cloudflare_service.kv_put(namespace, "session/42", "active")
       assert cloudflare_service.kv_get(namespace, "session/42") == b"active"


   def test_r2(cloudflare_service: CloudflareService) -> None:
       bucket = cloudflare_service.r2_buckets[0]
       cloudflare_service.r2_put(bucket, "reports/2026.csv", b"id,total\n1,10\n")
       assert cloudflare_service.r2_get(bucket, "reports/2026.csv") == b"id,total\n1,10\n"


   def test_d1(cloudflare_service: CloudflareService) -> None:
       database = cloudflare_service.d1_databases[0]
       cloudflare_service.d1_query(database, "CREATE TABLE IF NOT EXISTS items (id INTEGER, name TEXT)")
       cloudflare_service.d1_query(database, "INSERT INTO items VALUES (?, ?)", ["1", "widget"])
       assert cloudflare_service.d1_query(database, "SELECT id, name FROM items") == [{"id": 1, "name": "widget"}]

Helpers accept only names listed in ``kv_namespaces``, ``r2_buckets``, and ``d1_databases``. Other names raise
``ValueError``. Send one statement per ``d1_query`` call because the emulator returns only the last statement's rows.
D1 accepts string parameters only, and SQLite affinity converts them on insert. Other Local Explorer endpoints sit
under ``cloudflare_service.api_base_url``.

R2 through an S3 client
-----------------------

Point any S3 client at ``r2_s3_endpoint_url`` with path-style addressing and region ``auto``. With ``boto3``
installed in your project:

.. code-block:: python

   import boto3
   from botocore.config import Config

   from pytest_databases.docker.cloudflare import CloudflareService

   pytest_plugins = ["pytest_databases.docker.cloudflare"]


   def test_r2_s3(cloudflare_service: CloudflareService) -> None:
       s3 = boto3.client(
           "s3",
           endpoint_url=cloudflare_service.r2_s3_endpoint_url,
           aws_access_key_id=cloudflare_service.access_key_id,
           aws_secret_access_key=cloudflare_service.secret_access_key,
           region_name="auto",
           config=Config(s3={"addressing_style": "path"}),
       )
       bucket = cloudflare_service.r2_buckets[0]
       s3.put_object(Bucket=bucket, Key="hello.txt", Body=b"hello")
       assert s3.get_object(Bucket=bucket, Key="hello.txt")["Body"].read() == b"hello"

The S3 endpoint serves only the configured buckets; it cannot create new ones.

Configuring resources
---------------------

Override the resource fixtures to bind more namespaces, buckets, or databases. Each returns a tuple of names
(default ``("default",)``):

.. code-block:: python

   import pytest


   @pytest.fixture(scope="session")
   def cloudflare_kv_namespaces() -> tuple[str, ...]:
       return ("sessions", "cache")


   @pytest.fixture(scope="session")
   def cloudflare_r2_buckets() -> tuple[str, ...]:
       return ("uploads",)

Startup and network access
--------------------------

On first start, the container installs ``ca-certificates`` via ``apt-get`` because ``workerd`` requires system
certificates. It then runs ``npm install miniflare@<cloudflare_miniflare_version>``, downloading about 200 MB
including ``workerd``.

First startup needs access to Debian and npm registries and takes one to two minutes. ``cloudflare_startup_timeout``
defaults to ``300`` seconds (env ``CLOUDFLARE_STARTUP_TIMEOUT``). Reused containers inside a session start right away.

Installs are skipped if the image already includes them. For offline or faster starts, preinstall certificates and
Miniflare in ``/app`` and set ``CLOUDFLARE_IMAGE`` (or override ``cloudflare_image``):

.. code-block:: docker

   FROM node:24-slim
   RUN apt-get update \
       && apt-get install -y --no-install-recommends ca-certificates \
       && rm -rf /var/lib/apt/lists/*
   WORKDIR /app
   RUN npm install --no-audit --no-fund miniflare@5.20261210.0

The image must use glibc (``workerd`` does not run on Alpine or musl) and Node.js 22 or later.

Isolation
---------

Under default ``"database"`` isolation, all ``pytest-xdist`` workers share one ``cloudflare`` container. It binds
each configured name once per worker with a ``_<worker>`` suffix (such as ``default_0`` and ``default_1``). Each
worker's ``CloudflareService`` lists only its own names so workers stay isolated.

Serial runs keep names as given. Under ``"server"`` isolation, each worker starts a ``cloudflare_<worker>`` container
with unsuffixed names.

Bindings are fixed when the shared container starts. If a reused container (for example under ``--keep-containers``)
lacks a required name, the fixture fails and tells you to remove it.

Limitations
-----------

* Only Miniflare 5 serves Local Explorer and R2 S3 paths; Miniflare 4 routes them to the user Worker.
  ``cloudflare_miniflare_version`` pins ``5.20261210.0`` (env ``CLOUDFLARE_MINIFLARE_VERSION``). Upstream marks the
  Local Explorer API as experimental, so it may change across releases.
* First startup requires network access unless you supply a prebuilt image.
* Only KV, R2, and D1 are exposed. The placeholder Worker returns ``ok`` for every request. You cannot deploy custom
  Worker code, and Durable Objects, Queues, and Workflows are not configured.
* Data lives in ``/data`` inside the container and is lost when the container is removed.

Available Fixtures
------------------

* ``cloudflare_image``: Node.js image that runs Miniflare (default ``node:24-slim``, env ``CLOUDFLARE_IMAGE``).
* ``cloudflare_miniflare_version``: Miniflare version installed when the image lacks it (default ``5.20261210.0``,
  env ``CLOUDFLARE_MINIFLARE_VERSION``).
* ``cloudflare_kv_namespaces``, ``cloudflare_r2_buckets``, ``cloudflare_d1_databases``: Resource names (default
  ``("default",)``).
* ``cloudflare_access_key_id``, ``cloudflare_secret_access_key``: Credentials for the R2 S3 endpoint (defaults
  ``pytest-databases`` and ``pytest-databases-secret``, env ``CLOUDFLARE_ACCESS_KEY_ID`` and
  ``CLOUDFLARE_SECRET_ACCESS_KEY``).
* ``cloudflare_startup_timeout``: Startup timeout in seconds (default ``300``, env ``CLOUDFLARE_STARTUP_TIMEOUT``).
* ``xdist_cloudflare_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.
* ``cloudflare_service``: Yields a running :class:`~pytest_databases.docker.cloudflare.CloudflareService` instance.

Service API
-----------

.. automodule:: pytest_databases.docker.cloudflare
   :members:
