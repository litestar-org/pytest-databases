Teradata Vantage
================

Container and external endpoint fixtures for Teradata Vantage.

Teradata Vantage Express ships as a VM/OVA image rather than a public Docker Hub image.
``pytest_databases.docker.teradata`` supports a bring-your-own container image
(``teradata_service``) and an external endpoint (``teradata_external_service``). Both
fixtures skip when their configuration environment variable is unset.

Examples
--------

.. tab-set::

    .. tab-item:: External endpoint

        .. code-block:: python

            from __future__ import annotations

            import teradatasql


            def test_teradata_external(teradata_external_service) -> None:
                with teradatasql.connect(**teradata_external_service.connection_config) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                        assert cur.fetchone() == (1,)

    .. tab-item:: BYO container image

        .. code-block:: python

            from __future__ import annotations

            import teradatasql


            def test_teradata_container(teradata_service) -> None:
                with teradatasql.connect(**teradata_service.connection_config) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT 1")
                        assert cur.fetchone() == (1,)

Configuration
-------------

* ``teradata_image`` (env ``TERADATA_IMAGE`` or ``TERADATA_TEST_IMAGE``): BYO image for ``teradata_service``. Unset skips the fixture.
* ``teradata_external_host`` (env ``TERADATA_EXTERNAL_HOST`` or ``TERADATA_HOST``): Hostname or IP for ``teradata_external_service``. Unset skips the fixture.
* ``teradata_external_port`` / ``teradata_port`` (env ``TERADATA_EXTERNAL_PORT`` or ``TERADATA_PORT``): Gateway port (default ``1025`` for external endpoints, ephemeral host port for containers).
* ``teradata_user`` / ``teradata_password`` (env ``TERADATA_USER`` / ``TERADATA_PASSWORD``): Login credentials (default ``"dbc"``).
* ``teradata_database``, ``teradata_logmech``, ``teradata_logdata``, ``teradata_sslmode``, ``teradata_encryptdata``, ``teradata_tmode``: Optional session parameters from matching ``TERADATA_*`` environment variables.
* ``teradata_service_environment``: Extra environment variables passed to ``teradata_service`` (default ``{}``).
* ``teradata_startup_timeout`` (env ``TERADATA_STARTUP_TIMEOUT``): Readiness timeout in seconds (default ``300.0``).
* ``xdist_teradata_isolation_level``: Worker isolation mode for ``teradata_service``: ``"server"`` (default) or ``"database"``.

Service API
-----------

.. automodule:: pytest_databases.docker.teradata
    :members:
