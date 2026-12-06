API Reference
=============

Core runtime, container service lifecycle, shared service container types, and clientless readiness helpers. Provider-specific service classes and fixtures are documented on each page under :doc:`../supported-databases/index`.

.. grid:: 1 1 2 2
   :gutter: 2

   .. grid-item-card:: :octicon:`server` Container Service
      :link: service
      :link-type: doc

      ``ContainerService`` lifecycle, session ownership leases, plugin registration, and container teardown helpers.

   .. grid-item-card:: :octicon:`plug` Runtime Discovery
      :link: runtime
      :link-type: doc

      Docker and Podman endpoint resolution, ``ContainerRuntimeConfig``, and ``RuntimeResolutionError``.

   .. grid-item-card:: :octicon:`package` Types & Container Transfers
      :link: types
      :link-type: doc

      ``ServiceContainer``, ``PostgresServiceProtocol``, ``copy_to_container``, ``copy_from_container``, and ``exec_container_command``.

   .. grid-item-card:: :octicon:`tools` Helpers
      :link: helpers
      :link-type: doc

      Proxy-free HTTP/S3 requests, TCP readiness probes, URL builders, init-script runners, and PostgreSQL template utilities.

.. toctree::
   :maxdepth: 1
   :hidden:

   service
   runtime
   types
   helpers
