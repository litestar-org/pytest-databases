Hardcharger
===========

Container fixtures for `Hardcharger <https://github.com/gizmodata/hardcharger>`_, a DuckDB analytics server. Clients connect over `Chargewire <https://github.com/gizmodata/chargewire>`_, an HTTP protocol that returns Apache Arrow data.

.. note::

   The container serves plain HTTP without TLS and keeps data in memory. Each new container starts empty.
   ``HardchargerService.uri`` includes ``?tls=false``.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

The fixture needs no Python client. It checks readiness by running ``SELECT 4242`` with the ``hardcharger`` CLI inside the container and probing the host port. To connect from tests, install a client such as the ADBC driver:

.. code-block:: bash

   pip install adbc-driver-hardcharger

Usage Example
-------------

Connect using the ``uri`` and ``connection_kwargs`` properties on ``HardchargerService``:

.. code-block:: python

    from adbc_driver_hardcharger import dbapi as hardcharger
    from pytest_databases.docker.hardcharger import HardchargerService

    pytest_plugins = ["pytest_databases.docker.hardcharger"]


    def test(hardcharger_service: HardchargerService) -> None:
        with hardcharger.connect(
            uri=hardcharger_service.uri,
            db_kwargs=hardcharger_service.connection_kwargs,
            autocommit=True,
        ) as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE TABLE test_table (id INTEGER, name VARCHAR)")
                cur.execute("INSERT INTO test_table VALUES (1, 'test')")

            with conn.cursor() as cur:
                cur.execute("SELECT * FROM test_table")
                result = cur.fetchone()
                assert result is not None
                assert result[0] == 1

``exec_hardcharger`` runs SQL using the bundled container CLI so you can seed data without a driver. It returns an exit code and CSV output with a header row:

.. code-block:: python

    from pytest_databases.docker.hardcharger import HardchargerService, exec_hardcharger

    pytest_plugins = ["pytest_databases.docker.hardcharger"]


    def test(hardcharger_service: HardchargerService) -> None:
        exit_code, output = exec_hardcharger(
            container=hardcharger_service.container,
            sql="SELECT 42 AS answer",
            user=hardcharger_service.username,
            password=hardcharger_service.password,
        )
        assert exit_code == 0
        assert output.decode().splitlines() == ["answer", "42"]

Available Fixtures
------------------

* ``hardcharger_image``: Container image (default ``ghcr.io/gizmodata/hardcharger:latest``).
* ``hardcharger_username``: Administrator user name (default ``hardcharger_username``).
* ``hardcharger_password``: Administrator password (default ``hardcharger_password``).
* ``hardcharger_service``: Yields a running :class:`~pytest_databases.docker.hardcharger.HardchargerService` instance.
* ``xdist_hardcharger_isolation_level``: Container teardown mode: ``"database"`` (default, keeps containers for reuse)
  or ``"server"`` (removes each container on teardown).

Override ``hardcharger_image`` to pin a version:

.. code-block:: python

    @pytest.fixture(scope="session")
    def hardcharger_image():
        return "ghcr.io/gizmodata/hardcharger:2.10.0"

Parallel Testing (xdist)
------------------------

Under ``pytest-xdist``, each worker gets its own ``hardcharger_<worker>`` container because in-memory DuckDB cannot host
independent worker databases. Here, ``xdist_hardcharger_isolation_level`` only controls when those containers are
removed.

.. code-block:: python

    @pytest.fixture(scope="session")
    def xdist_hardcharger_isolation_level():
        return "server"

Service API
-----------

.. automodule:: pytest_databases.docker.hardcharger
   :members:
   :undoc-members:
   :show-inheritance:
