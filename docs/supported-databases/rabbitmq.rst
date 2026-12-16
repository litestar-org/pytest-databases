RabbitMQ
========

Integration with `RabbitMQ 4.4 <https://www.rabbitmq.com/docs>`_ using the official
``rabbitmq:4.4-management`` container image.

Installation
------------

Install ``pytest-databases`` alongside the AMQP client your application uses. The fixture does not install or import an
AMQP client:

.. code-block:: bash

   pip install pytest-databases pika

Startup checks run ``rabbitmq-diagnostics`` inside the container, and virtual host setup runs ``rabbitmqctl``. Both the
AMQP port (5672) and the HTTP management port (15672) map to host ports.

Usage Example
-------------

.. code-block:: python

   import pika

   from pytest_databases.docker.rabbitmq import RabbitMQService

   pytest_plugins = ["pytest_databases.docker.rabbitmq"]


   def test_publish(rabbitmq_service: RabbitMQService) -> None:
       connection = pika.BlockingConnection(pika.URLParameters(rabbitmq_service.amqp_url))
       channel = connection.channel()
       channel.queue_declare(queue="example", durable=True)
       channel.basic_publish(exchange="", routing_key="example", body=b"message")
       method, _, body = channel.basic_get(queue="example", auto_ack=True)
       assert method is not None
       assert body == b"message"
       connection.close()

Available Fixtures
------------------

* ``rabbitmq_image``: Container image (default: ``"rabbitmq:4.4-management"``).
* ``rabbitmq_username`` and ``rabbitmq_password``: Non-guest credentials (defaults: ``"pytest-databases"`` and
  ``"pytest-databases-secret"``).
* ``rabbitmq_vhost``: Virtual host name (``"pytest_databases"``, or ``"pytest_databases_<worker>"`` under xdist
  ``"database"`` isolation).
* ``rabbitmq_service``: Returns a ``RabbitMQService`` with ``host``, ``port``, ``container``, ``management_port``,
  ``management_url``, ``username``, ``password``, ``vhost``, and ``amqp_url``.
* ``xdist_rabbitmq_isolation_level``: ``"database"`` (default, one virtual host per worker) or ``"server"`` (one
  transient container per worker, ``rabbitmq_<worker>``).

Service API
-----------

.. automodule:: pytest_databases.docker.rabbitmq
   :members:
   :undoc-members:
   :show-inheritance:
