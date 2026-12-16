Floci Cloud Emulators (Google Cloud, OCI, AWS, Azure)
=====================================================

Container fixtures for `Floci <https://github.com/floci-io/floci>`_ cloud emulators covering AWS (``floci/floci``),
Azure (``floci/floci-az``), Google Cloud (``floci/floci-gcp``), and OCI (``floci/floci-oci``). Each image serves its
emulated services on one gateway port:

.. list-table::
   :header-rows: 1

   * - Cloud
     - Fixture
     - Default image
     - Container port
     - Health path
   * - AWS
     - ``floci_aws_service``
     - ``floci/floci:2.7.0``
     - ``4566``
     - ``/_floci/health`` (also ``/_localstack/health``)
   * - Azure
     - ``floci_az_service``
     - ``floci/floci-az:0.19.0``
     - ``4577``
     - ``/_floci/health`` (also ``/health``)
   * - Google Cloud
     - ``floci_gcp_service``
     - ``floci/floci-gcp:0.15.0``
     - ``4588``
     - ``/_floci-gcp/health``
   * - OCI
     - ``floci_oci_service``
     - ``floci/floci-oci:0.9.0``
     - ``4599``
     - ``/_floci-oci/health``

Readiness probes and bucket helpers use the Python standard library. You do not need ``google-cloud-storage``, ``oci``,
``boto3``, or ``azure-storage-blob``.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Google Cloud
------------

Emulates Cloud Storage, Pub/Sub, Firestore, Bigtable, Cloud KMS, Secret Manager, and more. By default,
``floci_gcp_compat_proxy`` (env ``FLOCI_GCP_COMPAT_PROXY``, default ``True``) puts a loopback proxy in front of the
container. The proxy fills missing ``ETag``, RFC-2822 ``Last-Modified``, and XML listing fields so ``obstore``,
``gcsfs``, and ``google-cloud-storage`` work as expected.

It also turns XML ``PUT`` requests with ``x-goog-copy-source`` into JSON ``copyTo`` calls (``<CopyObjectResult>``).
XML ``HEAD`` requests run through upstream ``GET`` with an empty body and exact ``Content-Length``. Set
``FLOCI_GCP_COMPAT_PROXY=0`` to hit the container port directly:

.. code-block:: python

   from pytest_databases.docker.floci import FlociGCPService

   pytest_plugins = ["pytest_databases.docker.floci"]


   def test_gcs_bucket(floci_gcp_service: FlociGCPService) -> None:
       bucket = floci_gcp_service.ensure_bucket(f"{floci_gcp_service.resource_prefix}uploads")
       assert bucket["name"].endswith("uploads")
       assert floci_gcp_service.storage_emulator_host == floci_gcp_service.endpoint_url

Oracle Cloud Infrastructure
---------------------------

Emulates Object Storage, Queue, Vault, Secrets, Streaming, and more. Floci OCI accepts unsigned requests under its
local tenancy. By default, ``floci_oci_namespace`` uses ``floci-local`` and ``floci_oci_compartment_id`` uses that
tenancy's root compartment OCID:

.. code-block:: python

   from pytest_databases.docker.floci import FlociOCIService

   pytest_plugins = ["pytest_databases.docker.floci"]


   def test_oci_bucket(floci_oci_service: FlociOCIService) -> None:
       bucket = floci_oci_service.ensure_bucket(f"{floci_oci_service.resource_prefix}exports")
       assert bucket["name"].endswith("exports")

Amazon Web Services
-------------------

Tokenless AWS emulator covering S3, SQS, SNS, DynamoDB, Secrets Manager, KMS, Lambda, and more. Point your SDK at
``floci_aws_service.endpoint_url`` with ``region``, ``access_key``, and ``secret_key``. Use
:meth:`~pytest_databases.docker.floci.FlociAWSService.ensure_bucket` (raises ``RuntimeError`` on failure) or
:func:`pytest_databases.create_s3_bucket` (returns a boolean):

.. code-block:: python

   from pytest_databases import create_s3_bucket
   from pytest_databases.docker.floci import FlociAWSService

   pytest_plugins = ["pytest_databases.docker.floci"]


   def test_aws_buckets(floci_aws_service: FlociAWSService) -> None:
       floci_aws_service.ensure_bucket(f"{floci_aws_service.resource_prefix}app-uploads")
       created = create_s3_bucket(
           floci_aws_service.endpoint_url,
           f"{floci_aws_service.resource_prefix}secondary",
           access_key=floci_aws_service.access_key,
           secret_key=floci_aws_service.secret_key,
           region=floci_aws_service.region,
       )
       assert created is True

Microsoft Azure
---------------

Azure emulator covering Blob Storage, Queue Storage, Service Bus, Key Vault, Cosmos DB, and more. Blob Storage uses
path-style URLs at ``<endpoint_url>/<account_name>`` and accepts any account name and key. Create containers with
:meth:`~pytest_databases.docker.floci.FlociAzureService.ensure_container` (raises ``RuntimeError`` on failure) or
:func:`~pytest_databases.docker.floci.ensure_az_container` (returns a boolean). Pass ``connection_string``,
``fsspec_kwargs``, or ``obstore_kwargs`` to your Blob client:

.. code-block:: python

   from pytest_databases.docker.floci import FlociAzureService

   pytest_plugins = ["pytest_databases.docker.floci"]


   def test_az_container(floci_az_service: FlociAzureService, floci_az_default_container_name: str) -> None:
       floci_az_service.ensure_container(floci_az_default_container_name)
       assert floci_az_service.connection_string.startswith("DefaultEndpointsProtocol=http;")

Isolation
---------

Under default ``"database"`` isolation, all ``pytest-xdist`` workers share one container per cloud.
``floci_resource_prefix`` (``pytest-databases-<worker>-``), ``floci_gcp_project`` (``pytest-databases-<worker>``), and
explicit default bucket or container overrides (``FLOCI_GCP_DEFAULT_BUCKET_NAME``, ``FLOCI_OCI_DEFAULT_BUCKET_NAME``,
``FLOCI_AWS_DEFAULT_BUCKET_NAME``, ``FLOCI_AZ_DEFAULT_CONTAINER_NAME``) append ``-<worker>`` even when their env vars
are set. Under ``"server"`` isolation, each worker starts a ``floci_<cloud>_<worker>`` container and explicit
``FLOCI_RESOURCE_PREFIX``, ``FLOCI_GCP_PROJECT``, ``FLOCI_GCP_DEFAULT_BUCKET_NAME``, ``FLOCI_OCI_DEFAULT_BUCKET_NAME``,
``FLOCI_AWS_DEFAULT_BUCKET_NAME``, and ``FLOCI_AZ_DEFAULT_CONTAINER_NAME`` overrides stay unchanged.

Available Fixtures
------------------

* ``floci_gcp_image``, ``floci_gcp_project``, ``floci_gcp_compat_proxy`` (default ``True``, env ``FLOCI_GCP_COMPAT_PROXY``),
  ``floci_gcp_port`` (optional pinned host port for container gateway port ``4588``, env ``FLOCI_GCP_PORT``),
  ``floci_gcp_default_bucket_name``, ``floci_gcp_service``
* ``floci_oci_image``, ``floci_oci_namespace``, ``floci_oci_region``, ``floci_oci_compartment_id``,
  ``floci_oci_port`` (optional pinned host port for container port ``4599``, env ``FLOCI_OCI_PORT``),
  ``floci_oci_default_bucket_name``, ``floci_oci_service``
* ``floci_aws_image``, ``floci_aws_region``, ``floci_aws_access_key``, ``floci_aws_secret_key``,
  ``floci_aws_port`` (optional pinned host port for container port ``4566``, env ``FLOCI_AWS_PORT``),
  ``floci_aws_default_bucket_name``, ``floci_aws_service``
* ``floci_az_image``, ``floci_az_account_name``, ``floci_az_account_key``,
  ``floci_az_port`` (optional pinned host port for container port ``4577``, env ``FLOCI_AZ_PORT``),
  ``floci_az_default_container_name``, ``floci_az_service``
* ``floci_startup_timeout``: Startup timeout in seconds (default ``60``, env ``FLOCI_STARTUP_TIMEOUT``).
* ``floci_tmpfs``: Optional container tmpfs mount mapping for all Floci containers (default ``None``).
* ``floci_mem_limit``: Optional container memory limit such as ``"1g"`` for all Floci containers (default ``None``,
  env ``FLOCI_MEM_LIMIT``).
* ``floci_env``: Optional extra container environment variables for all Floci containers (default ``None``).
* ``floci_platform``: Optional container platform override such as ``"linux/amd64"`` (default ``None``, env
  ``FLOCI_PLATFORM``).
* ``floci_resource_prefix`` and ``xdist_floci_isolation_level``

Each image, port, and configuration fixture reads its matching ``FLOCI_*`` environment variable, such as
``FLOCI_AWS_IMAGE``, ``FLOCI_AZ_IMAGE``, ``FLOCI_GCP_IMAGE``, ``FLOCI_OCI_IMAGE``, ``FLOCI_AWS_PORT``,
``FLOCI_AZ_PORT``, ``FLOCI_GCP_PORT``, ``FLOCI_OCI_PORT``, ``FLOCI_GCP_PROJECT``, ``FLOCI_OCI_NAMESPACE``,
``FLOCI_AWS_DEFAULT_BUCKET_NAME``, ``FLOCI_AZ_DEFAULT_CONTAINER_NAME``, ``FLOCI_GCP_DEFAULT_BUCKET_NAME``,
``FLOCI_OCI_DEFAULT_BUCKET_NAME``, and ``FLOCI_RESOURCE_PREFIX``.

Service API
-----------

.. automodule:: pytest_databases.docker.floci
   :members:
   :undoc-members:
   :show-inheritance:
