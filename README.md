<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/litestar-org/branding/main/assets/projects/pytest-databases/svg/banner-inline-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/litestar-org/branding/main/assets/projects/pytest-databases/svg/banner-inline-light.svg">
  <img alt="pytest-databases" src="https://raw.githubusercontent.com/litestar-org/branding/main/assets/projects/pytest-databases/svg/banner-inline-light.svg" width="600">
</picture>

[![PyPI - Version](https://img.shields.io/pypi/v/pytest-databases?labelColor=202235&color=edb641&logo=python&logoColor=edb641)](https://pypi.org/project/pytest-databases/)
[![PyPI - Python Versions](https://img.shields.io/pypi/pyversions/pytest-databases?labelColor=202235&color=edb641&logo=python&logoColor=edb641)](https://pypi.org/project/pytest-databases/)
[![CI](https://github.com/litestar-org/pytest-databases/actions/workflows/ci.yaml/badge.svg)](https://github.com/litestar-org/pytest-databases/actions/workflows/ci.yaml)
[![License - MIT](https://img.shields.io/badge/license-MIT-202235.svg?labelColor=202235&color=edb641)](LICENSE)

Ready-made database, cache, broker, storage, and cloud emulator fixtures for pytest.

[Documentation](https://litestar-org.github.io/pytest-databases/latest/) · [Supported Providers](https://litestar-org.github.io/pytest-databases/latest/supported-databases/index.html) · [Configuration](https://litestar-org.github.io/pytest-databases/latest/getting-started/configuration.html)

</div>

`pytest-databases` manages ephemeral database and emulator containers on **Docker** or **Podman** (plus local **Embedded PostgreSQL**, **SQLite**, and **DuckDB** with no container runtime). Service fixtures are clientless, so the base package requires no database driver. Each fixture returns a typed handle that you pass to your own driver or ORM.

## Installation

Supports Python 3.11, 3.12, 3.13, 3.14, and 3.15.

```bash
uv add --dev pytest-databases
```

```bash
pip install pytest-databases
```

For local Embedded PostgreSQL without Docker or Podman:

```bash
uv add --dev "pytest-databases[embedded-postgres]"
```

## Quick Start

Enable the provider plugins you need in `conftest.py`:

```python
pytest_plugins = [
    "pytest_databases.docker.postgres",
    "pytest_databases.docker.redis",
]
```

Or register plugins dynamically inside a subdirectory `tests/integration/conftest.py` so unit tests stay fast:

```python
import pytest
from pytest_databases import register_plugins


def pytest_configure(config: pytest.Config) -> None:
    register_plugins(config, "postgres", "redis")
```

Inject the service fixture into your tests or application fixtures:

```python
import psycopg
from pytest_databases.docker.postgres import PostgresService


def test_select_one(postgres_service: PostgresService) -> None:
    with psycopg.connect(postgres_service.uri, autocommit=True) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
```

## Parallel Tests & Runtimes

- **`pytest-xdist` isolation**: By default, workers share one container and receive isolated databases, schemas, buckets, or prefixes. Override `xdist_<backend>_isolation_level` to `"server"` for per-worker containers, or `"template"` on PostgreSQL to clone a template database per worker.
- **Docker & Podman**: Auto-detected with Docker preferred when both are available. Switch explicitly with `pytest --container-runtime=podman` or `PYTEST_DATABASES_CONTAINER_RUNTIME=podman`.
- **Keep containers warm locally**: Run `pytest --keep-containers` (or set `PYTEST_DATABASES_KEEP_CONTAINERS=1`) to reuse containers across local test runs.
- **PostgreSQL Docker vs. Embedded**: Target `postgres_any_service` and switch between Docker and Embedded PostgreSQL with `pytest --postgres-backend=embedded`.

See the [Configuration Guide](https://litestar-org.github.io/pytest-databases/latest/getting-started/configuration.html) for all CLI options, `pyproject.toml` settings, environment variables, and container helpers.

## Supported Providers

| Category | Providers |
| --- | --- |
| **Relational SQL** | PostgreSQL (11-19, pgvector, ParadeDB, AlloyDB Omni, Embedded, Logical and Streaming Replication, PgBouncer), SQLite (Embedded), MySQL (8.4 LTS, 26.10, Streaming Replication), MariaDB (11.4 LTS, 13.1), Dolt, Doltgres, Oracle (18c XE, 26ai Free, ADB-Free), SQL Server, IBM Db2 (12.1.6.0), SAP ASE (Sybase), SAP SQL Anywhere |
| **Distributed & Analytical** | CockroachDB, YugabyteDB, Spanner, Google BigQuery, Snowflake (Embucket), Teradata Vantage, GizmoSQL (Arrow Flight SQL), Hardcharger (DuckDB), DuckDB (Embedded) |
| **Document, KV & Search** | MongoDB, Redis, Valkey, Dragonfly, KeyDB, Elasticsearch (7, 8, 9) |
| **Storage, Messaging & Cloud** | MinIO, RustFS, Azure Blob Storage (Azurite), Redpanda, RabbitMQ, Google Cloud Pub/Sub, LocalStack / MiniStack, Floci (AWS, Azure, Google Cloud, OCI), Cloudflare (KV, R2, D1), MailDotNull (HTTP, SMTP), Mailpit (SMTP) |

Browse fixture names, images, and usage examples in the [Supported Providers Documentation](https://litestar-org.github.io/pytest-databases/latest/supported-databases/index.html).

## License

MIT. See [LICENSE](LICENSE).
