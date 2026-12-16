Getting Started
===============

Install ``pytest-databases``, enable the provider plugins your tests need, and inject typed ``*_service`` fixtures into your tests or application pools.

.. grid:: 1 1 2 2
   :gutter: 2

   .. grid-item-card:: :octicon:`download` Installation
      :link: installation
      :link-type: doc

      Install the base package or optional embedded PostgreSQL binaries.

   .. grid-item-card:: :octicon:`plug` Enabling Plugins
      :link: enabling-plugins
      :link-type: doc

      Register provider plugins with ``pytest_plugins`` or ``register_plugins()``.

   .. grid-item-card:: :octicon:`play` Basic Usage
      :link: basic-usage
      :link-type: doc

      Connect your own database driver using service metadata, ``.uri``, and ``.url()``.

   .. grid-item-card:: :octicon:`sliders` Configuration
      :link: configuration
      :link-type: doc

      Configure Docker or Podman runtimes, container ownership, ``pytest-xdist`` isolation, and helpers.

.. toctree::
   :maxdepth: 1
   :hidden:

   installation
   enabling-plugins
   basic-usage
   configuration
   next-steps
