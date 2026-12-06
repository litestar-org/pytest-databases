Enabling Database Plugins
=========================

Each provider is a pytest plugin module under ``pytest_databases.docker`` or ``pytest_databases.embedded``.

Root ``conftest.py``
--------------------

Load provider plugins statically with ``pytest_plugins`` in your top-level ``conftest.py``:

.. code-block:: python

   pytest_plugins = [
       "pytest_databases.docker.postgres",
       "pytest_databases.docker.redis",
   ]

Subdirectory ``conftest.py``
----------------------------

To avoid loading Docker provider modules during unit tests, register plugins inside ``tests/integration/conftest.py`` using :func:`pytest_databases.register_plugins`:

.. code-block:: python

   import pytest
   from pytest_databases import register_plugins


   def pytest_configure(config: pytest.Config) -> None:
       register_plugins(config, "postgres", "redis", "embedded.postgres")
