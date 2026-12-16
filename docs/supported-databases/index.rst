Supported Providers
===================

``pytest-databases`` ships clientless fixture plugins for relational databases, analytical engines, document, key-value, and search stores, object storage, message brokers, and cloud emulators.

Relational SQL
--------------

.. list-table::
   :header-rows: 1
   :widths: 18 30 24 14 14

   * - Provider
     - Plugin Module
     - Primary Fixture
     - Default Isolation
     - Guide
   * - PostgreSQL / pgvector / ParadeDB / AlloyDB Omni
     - ``pytest_databases.docker.postgres``
     - ``postgres_service``
     - ``database`` (or ``template``)
     - :doc:`postgres`
   * - Embedded PostgreSQL
     - ``pytest_databases.embedded.postgres``
     - ``embedded_postgres_service``
     - ``database`` (or ``template``)
     - :doc:`embedded_postgres`
   * - Embedded SQLite
     - ``pytest_databases.embedded.sqlite``
     - ``sqlite_service`` / ``sqlite_function_service``
     - per-worker / per-test file
     - :doc:`embedded_sqlite`
   * - PgBouncer
     - ``pytest_databases.docker.pgbouncer``
     - ``pgbouncer_service``
     - follows upstream Postgres
     - :doc:`pgbouncer`
   * - MySQL
     - ``pytest_databases.docker.mysql``
     - ``mysql_service``
     - ``database``
     - :doc:`mysql`
   * - MariaDB
     - ``pytest_databases.docker.mariadb``
     - ``mariadb_service``
     - ``database``
     - :doc:`mariadb`
   * - Dolt
     - ``pytest_databases.docker.dolt``
     - ``dolt_service``
     - ``database``
     - :doc:`dolt`
   * - Doltgres
     - ``pytest_databases.docker.doltgres``
     - ``doltgres_service``
     - ``database``
     - :doc:`doltgres`
   * - Oracle (18c XE, 26ai Free, ADB-Free)
     - ``pytest_databases.docker.oracle``
     - ``oracle_service`` / ``oracle_adb_service``
     - ``database``
     - :doc:`oracle`
   * - Microsoft SQL Server
     - ``pytest_databases.docker.mssql``
     - ``mssql_service``
     - ``database``
     - :doc:`sqlserver`
   * - IBM Db2
     - ``pytest_databases.docker.db2``
     - ``db2_service``
     - ``database``
     - :doc:`db2`
   * - SAP ASE (Sybase)
     - ``pytest_databases.docker.sybase``
     - ``sybase_service``
     - ``database``
     - :doc:`sybase`
   * - SAP SQL Anywhere
     - ``pytest_databases.docker.sqlanywhere``
     - ``sqlanywhere_service``
     - ``server``
     - :doc:`sqlanywhere`

Distributed and Analytical Engines
----------------------------------

.. list-table::
   :header-rows: 1
   :widths: 18 30 24 14 14

   * - Provider
     - Plugin Module
     - Primary Fixture
     - Default Isolation
     - Guide
   * - CockroachDB
     - ``pytest_databases.docker.cockroachdb``
     - ``cockroachdb_service``
     - ``database``
     - :doc:`cockroachdb`
   * - YugabyteDB
     - ``pytest_databases.docker.yugabyte``
     - ``yugabyte_service``
     - ``database``
     - :doc:`yugabyte`
   * - Spanner
     - ``pytest_databases.docker.spanner``
     - ``spanner_service``
     - ``database``
     - :doc:`spanner`
   * - BigQuery
     - ``pytest_databases.docker.bigquery``
     - ``bigquery_service``
     - ``server``
     - :doc:`bigquery`
   * - Snowflake (Embucket)
     - ``pytest_databases.docker.snowflake``
     - ``snowflake_service``
     - ``database``
     - :doc:`snowflake`
   * - Teradata Vantage
     - ``pytest_databases.docker.teradata``
     - ``teradata_service`` / ``teradata_external_service``
     - ``server``
     - :doc:`teradata`
   * - GizmoSQL (Arrow Flight SQL)
     - ``pytest_databases.docker.gizmosql``
     - ``gizmosql_service``
     - ``database``
     - :doc:`gizmosql`
   * - Hardcharger (DuckDB)
     - ``pytest_databases.docker.hardcharger``
     - ``hardcharger_service``
     - ``database``
     - :doc:`hardcharger`
   * - Embedded DuckDB
     - ``pytest_databases.embedded.duckdb``
     - ``duckdb_service`` / ``duckdb_function_service``
     - per-worker / per-test file
     - :doc:`embedded_duckdb`

Document, Key-Value, and Search
-------------------------------

.. list-table::
   :header-rows: 1
   :widths: 18 30 24 14 14

   * - Provider
     - Plugin Module
     - Primary Fixture
     - Default Isolation
     - Guide
   * - MongoDB
     - ``pytest_databases.docker.mongodb``
     - ``mongodb_service``
     - ``database``
     - :doc:`mongodb`
   * - Redis / Dragonfly / KeyDB
     - ``pytest_databases.docker.redis``
     - ``redis_service``
     - ``database``
     - :doc:`redis`
   * - Valkey
     - ``pytest_databases.docker.valkey``
     - ``valkey_service``
     - ``database``
     - :doc:`valkey`
   * - Elasticsearch (7, 8, 9)
     - ``pytest_databases.docker.elastic_search``
     - ``elasticsearch_service``
     - ``server``
     - :doc:`elasticsearch`

Object Storage, Messaging, and Cloud Emulators
----------------------------------------------

.. list-table::
   :header-rows: 1
   :widths: 18 30 24 14 14

   * - Provider
     - Plugin Module
     - Primary Fixture
     - Default Isolation
     - Guide
   * - MinIO
     - ``pytest_databases.docker.minio``
     - ``minio_service``
     - ``database``
     - :doc:`minio`
   * - RustFS
     - ``pytest_databases.docker.rustfs``
     - ``rustfs_service``
     - ``database``
     - :doc:`rustfs`
   * - SeaweedFS
     - ``pytest_databases.docker.seaweedfs``
     - ``seaweedfs_service``
     - ``database``
     - :doc:`seaweedfs`
   * - Garage
     - ``pytest_databases.docker.garage``
     - ``garage_service``
     - ``database``
     - :doc:`garage`
   * - Azure Blob Storage (Azurite)
     - ``pytest_databases.docker.azure_blob``
     - ``azure_blob_service``
     - ``database``
     - :doc:`azure_blob_storage`
   * - Redpanda (Kafka)
     - ``pytest_databases.docker.redpanda``
     - ``redpanda_service``
     - ``database``
     - :doc:`redpanda`
   * - RabbitMQ
     - ``pytest_databases.docker.rabbitmq``
     - ``rabbitmq_service``
     - ``database``
     - :doc:`rabbitmq`
   * - Pub/Sub
     - ``pytest_databases.docker.pubsub``
     - ``pubsub_service``
     - ``database``
     - :doc:`pubsub`
   * - LocalStack / MiniStack
     - ``pytest_databases.docker.localstack``
     - ``localstack_service``
     - ``database``
     - :doc:`localstack`
   * - Floci (AWS, Azure, Google Cloud, OCI)
     - ``pytest_databases.docker.floci``
     - ``floci_*_service``
     - ``database``
     - :doc:`floci`
   * - Cloudflare (KV, R2, D1)
     - ``pytest_databases.docker.cloudflare``
     - ``cloudflare_service``
     - ``database``
     - :doc:`cloudflare`
   * - MailDotNull (HTTP and SMTP)
     - ``pytest_databases.docker.maildotnull``
     - ``maildotnull_service`` / ``maildotnull_inbox``
     - ``server``
     - :doc:`maildotnull`
   * - Mailpit (SMTP)
     - ``pytest_databases.docker.mailpit``
     - ``mailpit_service`` / ``mailpit_inbox``
     - ``server``
     - :doc:`mailpit`

.. toctree::
   :maxdepth: 1
   :hidden:

   postgres
   embedded_postgres
   embedded_sqlite
   embedded_duckdb
   pgbouncer
   mysql
   mariadb
   dolt
   doltgres
   oracle
   sqlserver
   db2
   sybase
   sqlanywhere
   cockroachdb
   yugabyte
   spanner
   bigquery
   snowflake
   teradata
   gizmosql
   hardcharger
   mongodb
   redis
   valkey
   elasticsearch
   minio
   rustfs
   seaweedfs
   garage
   azure_blob_storage
   redpanda
   rabbitmq
   pubsub
   localstack
   floci
   cloudflare
   maildotnull
   mailpit
