Yugabyte
========

Container fixtures for `YugabyteDB <https://www.yugabyte.com/>`_.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

The fixture starts YugabyteDB and checks readiness with YugabyteDB's bundled tools.
Connect using whichever PostgreSQL-compatible client or ORM your app uses.

Usage Example
-------------

.. code-block:: python

    import pytest
    import psycopg
    from pytest_databases.docker.yugabyte import YugabyteService

    pytest_plugins = ["pytest_databases.docker.yugabyte"]

    @pytest.fixture(scope="session")
    def yugabyte_uri(yugabyte_service: YugabyteService) -> str:
        return (
            f"postgresql://{yugabyte_service.user}:{yugabyte_service.password}"
            f"@{yugabyte_service.host}:{yugabyte_service.port}/{yugabyte_service.database}?sslmode=disable"
        )

    def test_yugabyte_service(yugabyte_uri: str) -> None:
        with psycopg.connect(yugabyte_uri) as conn:
            db_open = conn.execute("SELECT 1").fetchone()
            assert db_open is not None and db_open[0] == 1

Available Fixtures
------------------

* ``yugabyte_image``: Container image (default ``"software.yugabyte.com/yugabytedb/yugabyte:latest"``).
* ``yugabyte_user``: Login user (default ``"yugabyte"``).
* ``yugabyte_password``: Login password (default ``"yugabyte"``).
* ``yugabyte_database``: Database name (default ``"pytest_databases"``; ``<yugabyte_database>_<worker>`` under xdist ``"database"`` isolation).
* ``yugabyte_port``: Optional pinned host port (default ``None``, env ``YUGABYTE_PORT``).
* ``yugabyte_startup_timeout``: Startup timeout in seconds (default ``120``, env ``YUGABYTE_STARTUP_TIMEOUT``).
* ``yugabyte_shm_size``: Optional ``/dev/shm`` size such as ``"256m"`` (default ``None``, env ``YUGABYTE_SHM_SIZE``).
* ``yugabyte_mem_limit``: Optional memory limit such as ``"2g"`` (default ``None``, env ``YUGABYTE_MEM_LIMIT``).
* ``yugabyte_tmpfs``: Optional tmpfs mount mapping (default ``None``).
* ``yugabyte_env``: Optional extra container environment variables (default ``None``).
* ``yugabyte_command``: Optional command override or argument list (default ``None``, env ``YUGABYTE_COMMAND``).
* ``yugabyte_platform``: Optional target platform such as ``"linux/amd64"`` (default ``None``, env ``YUGABYTE_PLATFORM``).
* ``xdist_yugabyte_isolation_level``: Worker isolation mode: ``"database"`` (default) or ``"server"``.
* ``yugabyte_service``: Yields a :class:`~pytest_databases.docker.yugabyte.YugabyteService` container.

Service API
-----------

.. automodule:: pytest_databases.docker.yugabyte
   :members:
   :undoc-members:
   :show-inheritance:
