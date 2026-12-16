LocalStack (MiniStack)
======================

Container fixtures for AWS service emulators. ``localstack_service`` runs
`MiniStack <https://github.com/ministackorg/ministack>`_ by default and supports
`LocalStack <https://www.localstack.cloud/>`_ as an opt-in image. It exposes the
AWS gateway on port ``4566`` and runs AWS CLI commands inside the container. No
Python AWS SDK or host AWS CLI is required.

Installation
------------

AWS service emulator support is included in the base package:

.. code-block:: bash

   pip install pytest-databases

Image and Authentication
------------------------

The default image is ``ministackorg/ministack:latest``, an MIT-licensed emulator.
It needs no auth token and runs offline without cloud credentials.

To use LocalStack commercial features, set ``LOCALSTACK_IMAGE`` and optionally
``LOCALSTACK_AUTH_TOKEN``:

.. code-block:: bash

   export LOCALSTACK_IMAGE=localstack/localstack:latest
   export LOCALSTACK_AUTH_TOKEN=your-token

The container includes ``awslocal`` or ``aws`` plus health endpoints. The fixture
uses those tools inside the container without mounting a container-engine socket.

Configuration
-------------

Override settings with environment variables or matching lowercase session
fixtures in ``conftest.py``:

* ``LOCALSTACK_IMAGE``: Image override (default ``ministackorg/ministack:latest``).
* ``LOCALSTACK_AUTH_TOKEN``: Optional token for commercial LocalStack images.
* ``LOCALSTACK_REGION``: AWS region (default ``us-east-1``).
* ``LOCALSTACK_ACCESS_KEY``: Test access key (default ``test``).
* ``LOCALSTACK_SECRET_KEY``: Test secret key (default ``test``).
* ``LOCALSTACK_SERVICES``: Optional comma-separated service allowlist.
* ``LOCALSTACK_RESOURCE_PREFIX``: Resource prefix override. Each xdist worker gets
  a distinct prefix by default.
* ``LOCALSTACK_PORT``: Optional pinned host TCP port for port ``4566``.
* ``LOCALSTACK_STARTUP_TIMEOUT``: Startup timeout in seconds (default ``60``).
* ``LOCALSTACK_MEM_LIMIT``: Optional container memory limit such as ``"1g"``.
* ``LOCALSTACK_PLATFORM``: Optional container platform override such as
  ``"linux/amd64"``.

Usage Example
-------------

``exec_aws_cli()`` runs commands inside the emulator container. This example
creates, uses, and deletes an SQS queue without an AWS client library:

.. code-block:: python

   import json

   from pytest_databases.docker.localstack import LocalStackService

   pytest_plugins = ["pytest_databases.docker.localstack"]


   def test_sqs(localstack_service: LocalStackService) -> None:
       queue_name = f"{localstack_service.resource_prefix}messages"
       created = json.loads(
           localstack_service.exec_aws_cli(
               "sqs", "create-queue", "--queue-name", queue_name, "--output", "json"
           )
       )
       queue_url = created["QueueUrl"]
       localstack_service.exec_aws_cli(
           "sqs", "send-message", "--queue-url", queue_url, "--message-body", "hello"
       )
       received = json.loads(
           localstack_service.exec_aws_cli(
               "sqs", "receive-message", "--queue-url", queue_url, "--output", "json"
           )
       )
       message = received["Messages"][0]
       assert message["Body"] == "hello"
       localstack_service.exec_aws_cli(
           "sqs",
           "delete-message",
           "--queue-url",
           queue_url,
           "--receipt-handle",
           message["ReceiptHandle"],
       )
       localstack_service.exec_aws_cli("sqs", "delete-queue", "--queue-url", queue_url)

Available Fixtures
------------------

* ``localstack_image``
* ``localstack_auth_token``
* ``localstack_region``
* ``localstack_access_key``
* ``localstack_secret_key``
* ``localstack_services``
* ``localstack_resource_prefix``
* ``localstack_port``: Optional pinned host TCP port (default ``None``).
* ``localstack_startup_timeout``: Startup timeout in seconds (default ``60``).
* ``localstack_tmpfs``: Optional container tmpfs mount mapping (default ``None``).
* ``localstack_mem_limit``: Optional container memory limit (default ``None``).
* ``localstack_env``: Optional extra container environment variables (default ``None``).
* ``localstack_platform``: Optional container platform override (default ``None``).
* ``xdist_localstack_isolation_level``: ``"database"`` (default) or ``"server"``.
* ``localstack_service``: Yields a :class:`~pytest_databases.docker.localstack.LocalStackService` instance.

The default ``"database"`` isolation shares one container across workers and uses
unique resource prefixes. Override ``xdist_localstack_isolation_level`` to
``"server"`` for one transient container per worker.

Service API
-----------

.. automodule:: pytest_databases.docker.localstack
   :members:
   :undoc-members:
   :show-inheritance:
