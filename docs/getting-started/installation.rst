Installation
============

``pytest-databases`` requires Python 3.11 or later. Base dependencies are ``pytest``, ``filelock``, and ``docker``.

.. tab-set::
   :sync-group: installer

   .. tab-item:: uv
      :sync: uv

      .. code-block:: bash

         uv add --dev pytest-databases

   .. tab-item:: pip
      :sync: pip

      .. code-block:: bash

         pip install pytest-databases

   .. tab-item:: pdm
      :sync: pdm

      .. code-block:: bash

         pdm add --dev pytest-databases

   .. tab-item:: poetry
      :sync: poetry

      .. code-block:: bash

         poetry add --group dev pytest-databases

Every ``*_service`` fixture checks readiness with Python's standard library or with tools inside the container image.
The base package installs no database driver, so install the client library your application uses alongside
``pytest-databases``.

Embedded PostgreSQL
~~~~~~~~~~~~~~~~~~~

The embedded PostgreSQL service runs local ``initdb`` and ``postgres`` binaries instead of a container. The
``embedded-postgres`` extra installs them (``pgembed`` on Python 3.12+ and ``pgserver`` on Python 3.11). Without that
extra, the service looks for PostgreSQL in ``PG_BIN_DIR``, ``PATH``, or ``pg_config --bindir``.

.. tab-set::
   :sync-group: installer

   .. tab-item:: uv
      :sync: uv

      .. code-block:: bash

         uv add --dev "pytest-databases[embedded-postgres]"

   .. tab-item:: pip
      :sync: pip

      .. code-block:: bash

         pip install "pytest-databases[embedded-postgres]"

   .. tab-item:: pdm
      :sync: pdm

      .. code-block:: bash

         pdm add --dev "pytest-databases[embedded-postgres]"

   .. tab-item:: poetry
      :sync: poetry

      .. code-block:: bash

         poetry add --group dev "pytest-databases[embedded-postgres]"

Optional Extras
~~~~~~~~~~~~~~~

The extras below remain for projects that pin ``pytest-databases[<extra>]``. Apart from ``embedded-postgres``, no
``*_service`` fixture requires an extra. Extras that install a package supply a client for your own tests or for a
deprecated client fixture.

.. list-table:: Available extras
   :widths: 25 35 40
   :header-rows: 1

   * - Extra
     - Installs
     - Notes
   * - ``azure``, ``azure-blob``, ``azure-storage``
     - ``azure-storage-blob``
     - Same contents. ``azure-storage`` is kept as a compatibility alias.
   * - ``bigquery``
     - ``google-cloud-bigquery``
     - Used by the deprecated ``bigquery_client`` fixture.
   * - ``duckdb``
     - ``duckdb``
     - Optional convenience extra for ``duckdb_service`` / ``duckdb_function_service``.
   * - ``embedded-postgres``
     - ``pgembed`` (Python 3.12+) or ``pgserver`` (Python 3.11)
     - PostgreSQL server binaries for ``embedded_postgres_service``.
   * - ``gizmosql``
     - ``adbc-driver-flightsql``, ``pyarrow``
     - Used by the deprecated ``gizmosql_connection`` fixture.
   * - ``postgres``
     - ``psycopg>=3``
     - Used by the deprecated PostgreSQL-family ``*_connection`` fixtures.
   * - ``redis``, ``dragonfly``, ``keydb``
     - ``redis``
     - Same contents.
   * - ``spanner``
     - ``google-cloud-spanner``
     - Used by the deprecated ``spanner_connection`` fixture.
   * - ``cockroachdb``, ``elasticsearch7``, ``elasticsearch8``, ``mongodb``, ``oracle``, ``valkey``
     - nothing
     - Empty compatibility extras. Install the client driver directly when using deprecated client fixtures.
   * - ``mariadb``, ``mssql``, ``mysql``, ``yugabyte``
     - nothing
     - Empty compatibility extras.

Providers without an extra (Db2, Dolt, Floci, LocalStack, MailDotNull, Mailpit, MinIO, Pub/Sub, RabbitMQ, Redpanda,
RustFS, Snowflake, and the rest) only need the base package.
