"""PostgreSQL, pgvector, ParadeDB, and AlloyDB Omni container service fixtures."""

from __future__ import annotations

import contextlib
import dataclasses
import importlib
import inspect
import math
import os
import re
import shlex
import tempfile
import time
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import filelock
import pytest
from docker.errors import APIError

from pytest_databases.embedded._pgwire import run_simple_query
from pytest_databases.helpers import (
    DEFAULT_TEMPLATE_NAME,
    PostgresTemplateSupport,
    compute_fingerprint,
    container_file_lock,
    env_command,
    env_port,
    env_positive_int,
    env_str,
    exec_output_to_bytes,
    first_registered_fixture,
    get_xdist_worker_num,
    has_external_fixture_override,
    is_fixture_registered,
    make_connection_string,
    normalize_command,
    read_init_scripts,
    run_container_init_once,
    run_container_init_scripts,
    simple_string_hash,
    split_template_setup,
    tcp_port_open,
    validate_identifier,
)
from pytest_databases.types import PostgresServiceProtocol, PostgresXdistIsolationLevel, ServiceContainer

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from docker.models.containers import Container
    from psycopg import Connection

    from pytest_databases._service import DockerService

__all__ = (
    "ALLOYDB_OMNI_INIT_SQL",
    "ALLOYDB_OMNI_LEGACY_PRELOAD_LIBRARIES",
    "ALLOYDB_OMNI_PRELOAD_LIBRARIES",
    "DEFAULT_ALLOYDB_OMNI_SHM_SIZE",
    "DEFAULT_ALLOYDB_OMNI_STARTUP_TIMEOUT",
    "DEFAULT_POSTGRES_STARTUP_TIMEOUT",
    "PGVECTOR_INIT_SQL",
    "ExternalPostgresService",
    "PostgresReplicationService",
    "PostgresService",
    "PostgresServiceProtocol",
    "PostgresTemplateOptions",
    "alloydb_omni_15_connection",
    "alloydb_omni_15_port",
    "alloydb_omni_15_service",
    "alloydb_omni_16_connection",
    "alloydb_omni_16_port",
    "alloydb_omni_16_service",
    "alloydb_omni_17_connection",
    "alloydb_omni_17_port",
    "alloydb_omni_17_service",
    "alloydb_omni_18_connection",
    "alloydb_omni_18_port",
    "alloydb_omni_18_service",
    "alloydb_omni_command",
    "alloydb_omni_connection",
    "alloydb_omni_image",
    "alloydb_omni_legacy_command",
    "alloydb_omni_port",
    "alloydb_omni_service",
    "alloydb_omni_shm_size",
    "alloydb_omni_startup_timeout",
    "alloydb_omni_template_fingerprint_sources",
    "alloydb_omni_template_lock_dir",
    "alloydb_omni_template_name",
    "alloydb_omni_template_options",
    "alloydb_omni_template_setup",
    "build_alloydb_omni_command",
    "build_postgres_command",
    "clone_template_database",
    "create_worker_database",
    "drop_database_force",
    "exec_psql",
    "make_connection_string",
    "paradedb_15_connection",
    "paradedb_15_port",
    "paradedb_15_service",
    "paradedb_16_connection",
    "paradedb_16_port",
    "paradedb_16_service",
    "paradedb_17_connection",
    "paradedb_17_port",
    "paradedb_17_service",
    "paradedb_18_connection",
    "paradedb_18_port",
    "paradedb_18_service",
    "paradedb_19_connection",
    "paradedb_19_port",
    "paradedb_19_service",
    "paradedb_command",
    "paradedb_connection",
    "paradedb_image",
    "paradedb_port",
    "paradedb_service",
    "paradedb_shm_size",
    "paradedb_startup_timeout",
    "paradedb_template_fingerprint_sources",
    "paradedb_template_lock_dir",
    "paradedb_template_name",
    "paradedb_template_options",
    "paradedb_template_setup",
    "pgvector_13_connection",
    "pgvector_13_port",
    "pgvector_13_service",
    "pgvector_14_connection",
    "pgvector_14_port",
    "pgvector_14_service",
    "pgvector_15_connection",
    "pgvector_15_port",
    "pgvector_15_service",
    "pgvector_16_connection",
    "pgvector_16_port",
    "pgvector_16_service",
    "pgvector_17_connection",
    "pgvector_17_port",
    "pgvector_17_service",
    "pgvector_18_connection",
    "pgvector_18_port",
    "pgvector_18_service",
    "pgvector_19_connection",
    "pgvector_19_port",
    "pgvector_19_service",
    "pgvector_command",
    "pgvector_connection",
    "pgvector_image",
    "pgvector_port",
    "pgvector_service",
    "pgvector_shm_size",
    "pgvector_startup_timeout",
    "pgvector_template_fingerprint_sources",
    "pgvector_template_lock_dir",
    "pgvector_template_name",
    "pgvector_template_options",
    "pgvector_template_setup",
    "postgres_11_connection",
    "postgres_11_port",
    "postgres_11_service",
    "postgres_12_connection",
    "postgres_12_port",
    "postgres_12_service",
    "postgres_13_connection",
    "postgres_13_port",
    "postgres_13_service",
    "postgres_14_connection",
    "postgres_14_port",
    "postgres_14_service",
    "postgres_15_connection",
    "postgres_15_port",
    "postgres_15_service",
    "postgres_16_connection",
    "postgres_16_port",
    "postgres_16_service",
    "postgres_17_connection",
    "postgres_17_port",
    "postgres_17_service",
    "postgres_18_connection",
    "postgres_18_port",
    "postgres_18_service",
    "postgres_19_connection",
    "postgres_19_port",
    "postgres_19_service",
    "postgres_command",
    "postgres_connection",
    "postgres_database",
    "postgres_env",
    "postgres_external_host",
    "postgres_external_port",
    "postgres_external_service",
    "postgres_gucs",
    "postgres_host",
    "postgres_image",
    "postgres_init_sql",
    "postgres_logical_command",
    "postgres_logical_port",
    "postgres_logical_service",
    "postgres_logical_shm_size",
    "postgres_logical_template_fingerprint_sources",
    "postgres_logical_template_lock_dir",
    "postgres_logical_template_name",
    "postgres_logical_template_options",
    "postgres_logical_template_setup",
    "postgres_mem_limit",
    "postgres_password",
    "postgres_port",
    "postgres_replication_primary_port",
    "postgres_replication_replica_port",
    "postgres_replication_service",
    "postgres_service",
    "postgres_shm_size",
    "postgres_startup_timeout",
    "postgres_template_fingerprint_sources",
    "postgres_template_lock_dir",
    "postgres_template_name",
    "postgres_template_options",
    "postgres_template_setup",
    "postgres_tmpfs",
    "postgres_user",
    "provide_default_postgres_session",
    "provide_external_postgres_service",
    "provide_postgres_connection",
    "provide_postgres_logical_service",
    "provide_postgres_replication_service",
    "provide_postgres_service",
    "xdist_alloydb_omni_isolation_level",
    "xdist_paradedb_isolation_level",
    "xdist_pgvector_isolation_level",
    "xdist_postgres_isolation_level",
    "xdist_postgres_logical_isolation_level",
)

DEFAULT_POSTGRES_STARTUP_TIMEOUT: int = 60
DEFAULT_ALLOYDB_OMNI_STARTUP_TIMEOUT: int = 90
DEFAULT_ALLOYDB_OMNI_SHM_SIZE: str = "512m"

ALLOYDB_OMNI_LEGACY_PRELOAD_LIBRARIES: tuple[str, ...] = (
    "g_stats",
    "google_columnar_engine",
    "google_job_scheduler",
    "google_ml_integration",
    "google_storage",
    "pg_stat_statements",
)
ALLOYDB_OMNI_PRELOAD_LIBRARIES: tuple[str, ...] = (
    *ALLOYDB_OMNI_LEGACY_PRELOAD_LIBRARIES,
    "pg_textsearch",
)


ALLOYDB_OMNI_INIT_SQL: tuple[str, ...] = (
    *(
        f"DO $$ BEGIN CREATE EXTENSION IF NOT EXISTS {ext} CASCADE; "
        "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$;"
        for ext in (
            "google_columnar_engine",
            "pg_stat_statements",
            "vector",
            "alloydb_scann",
            "google_ml_integration",
            "alloydb_ai_nl",
        )
    ),
    (
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = 'pg_textsearch') THEN "
        "CREATE EXTENSION IF NOT EXISTS pg_textsearch CASCADE; "
        "END IF; "
        "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; "
        "END $$;"
    ),
)
_NETWORK_ALIAS_UNSAFE = re.compile(r"[^a-z0-9-]+")
_GUC_KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_POSTGRES_REPLICA_RESERVED_ENV: frozenset[str] = frozenset({
    "PGDATA",
    "PGPASSWORD",
    "POSTGRES_PRIMARY_HOST",
    "POSTGRES_PRIMARY_PORT",
    "POSTGRES_REPL_USER",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "POSTGRES_DB",
    "POSTGRES_HOST_AUTH_METHOD",
})
_POSTGRES_REPLICA_BOOTSTRAP_OUTER = (
    'mkdir -p "$PGDATA" && '
    'chmod 700 "$PGDATA" && '
    'if [ "$(id -u)" = "0" ]; then '
    'chown -R postgres:postgres "$PGDATA" && '
    "if command -v gosu >/dev/null 2>&1; then "
    'exec gosu postgres sh -eu -c "$1" pg-replica-inner; '
    "elif command -v su-exec >/dev/null 2>&1; then "
    'exec su-exec postgres sh -eu -c "$1" pg-replica-inner; '
    "else "
    'exec su -s /bin/sh postgres -c "$1"; '
    "fi; "
    "fi && "
    'exec sh -eu -c "$1" pg-replica-inner'
)
_POSTGRES_REPLICA_BOOTSTRAP_INNER = (
    "set -eu && "
    'chmod 700 "$PGDATA" && '
    'if [ ! -f "$PGDATA/PG_VERSION" ]; then '
    'pg_basebackup -h "$POSTGRES_PRIMARY_HOST" -p "$POSTGRES_PRIMARY_PORT" '
    '-U "$POSTGRES_REPL_USER" -D "$PGDATA" -Fp -Xs -R; '
    "fi && "
    "exec postgres -D \"$PGDATA\" -c hot_standby=on -c listen_addresses='*'"
)

PGVECTOR_INIT_SQL: tuple[str, ...] = (
    (
        "DO $$ BEGIN CREATE EXTENSION IF NOT EXISTS vector; "
        "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$;"
    ),
)
_TEMPLATE_CONTENTION_MARKERS: tuple[str, ...] = ("being accessed by other users", "tuple concurrently updated")
_TEMPLATE_CLONE_ATTEMPTS: int = 5


@dataclasses.dataclass
class PostgresService(ServiceContainer, PostgresTemplateSupport):
    """Connection metadata and lifecycle helpers for a PostgreSQL-compatible container service.

    Template helpers (:meth:`ensure_template`, :meth:`create_worker_database_from_template`,
    :meth:`sweep_worker_databases`, :meth:`clone_template_database`, :meth:`drop_database_force`) run ``psql``
    inside the container.
    """

    database: str
    password: str
    user: str

    def exec_sql(
        self,
        sql: str,
        *,
        database: str | None = None,
        tuples_only: bool = False,
        timeout: float | None = 30.0,
    ) -> tuple[int, bytes]:
        """Execute ``sql`` against ``database`` (defaults to ``self.database``) via in-container ``psql``.

        Returns:
            Tuple of ``(exit_code, output_bytes)``.
        """
        return exec_psql(
            self.container,
            user=self.user,
            password=self.password,
            database=database or self.database,
            sql=sql,
            tuples_only=tuples_only,
            timeout=timeout,
        )

    def _run_sql(self, database: str, sql: str, *, tuples_only: bool = False) -> tuple[int, bytes]:
        """Execute ``sql`` against ``database`` with ``psql`` inside the container.

        Returns:
            The ``psql`` exit code and output.
        """
        return self.exec_sql(sql, database=database, tuples_only=tuples_only, timeout=None)


@dataclasses.dataclass
class PostgresReplicationService:
    """Primary and streaming-replica PostgreSQL container pair sharing an isolated network."""

    primary: PostgresService
    replica: PostgresService
    network: str
    replication_user: str
    replication_password: str

    def wait_for_sync(self, *, timeout: float = 15.0, pause: float = 0.1) -> None:
        """Wait until ``replica`` replays all WAL generated on ``primary`` up to call time.

        Args:
            timeout: Maximum seconds to wait for replica WAL replay catch-up.
            pause: Seconds to sleep between replica replay LSN polls.

        Raises:
            ValueError: If ``timeout`` or ``pause`` is not a positive finite number.
            RuntimeError: If querying the WAL LSN on ``primary`` or ``replica`` fails.
            TimeoutError: If ``replica`` does not catch up before ``timeout`` expires.
        """
        timeout_val = _validate_positive_finite(timeout, "timeout")
        pause_val = _validate_positive_finite(pause, "pause")
        exit_code, output = self.primary.exec_sql("SELECT pg_current_wal_lsn()", database="postgres", tuples_only=True)
        lsn = output.decode(errors="replace").strip()
        if exit_code != 0 or not lsn:
            msg = f"Failed to read primary WAL LSN (exit {exit_code}): {lsn}"
            raise RuntimeError(msg)
        escaped_lsn = lsn.replace("'", "''")
        check_sql = f"SELECT pg_last_wal_replay_lsn() >= '{escaped_lsn}'::pg_lsn"
        deadline = time.monotonic() + timeout_val
        while True:
            replica_code, replica_out = self.replica.exec_sql(check_sql, database="postgres", tuples_only=True)
            if replica_code != 0:
                detail = replica_out.decode(errors="replace").strip()
                msg = f"Failed to query replica WAL replay LSN (exit {replica_code}): {detail}"
                raise RuntimeError(msg)
            if replica_out.strip() == b"t":
                return
            now = time.monotonic()
            if now >= deadline:
                msg = f"PostgreSQL replica did not replay WAL LSN {lsn} within {timeout_val}s."
                raise TimeoutError(msg)
            time.sleep(min(pause_val, deadline - now))


@dataclasses.dataclass
class ExternalPostgresService(PostgresTemplateSupport):
    """Connection metadata and SQL/template helpers for a pre-running PostgreSQL endpoint.

    Queries and template database management run directly over the stdlib PostgreSQL v3 wire
    protocol (`trust`, cleartext, MD5, or `SCRAM-SHA-256`) with zero container runtime or driver dependencies.
    """

    host: str
    port: int
    database: str
    user: str = "postgres"
    password: str = ""

    def exec_sql(
        self,
        sql: str,
        *,
        database: str | None = None,
        tuples_only: bool = False,
        timeout: float = 30.0,
    ) -> tuple[int, bytes]:
        """Execute ``sql`` against ``database`` (defaults to ``self.database``) over the v3 wire protocol.

        Args:
            sql: SQL statement text to execute.
            database: Optional target database override.
            tuples_only: Accepted for signature parity with :meth:`PostgresService.exec_sql`; wire output is
                always formatted as unaligned tab-separated tuples matching ``psql -tA``.
            timeout: Socket timeout in seconds.

        Returns:
            Tuple of ``(exit_code, output_bytes)`` where ``0`` is success, ``1`` is a SQL error, and ``2``
            is a connection or authentication failure.
        """
        del tuples_only
        return run_simple_query(
            self.host,
            self.port,
            user=self.user,
            database=database or self.database,
            sql=sql,
            password=self.password,
            timeout=timeout,
        )

    def _run_sql(self, database: str, sql: str, *, tuples_only: bool = False) -> tuple[int, bytes]:
        """Execute ``sql`` against ``database`` over the PostgreSQL wire protocol."""
        return self.exec_sql(sql, database=database, tuples_only=tuples_only)


@dataclasses.dataclass(frozen=True)
class PostgresTemplateOptions:
    """Template database settings used when the isolation level is ``"template"``.

    ``name`` is the template name prefix (None means ``"pytest_databases_template"``). ``setup`` is a callable
    receiving the staging PostgreSQL service, or SQL statements / ``.sql`` file paths whose text and contents are
    hashed into the template name. ``fingerprint_sources`` adds strings, bytes, files, or directories to that digest
    (use it to version a setup callable). ``lock_dir`` holds the cross-worker lock file (None means the system temp
    directory) and ``lock_timeout`` is the number of seconds to wait for it.
    """

    name: str | None = None
    setup: (
        Callable[[PostgresService], object]
        | Callable[[ExternalPostgresService], object]
        | str
        | Path
        | Sequence[str | Path]
        | None
    ) = None
    lock_dir: Path | str | None = None
    lock_timeout: float = 180.0
    fingerprint_sources: Sequence[str | bytes | Path] = ()


def build_postgres_command(
    gucs: Mapping[str, str] | None = None,
    *,
    base_command: str | list[str] | None = None,
) -> list[str] | str | None:
    """Return a PostgreSQL postmaster command with validated ``-c key=value`` GUC flags appended.

    Returns:
        ``base_command`` unchanged when ``gucs`` is empty or ``None``, otherwise a command list
        starting from ``base_command`` (or ``["postgres"]`` when unset or empty) with GUC flags.

    Raises:
        ValueError: If any GUC parameter name in ``gucs`` fails ``[A-Za-z_][A-Za-z0-9_.]*``.
    """
    if not gucs:
        return base_command
    normalized = normalize_command(base_command)
    if normalized is None:
        command: list[str] = ["postgres"]
    elif isinstance(normalized, str):
        command = shlex.split(normalized) or ["postgres"]
    else:
        command = normalized or ["postgres"]
    for key, value in gucs.items():
        if _GUC_KEY_PATTERN.fullmatch(key) is None:
            msg = f"Invalid PostgreSQL GUC parameter name: {key!r}"
            raise ValueError(msg)
        command.extend(["-c", f"{key}={value}"])
    return command


def build_alloydb_omni_command(
    *,
    include_textsearch: bool = True,
    extra_gucs: Mapping[str, str] | None = None,
) -> list[str]:
    """Return PostgreSQL postmaster args enabling verified AlloyDB Omni 15-18 columnar, BM25, ScaNN, and AI GUCs."""
    preload = ALLOYDB_OMNI_PRELOAD_LIBRARIES if include_textsearch else ALLOYDB_OMNI_LEGACY_PRELOAD_LIBRARIES
    gucs: dict[str, str] = {
        "shared_preload_libraries": ",".join(preload),
        "pg_stat_statements.track": "all",
        "google_columnar_engine.enabled": "on",
        "google_columnar_engine.memory_size_in_mb": "256",
        "omni_enable_ml_agent_process": "on",
        "google_ml_integration.enable_model_support": "on",
        "google_ml_integration.enable_ai_query_engine": "on",
        "alloydb_ai_nl.enabled": "on",
        "max_connections": "500",
    }
    if extra_gucs:
        gucs.update(extra_gucs)
    command = ["postgres"]
    for key, value in gucs.items():
        command.extend(["-c", f"{key}={value}"])
    return command


def exec_psql(
    container: Container,
    *,
    user: str,
    password: str,
    database: str,
    sql: str,
    tuples_only: bool = False,
    timeout: float | None = 30.0,
) -> tuple[int, bytes]:
    """Execute a SQL statement via ``psql`` over the container TCP loopback interface.

    Returns:
        The ``psql`` exit code and output.

    Raises:
        ValueError: If ``timeout`` is provided and is not a positive finite number.
    """
    environment: dict[str, str] = {"PGPASSWORD": password}
    if timeout is not None:
        validated_timeout = _validate_positive_finite(timeout, "timeout")
        environment["PGCONNECT_TIMEOUT"] = str(max(1, math.ceil(validated_timeout)))
        environment["PGOPTIONS"] = f"-c statement_timeout={max(1, round(validated_timeout * 1000))}"
    cmd = ["psql", "-v", "ON_ERROR_STOP=1", "-h", "localhost", "-p", "5432", "-U", user, "-d", database]
    if tuples_only:
        cmd.extend(["-tAc", sql])
    else:
        cmd.extend(["-c", sql])
    try:
        result = (
            container.exec_run(cmd, environment=environment, demux=True)
            if tuples_only
            else container.exec_run(cmd, environment=environment)
        )
    except APIError as exc:
        return -1, str(exc).encode()
    exit_code = result.exit_code if result.exit_code is not None else -1
    output = result.output
    if isinstance(output, tuple):
        stdout, stderr = output
        payload = (
            exec_output_to_bytes(stdout)
            if exit_code == 0
            else (exec_output_to_bytes(stderr) or exec_output_to_bytes(stdout))
        )
    else:
        payload = exec_output_to_bytes(output)
    return exit_code, payload


def create_worker_database(
    container: Container,
    *,
    user: str,
    password: str,
    db_name: str,
) -> None:
    """Create and verify a PostgreSQL database inside the container.

    Raises:
        RuntimeError: If ``CREATE DATABASE`` keeps failing or the verification query fails.
    """
    safe_db = validate_identifier(db_name)
    last_output = b""
    for _ in range(10):
        exit_code, output = exec_psql(
            container,
            user=user,
            password=password,
            database="postgres",
            sql=f'CREATE DATABASE "{safe_db}";',
        )
        if exit_code == 0 or b"already exists" in output:
            break
        last_output = output
        time.sleep(0.5)
    else:
        message = (
            f"CREATE DATABASE {safe_db!r} failed after 10 attempts: {last_output.decode(errors='replace').strip()}"
        )
        raise RuntimeError(message)
    exit_code, output = exec_psql(
        container,
        user=user,
        password=password,
        database=safe_db,
        sql="SELECT 1",
        tuples_only=True,
    )
    if exit_code != 0 or _last_output_line(output) != b"1":
        message = f"Verification SELECT against {safe_db!r} failed: {output.decode(errors='replace').strip()}"
        raise RuntimeError(message)


def clone_template_database(
    service: PostgresService,
    *,
    target_db: str,
    source_db: str | None = None,
) -> str:
    """Clone ``source_db`` into ``target_db`` using PostgreSQL ``CREATE DATABASE ... TEMPLATE``.

    Returns:
        The name of the created database.
    """
    return service.clone_template_database(target_db, source_db=source_db)


def drop_database_force(
    service: PostgresService,
    *,
    db_name: str,
) -> None:
    """Terminate active backends and drop ``db_name`` if it exists."""
    service.drop_database_force(db_name)


@contextlib.contextmanager
def provide_postgres_service(
    docker_service: DockerService,
    image: str,
    name: str,
    host: str,
    user: str,
    password: str,
    xdist_postgres_isolate: PostgresXdistIsolationLevel,
    host_port: int | None = None,
    timeout: int = 60,
    pause: float = 0.5,
    template: PostgresTemplateOptions | None = None,
    *,
    database: str = "pytest_databases",
    command: str | list[str] | None = None,
    gucs: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    shm_size: int | str | None = None,
    mem_limit: str | None = None,
    volumes: dict[str, dict[str, str]] | list[str] | None = None,
    tmpfs: dict[str, str] | None = None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
    network: str | None = None,
    network_aliases: Sequence[str] | None = None,
) -> Generator[PostgresService, None, None]:
    """Start and validate a PostgreSQL-compatible container service.

    Readiness runs ``SELECT 1`` through ``psql`` inside the container against ``postgres`` and then opens
    a TCP connection to the published host port. ``POSTGRES_USER`` and ``POSTGRES_DB`` are forwarded into
    the container environment so custom superuser names and database names initialize cleanly across
    official ``postgres``, ``pgvector``, ``paradedb``, and ``alloydbomni`` images. Effective credentials
    are derived from the merged container environment when ``env`` overrides ``POSTGRES_USER`` or
    ``POSTGRES_PASSWORD``.

    With ``xdist_postgres_isolate="template"`` the template described by ``template`` is built once per
    container and the service database (``<database>`` or ``<database>_<worker>``) is cloned from it.
    Any ``init_sql`` statements or ``.sql`` files run deterministically once against the provisioned
    database under a cross-worker file lock.

    Yields:
        A configured :class:`PostgresService` instance.
    """
    with _provide_postgres_container(
        docker_service,
        image=image,
        name=name,
        host=host,
        user=user,
        password=password,
        xdist_postgres_isolate=xdist_postgres_isolate,
        host_port=host_port,
        timeout=timeout,
        pause=pause,
        template=template,
        database=database,
        command=command,
        gucs=gucs,
        env=env,
        shm_size=shm_size,
        mem_limit=mem_limit,
        volumes=volumes,
        tmpfs=tmpfs,
        init_sql=init_sql,
        network=network,
        network_aliases=network_aliases,
    ) as service:
        yield service


@contextlib.contextmanager
def provide_postgres_logical_service(
    docker_service: DockerService,
    image: str = "postgres:19",
    name: str = "postgres-logical",
    host: str = "127.0.0.1",
    user: str = "postgres",
    password: str = "super-secret",
    xdist_postgres_isolate: PostgresXdistIsolationLevel = "database",
    host_port: int | None = None,
    timeout: int = DEFAULT_POSTGRES_STARTUP_TIMEOUT,
    pause: float = 0.5,
    template: PostgresTemplateOptions | None = None,
    *,
    database: str = "pytest_databases",
    max_replication_slots: int = 8,
    max_wal_senders: int = 8,
    command: str | Sequence[str] | None = None,
    gucs: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    shm_size: int | str | None = None,
    mem_limit: str | None = None,
    volumes: dict[str, dict[str, str]] | list[str] | None = None,
    tmpfs: dict[str, str] | None = None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
) -> Generator[PostgresService, None, None]:
    """Start a PostgreSQL container configured with ``wal_level=logical`` for CDC and replication tests.

    Launches ``postgres`` with ``-c wal_level=logical``, ``-c max_replication_slots=<n>``, and
    ``-c max_wal_senders=<n>``, verifying ``SHOW wal_level`` equals ``"logical"`` during readiness.

    Yields:
        A configured :class:`PostgresService` instance with logical replication enabled.

    Raises:
        ValueError: If ``max_replication_slots`` or ``max_wal_senders`` is not a positive integer.
    """
    if max_replication_slots <= 0 or max_wal_senders <= 0:
        msg = "max_replication_slots and max_wal_senders must be positive integers."
        raise ValueError(msg)
    normalized_cmd = normalize_command(command)
    if normalized_cmd is None:
        logical_command: list[str] = ["postgres"]
    elif isinstance(normalized_cmd, str):
        logical_command = shlex.split(normalized_cmd) or ["postgres"]
    else:
        logical_command = list(normalized_cmd) or ["postgres"]
    logical_command.extend([
        "-c",
        "wal_level=logical",
        "-c",
        f"max_replication_slots={max_replication_slots}",
        "-c",
        f"max_wal_senders={max_wal_senders}",
    ])
    with _provide_postgres_container(
        docker_service,
        image=image,
        name=name,
        host=host,
        user=user,
        password=password,
        xdist_postgres_isolate=xdist_postgres_isolate,
        host_port=host_port,
        timeout=timeout,
        pause=pause,
        template=template,
        database=database,
        command=logical_command,
        gucs=gucs,
        env=env,
        shm_size=shm_size,
        mem_limit=mem_limit,
        volumes=volumes,
        tmpfs=tmpfs,
        init_sql=init_sql,
        readiness_sql="SHOW wal_level",
        expected_readiness=b"logical",
    ) as service:
        yield service


@contextlib.contextmanager
def provide_postgres_replication_service(
    docker_service: DockerService,
    image: str = "postgres:19",
    name: str = "postgres-replication",
    host: str = "127.0.0.1",
    user: str = "postgres",
    password: str = "super-secret",
    xdist_postgres_isolate: PostgresXdistIsolationLevel = "database",
    primary_host_port: int | None = None,
    replica_host_port: int | None = None,
    timeout: int = DEFAULT_POSTGRES_STARTUP_TIMEOUT,
    pause: float = 0.5,
    template: PostgresTemplateOptions | None = None,
    *,
    database: str = "pytest_databases",
    replication_user: str = "replicator",
    replication_password: str = "replicator-secret",
    max_wal_senders: int = 8,
    max_replication_slots: int = 8,
    env: Mapping[str, str] | None = None,
    shm_size: int | str | None = None,
    mem_limit: str | None = None,
    volumes: dict[str, dict[str, str]] | list[str] | None = None,
    tmpfs: dict[str, str] | None = None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
) -> Generator[PostgresReplicationService, None, None]:
    """Start a PostgreSQL primary and streaming read-replica container pair on an isolated network.

    Launches a primary container configured with ``wal_level=replica``, provisions the replication role and
    ``pg_hba.conf`` entry once under a file lock, boots a streaming standby via ``pg_basebackup``, provisions
    ``database`` (plus optional ``template`` or ``init_sql``) on the primary, and waits for WAL sync before
    yielding.

    Yields:
        A configured :class:`PostgresReplicationService` instance.

    Raises:
        ValueError: If credentials, identifiers, WAL GUCs, timing options, or network aliases are invalid.
    """
    if not user:
        msg = "PostgreSQL user must be non-empty."
        raise ValueError(msg)
    base_db = validate_identifier(database)
    safe_repl_user = validate_identifier(replication_user)
    if not replication_password:
        msg = "PostgreSQL replication_password must be non-empty."
        raise ValueError(msg)
    if (
        isinstance(max_wal_senders, bool)
        or max_wal_senders <= 0
        or isinstance(max_replication_slots, bool)
        or max_replication_slots <= 0
    ):
        msg = "max_wal_senders and max_replication_slots must be positive integers."
        raise ValueError(msg)
    _validate_positive_finite(timeout, "timeout")
    _validate_positive_finite(pause, "pause")

    targets = _resolve_replication_targets(
        name=name,
        base_db=base_db,
        isolate=xdist_postgres_isolate,
        primary_host_port=primary_host_port,
        replica_host_port=replica_host_port,
    )
    primary_env = _build_postgres_env(user=user, password=password, database=base_db, extra_env=env)
    effective_user = primary_env.get("POSTGRES_USER", user)
    if not effective_user:
        msg = "PostgreSQL user must be non-empty."
        raise ValueError(msg)
    effective_password = primary_env.get("POSTGRES_PASSWORD", "")

    network_name = docker_service.ensure_network(targets.network)
    primary_command = [
        "postgres",
        "-c",
        "wal_level=replica",
        "-c",
        f"max_wal_senders={max_wal_senders}",
        "-c",
        f"max_replication_slots={max_replication_slots}",
        "-c",
        "hot_standby=on",
        "-c",
        "listen_addresses=*",
    ]
    replica_env = _build_postgres_replica_env(
        replication_password=replication_password,
        primary_alias=targets.primary_alias,
        replication_user=safe_repl_user,
        extra_env=env,
    )
    primary_check = _build_postgres_replication_primary_check(effective_user, effective_password)
    replica_check = _build_postgres_replication_replica_check(effective_user, effective_password)

    with docker_service.run(
        image=image,
        check=primary_check,
        container_host=host,
        container_port=5432,
        name=targets.primary_name,
        command=primary_command,
        env=primary_env,
        timeout=timeout,
        pause=pause,
        transient=targets.transient,
        host_port=targets.primary_host_port,
        shm_size=shm_size,
        mem_limit=mem_limit,
        volumes=volumes,
        tmpfs=tmpfs,
        network=network_name,
        network_aliases=[targets.primary_alias],
    ) as primary_raw:
        _bootstrap_postgres_replication_primary(
            primary_raw.container,
            admin_user=effective_user,
            admin_password=effective_password,
            replication_user=safe_repl_user,
            replication_password=replication_password,
            lock_dir=docker_service.temp_dir,
        )
        with docker_service.run(
            image=image,
            check=replica_check,
            container_host=host,
            container_port=5432,
            name=targets.replica_name,
            entrypoint=["sh", "-eu", "-c"],
            command=[_POSTGRES_REPLICA_BOOTSTRAP_OUTER, "pg-replica-bootstrap", _POSTGRES_REPLICA_BOOTSTRAP_INNER],
            env=replica_env,
            timeout=timeout,
            pause=pause,
            transient=targets.transient,
            host_port=targets.replica_host_port,
            shm_size=shm_size,
            mem_limit=mem_limit,
            volumes=volumes,
            tmpfs=tmpfs,
            network=network_name,
            network_aliases=[targets.replica_alias],
        ) as replica_raw:
            primary = _initialize_postgres_container_database(
                primary_raw,
                user=effective_user,
                password=effective_password,
                db_name=targets.db_name,
                isolate=xdist_postgres_isolate,
                template=template,
                init_sql=init_sql,
                lock_dir=docker_service.temp_dir,
            )
            replica = PostgresService(
                host=replica_raw.host,
                port=replica_raw.port,
                container=replica_raw.container,
                container_port=replica_raw.container_port,
                database=targets.db_name,
                user=effective_user,
                password=effective_password,
            )
            replication_service = PostgresReplicationService(
                primary=primary,
                replica=replica,
                network=network_name,
                replication_user=safe_repl_user,
                replication_password=replication_password,
            )
            replication_service.wait_for_sync(timeout=timeout)
            yield replication_service


@contextlib.contextmanager
def provide_external_postgres_service(
    host: str,
    port: int = 5432,
    *,
    user: str = "postgres",
    password: str = "",
    database: str = "pytest_databases",
    maintenance_database: str = "postgres",
    xdist_postgres_isolate: PostgresXdistIsolationLevel = "database",
    template: PostgresTemplateOptions | None = None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
    lock_dir: Path | str | None = None,
    timeout: float = 60.0,
    pause: float = 0.5,
) -> Generator[ExternalPostgresService, None, None]:
    """Attach to a pre-started external PostgreSQL endpoint with clientless wire readiness and isolation.

    Uses the stdlib PostgreSQL v3 wire client (`trust`, cleartext, MD5, and `SCRAM-SHA-256`) to wait for
    readiness, create or clone per-worker databases, and execute optional ``init_sql`` scripts without
    requiring a container runtime, ``psql``, or ``psycopg``.

    Args:
        host: External PostgreSQL server hostname or IP address.
        port: External PostgreSQL server TCP port.
        user: Role name used for authentication and database setup.
        password: Optional role password (empty string for ``trust`` authentication).
        database: Base database name (suffixed ``_<worker>`` under ``pytest-xdist``).
        maintenance_database: Existing database probed for readiness and ``CREATE DATABASE`` statements.
        xdist_postgres_isolate: ``"database"`` or ``"template"`` (``"server"`` is rejected on fixed endpoints).
        template: Optional template database configuration when ``xdist_postgres_isolate="template"``.
        init_sql: Optional SQL statement, ``.sql`` file path, or sequence of statements/paths applied once.
        lock_dir: Optional directory for cross-worker coordination lock and marker files.
        timeout: Seconds to wait for the external server to accept queries.
        pause: Seconds between readiness probe attempts.

    Yields:
        Configured :class:`ExternalPostgresService` targeting the isolated database.

    Raises:
        ValueError: If ``user`` is empty, ``xdist_postgres_isolate="server"``, or timing values are non-positive.
        TimeoutError: If the external server does not answer ``SELECT 1`` within ``timeout`` seconds.
        RuntimeError: If database creation, template setup, or ``init_sql`` fails.
    """
    if not user:
        msg = "PostgreSQL user must be non-empty."
        raise ValueError(msg)
    if xdist_postgres_isolate == "server":
        msg = (
            "xdist_postgres_isolate='server' is not supported for external PostgreSQL endpoints; "
            "use 'database' or 'template'."
        )
        raise ValueError(msg)
    if timeout <= 0 or pause <= 0:
        msg = "timeout and pause must be strictly greater than zero."
        raise ValueError(msg)

    base_db = validate_identifier(database)
    maint_db = validate_identifier(maintenance_database)
    worker_num = get_xdist_worker_num()
    db_name = validate_identifier(f"{base_db}_{worker_num}") if worker_num is not None else base_db

    _wait_for_external_postgres(
        host,
        port,
        user=user,
        password=password,
        database=maint_db,
        timeout=timeout,
        pause=pause,
    )
    admin = ExternalPostgresService(host=host, port=port, database=maint_db, user=user, password=password)
    teardown_ctx = _provision_external_database(
        admin,
        db_name=db_name,
        isolate=xdist_postgres_isolate,
        template=template,
        init_sql=init_sql,
        lock_dir=lock_dir,
    )
    target = ExternalPostgresService(host=host, port=port, database=db_name, user=user, password=password)
    if xdist_postgres_isolate != "template":
        _apply_external_init_sql(target, admin=admin, init_sql=init_sql, lock_dir=lock_dir)
    try:
        yield target
    finally:
        if xdist_postgres_isolate == "template" and worker_num is not None and teardown_ctx is not None:
            _teardown_template_worker_database(teardown_ctx, db_name=db_name)


@contextlib.contextmanager
def provide_postgres_connection(
    service: PostgresService | ExternalPostgresService,
    *,
    fixture_name: str,
) -> Generator[Connection[Any], None, None]:
    """Emit a deprecation warning and yield a ``psycopg.Connection`` for ``service``.

    Yields:
        An open ``psycopg.Connection`` connected to ``service``.
    """
    warnings.warn(
        f"The '{fixture_name}' fixture is deprecated in v0.20.0 and will be removed in v1.0.0. "
        "Use the corresponding '*_service' fixture and construct your own psycopg connection.",
        DeprecationWarning,
        stacklevel=3,
    )
    psycopg_module = importlib.import_module("psycopg")
    with psycopg_module.connect(
        make_connection_string(
            host=service.host,
            port=service.port,
            user=service.user,
            password=service.password,
            database=service.database,
        ),
    ) as conn:
        yield conn


@contextlib.contextmanager
def provide_default_postgres_session(
    request: pytest.FixtureRequest,
) -> Generator[PostgresService | ExternalPostgresService, None, None]:
    """Yield ``postgres_service`` if registered, or provision a Docker/external PostgreSQL session fallback.

    Yields:
        Active :class:`PostgresService` or :class:`ExternalPostgresService`.
    """
    if is_fixture_registered(request, "postgres_service"):
        yield request.getfixturevalue("postgres_service")
        return

    options = _resolve_default_postgres_session_options(request)
    if options.external_host:
        with provide_external_postgres_service(
            host=options.external_host,
            port=options.external_port or 5432,
            user=options.user,
            password=options.password,
            database=options.database,
            xdist_postgres_isolate=options.isolate,
            timeout=options.timeout,
            template=options.template,
        ) as ext_service:
            yield ext_service
        return

    docker_service = request.getfixturevalue("docker_service")
    with provide_postgres_service(
        docker_service,
        image=options.image,
        name="postgres",
        host=options.host,
        user=options.user,
        password=options.password,
        xdist_postgres_isolate=options.isolate,
        host_port=options.host_port,
        timeout=options.timeout,
        template=options.template,
        database=options.database,
        command=options.command,
        env=options.env,
        shm_size=options.shm_size,
        mem_limit=options.mem_limit,
        tmpfs=options.tmpfs,
        gucs=options.gucs,
    ) as docker_pg_service:
        yield docker_pg_service


def _make_port_fixture(fixture_name: str, env_var: str, doc: str) -> Any:
    """Create a session-scoped optional host-port fixture backed by ``env_var``."""

    def _fixture() -> int | None:
        return env_port(env_var)

    _fixture.__name__ = fixture_name
    _fixture.__qualname__ = fixture_name
    _fixture.__doc__ = doc
    _fixture.__module__ = __name__
    return pytest.fixture(autouse=False, scope="session")(_fixture)


def _make_flavor_isolation_fixture(flavor: str, label: str) -> Any:
    """Create a session-scoped xdist isolation fixture for ``flavor`` inheriting ``xdist_postgres_isolation_level``."""
    fixture_name = f"xdist_{flavor}_isolation_level"

    def _fixture(xdist_postgres_isolation_level: PostgresXdistIsolationLevel) -> PostgresXdistIsolationLevel:
        return xdist_postgres_isolation_level

    cast("Any", _fixture).__signature__ = inspect.Signature([
        inspect.Parameter("xdist_postgres_isolation_level", inspect.Parameter.POSITIONAL_OR_KEYWORD),
    ])
    _fixture.__name__ = fixture_name
    _fixture.__qualname__ = fixture_name
    _fixture.__doc__ = (
        f"Return the pytest-xdist isolation level for {label} services (inherits ``xdist_postgres_isolation_level``)."
    )
    _fixture.__module__ = __name__
    return pytest.fixture(autouse=False, scope="session")(_fixture)


def _make_flavor_template_fixtures(flavor: str, label: str) -> tuple[Any, Any, Any, Any, Any]:
    """Create session-scoped template override fixtures for ``flavor`` inheriting ``postgres_template_options``."""
    name_fixture_name = f"{flavor}_template_name"
    setup_fixture_name = f"{flavor}_template_setup"
    lock_dir_fixture_name = f"{flavor}_template_lock_dir"
    fingerprint_fixture_name = f"{flavor}_template_fingerprint_sources"
    options_fixture_name = f"{flavor}_template_options"

    def _template_name() -> str | None:
        return None

    cast("Any", _template_name).__signature__ = inspect.Signature()
    _template_name.__name__ = name_fixture_name
    _template_name.__qualname__ = name_fixture_name
    _template_name.__doc__ = f"Return an optional template name prefix override for {label} services."
    _template_name.__module__ = __name__

    def _template_setup() -> Callable[[PostgresService], object] | str | Path | Sequence[str | Path] | None:
        return None

    cast("Any", _template_setup).__signature__ = inspect.Signature()
    _template_setup.__name__ = setup_fixture_name
    _template_setup.__qualname__ = setup_fixture_name
    _template_setup.__doc__ = f"Return an optional template setup override for {label} services."
    _template_setup.__module__ = __name__

    def _template_lock_dir() -> Path | str | None:
        return None

    cast("Any", _template_lock_dir).__signature__ = inspect.Signature()
    _template_lock_dir.__name__ = lock_dir_fixture_name
    _template_lock_dir.__qualname__ = lock_dir_fixture_name
    _template_lock_dir.__doc__ = f"Return an optional template lock directory override for {label} services."
    _template_lock_dir.__module__ = __name__

    def _template_fingerprint_sources() -> Sequence[str | bytes | Path] | None:
        return None

    cast("Any", _template_fingerprint_sources).__signature__ = inspect.Signature()
    _template_fingerprint_sources.__name__ = fingerprint_fixture_name
    _template_fingerprint_sources.__qualname__ = fingerprint_fixture_name
    _template_fingerprint_sources.__doc__ = (
        f"Return optional template fingerprint source overrides for {label} services."
    )
    _template_fingerprint_sources.__module__ = __name__

    def _template_options(**kwargs: Any) -> PostgresTemplateOptions:
        base: PostgresTemplateOptions = kwargs["postgres_template_options"]
        name: str | None = kwargs[name_fixture_name]
        setup: Callable[[PostgresService], object] | str | Path | Sequence[str | Path] | None = kwargs[
            setup_fixture_name
        ]
        lock_dir: Path | str | None = kwargs[lock_dir_fixture_name]
        fingerprint_sources: Sequence[str | bytes | Path] | None = kwargs[fingerprint_fixture_name]
        return PostgresTemplateOptions(
            name=base.name if name is None else name,
            setup=base.setup if setup is None else setup,
            lock_dir=base.lock_dir if lock_dir is None else lock_dir,
            lock_timeout=base.lock_timeout,
            fingerprint_sources=(base.fingerprint_sources if fingerprint_sources is None else fingerprint_sources),
        )

    param_names = [
        "postgres_template_options",
        name_fixture_name,
        setup_fixture_name,
        lock_dir_fixture_name,
        fingerprint_fixture_name,
    ]
    cast("Any", _template_options).__signature__ = inspect.Signature([
        inspect.Parameter(param, inspect.Parameter.POSITIONAL_OR_KEYWORD) for param in param_names
    ])
    _template_options.__name__ = options_fixture_name
    _template_options.__qualname__ = options_fixture_name
    _template_options.__doc__ = (
        f"Combine ``{flavor}_template_*`` overrides with ``postgres_template_options`` for {label} services."
    )
    _template_options.__module__ = __name__

    return (
        pytest.fixture(autouse=False, scope="session")(_template_name),
        pytest.fixture(autouse=False, scope="session")(_template_setup),
        pytest.fixture(autouse=False, scope="session")(_template_lock_dir),
        pytest.fixture(autouse=False, scope="session")(_template_fingerprint_sources),
        pytest.fixture(autouse=False, scope="session")(_template_options),
    )


def _merge_init_sql(
    default_init_sql: str | Path | Sequence[str | Path] | None,
    user_init_sql: str | Path | Sequence[str | Path] | None,
) -> str | Path | Sequence[str | Path] | None:
    """Combine default flavor ``init_sql`` with optional user ``postgres_init_sql`` overrides."""
    if default_init_sql is None:
        return user_init_sql
    if user_init_sql is None:
        return default_init_sql
    first = (default_init_sql,) if isinstance(default_init_sql, (str, Path)) else tuple(default_init_sql)
    second = (user_init_sql,) if isinstance(user_init_sql, (str, Path)) else tuple(user_init_sql)
    return (*first, *second)


def _make_flavor_tuning_fixtures(flavor: str, label: str) -> tuple[Any, Any]:
    """Create session-scoped ``command`` and ``shm_size`` overrides for ``flavor`` falling back to shared fixtures."""
    command_fixture_name = f"{flavor}_command"
    shm_size_fixture_name = f"{flavor}_shm_size"
    command_env_var = f"{flavor.upper()}_COMMAND"
    shm_size_env_var = f"{flavor.upper()}_SHM_SIZE"

    def _command(postgres_command: list[str] | str | None) -> list[str] | str | None:
        override = env_command(command_env_var)
        return override if override is not None else postgres_command

    _command.__name__ = command_fixture_name
    _command.__qualname__ = command_fixture_name
    _command.__doc__ = f"Return an optional postmaster command override for {label} containers ({command_env_var})."
    _command.__module__ = __name__

    def _shm_size(postgres_shm_size: int | str | None) -> int | str | None:
        override = env_str(shm_size_env_var)
        return override if override is not None else postgres_shm_size

    _shm_size.__name__ = shm_size_fixture_name
    _shm_size.__qualname__ = shm_size_fixture_name
    _shm_size.__doc__ = f"Return an optional shared-memory size override for {label} containers ({shm_size_env_var})."
    _shm_size.__module__ = __name__

    return (
        pytest.fixture(autouse=False, scope="session")(_command),
        pytest.fixture(autouse=False, scope="session")(_shm_size),
    )


def _make_postgres_service_fixture(
    fixture_name: str,
    *,
    name: str,
    port_fixture: str,
    doc: str,
    image: str | None = None,
    image_fixture: str | None = None,
    isolation_fixture_name: str = "xdist_postgres_isolation_level",
    template_options_fixture_name: str = "postgres_template_options",
    timeout_fixture_name: str | None = None,
    command_fixture_name: str | None = None,
    shm_size_fixture_name: str | None = "postgres_shm_size",
    mem_limit_fixture_name: str | None = "postgres_mem_limit",
    tmpfs_fixture_name: str | None = "postgres_tmpfs",
    env_fixture_name: str | None = "postgres_env",
    gucs_fixture_name: str | None = "postgres_gucs",
    init_sql_fixture_name: str | None = "postgres_init_sql",
    default_init_sql: str | Path | Sequence[str | Path] | None = None,
) -> Any:
    """Create a session-scoped PostgreSQL family service fixture."""

    def _fixture(**kwargs: Any) -> Generator[PostgresService, None, None]:
        resolved_image = kwargs[image_fixture] if image_fixture is not None else str(image)
        timeout = kwargs[timeout_fixture_name] if timeout_fixture_name is not None else DEFAULT_POSTGRES_STARTUP_TIMEOUT
        command = kwargs[command_fixture_name] if command_fixture_name is not None else None
        shm_size = kwargs[shm_size_fixture_name] if shm_size_fixture_name is not None else None
        mem_limit = kwargs[mem_limit_fixture_name] if mem_limit_fixture_name is not None else None
        tmpfs = kwargs[tmpfs_fixture_name] if tmpfs_fixture_name is not None else None
        env = kwargs[env_fixture_name] if env_fixture_name is not None else None
        gucs = kwargs[gucs_fixture_name] if gucs_fixture_name is not None else None
        user_init_sql = kwargs[init_sql_fixture_name] if init_sql_fixture_name is not None else None
        combined_init_sql = _merge_init_sql(default_init_sql, user_init_sql)
        with provide_postgres_service(
            kwargs["docker_service"],
            image=resolved_image,
            name=name,
            xdist_postgres_isolate=kwargs[isolation_fixture_name],
            host=kwargs["postgres_host"],
            user=kwargs["postgres_user"],
            password=kwargs["postgres_password"],
            host_port=kwargs[port_fixture],
            timeout=timeout,
            template=kwargs[template_options_fixture_name],
            database=kwargs["postgres_database"],
            command=command,
            gucs=gucs,
            env=env,
            shm_size=shm_size,
            mem_limit=mem_limit,
            tmpfs=tmpfs,
            init_sql=combined_init_sql,
        ) as service:
            yield service

    param_names = ["docker_service"]
    if image_fixture is not None:
        param_names.append(image_fixture)
    param_names.extend([
        isolation_fixture_name,
        "postgres_host",
        "postgres_user",
        "postgres_password",
        "postgres_database",
        port_fixture,
        template_options_fixture_name,
    ])
    param_names.extend(
        optional_fixture
        for optional_fixture in (
            timeout_fixture_name,
            command_fixture_name,
            shm_size_fixture_name,
            mem_limit_fixture_name,
            tmpfs_fixture_name,
            env_fixture_name,
            gucs_fixture_name,
            init_sql_fixture_name,
        )
        if optional_fixture is not None
    )
    cast("Any", _fixture).__signature__ = inspect.Signature([
        inspect.Parameter(param, inspect.Parameter.POSITIONAL_OR_KEYWORD) for param in param_names
    ])
    _fixture.__name__ = fixture_name
    _fixture.__qualname__ = fixture_name
    _fixture.__doc__ = doc
    _fixture.__module__ = __name__
    return pytest.fixture(autouse=False, scope="session")(_fixture)


def _make_postgres_connection_fixture(
    fixture_name: str,
    *,
    service_fixture: str,
    doc: str,
) -> Any:
    """Create a session-scoped deprecated psycopg connection fixture."""

    def _fixture(**kwargs: Any) -> Generator[Connection[Any], None, None]:
        with provide_postgres_connection(kwargs[service_fixture], fixture_name=fixture_name) as conn:
            yield conn

    _fixture.__signature__ = inspect.Signature([  # type: ignore[attr-defined]
        inspect.Parameter(service_fixture, inspect.Parameter.POSITIONAL_OR_KEYWORD),
    ])
    _fixture.__name__ = fixture_name
    _fixture.__qualname__ = fixture_name
    _fixture.__doc__ = doc
    _fixture.__module__ = __name__
    return pytest.fixture(autouse=False, scope="session")(_fixture)


@pytest.fixture(scope="session")
def xdist_postgres_isolation_level() -> PostgresXdistIsolationLevel:
    """Return the default pytest-xdist isolation level for PostgreSQL services."""
    return "database"


@pytest.fixture(autouse=False, scope="session")
def postgres_host() -> str:
    """Return the host address for PostgreSQL containers."""
    return os.environ.get("POSTGRES_HOST", "127.0.0.1")


@pytest.fixture(autouse=False, scope="session")
def postgres_password() -> str:
    """Return the default superuser password for PostgreSQL containers."""
    return "super-secret"


@pytest.fixture(autouse=False, scope="session")
def postgres_user() -> str:
    """Return the default superuser name for PostgreSQL containers."""
    return os.environ.get("POSTGRES_USER", "postgres")


@pytest.fixture(autouse=False, scope="session")
def postgres_database() -> str:
    """Return the default database name for PostgreSQL services."""
    return os.environ.get("POSTGRES_DATABASE", "pytest_databases")


@pytest.fixture(autouse=False, scope="session")
def postgres_external_host() -> str | None:
    """Return an optional pre-started external PostgreSQL hostname or IP from ``POSTGRES_EXTERNAL_HOST``."""
    value = os.environ.get("POSTGRES_EXTERNAL_HOST", "").strip()
    return value or None


postgres_external_port = _make_port_fixture(
    "postgres_external_port",
    "POSTGRES_EXTERNAL_PORT",
    "Return an optional port for a pre-started external PostgreSQL service (defaults to 5432).",
)


postgres_port = _make_port_fixture(
    "postgres_port",
    "POSTGRES_PORT",
    "Return an optional pinned host port for the default PostgreSQL container.",
)
postgres_11_port = _make_port_fixture(
    "postgres_11_port",
    "POSTGRES_11_PORT",
    "Return an optional pinned host port for PostgreSQL 11.",
)
postgres_12_port = _make_port_fixture(
    "postgres_12_port",
    "POSTGRES_12_PORT",
    "Return an optional pinned host port for PostgreSQL 12.",
)
postgres_13_port = _make_port_fixture(
    "postgres_13_port",
    "POSTGRES_13_PORT",
    "Return an optional pinned host port for PostgreSQL 13.",
)
postgres_14_port = _make_port_fixture(
    "postgres_14_port",
    "POSTGRES_14_PORT",
    "Return an optional pinned host port for PostgreSQL 14.",
)
postgres_15_port = _make_port_fixture(
    "postgres_15_port",
    "POSTGRES_15_PORT",
    "Return an optional pinned host port for PostgreSQL 15.",
)
postgres_16_port = _make_port_fixture(
    "postgres_16_port",
    "POSTGRES_16_PORT",
    "Return an optional pinned host port for PostgreSQL 16.",
)
postgres_17_port = _make_port_fixture(
    "postgres_17_port",
    "POSTGRES_17_PORT",
    "Return an optional pinned host port for PostgreSQL 17.",
)
postgres_18_port = _make_port_fixture(
    "postgres_18_port",
    "POSTGRES_18_PORT",
    "Return an optional pinned host port for PostgreSQL 18.",
)
postgres_19_port = _make_port_fixture(
    "postgres_19_port",
    "POSTGRES_19_PORT",
    "Return an optional pinned host port for PostgreSQL 19.",
)


@pytest.fixture(autouse=False, scope="session")
def postgres_external_service(
    postgres_external_host: str | None,
    postgres_external_port: int | None,
    postgres_user: str,
    postgres_password: str,
    postgres_database: str,
    xdist_postgres_isolation_level: PostgresXdistIsolationLevel,
    postgres_template_options: PostgresTemplateOptions,
    postgres_startup_timeout: int,
) -> Generator[ExternalPostgresService, None, None]:
    """Attach to a pre-started PostgreSQL service configured via ``POSTGRES_EXTERNAL_HOST``.

    Yields:
        Configured :class:`ExternalPostgresService` targeting the isolated database.
    """
    if not postgres_external_host:
        pytest.skip("Set POSTGRES_EXTERNAL_HOST or override postgres_external_host to use postgres_external_service.")
    isolate: PostgresXdistIsolationLevel = (
        "database" if xdist_postgres_isolation_level == "server" else xdist_postgres_isolation_level
    )
    with provide_external_postgres_service(
        postgres_external_host,
        postgres_external_port or 5432,
        user=postgres_user,
        password=postgres_password,
        database=postgres_database,
        xdist_postgres_isolate=isolate,
        template=postgres_template_options,
        timeout=postgres_startup_timeout,
    ) as service:
        yield service


@pytest.fixture(scope="session")
def postgres_startup_timeout() -> int:
    """Return startup readiness timeout in seconds for PostgreSQL containers."""
    return env_positive_int("POSTGRES_STARTUP_TIMEOUT", default=DEFAULT_POSTGRES_STARTUP_TIMEOUT)


@pytest.fixture(autouse=False, scope="session")
def postgres_command() -> list[str] | str | None:
    """Return an optional postmaster command override for PostgreSQL containers."""
    return env_command("POSTGRES_COMMAND")


@pytest.fixture(autouse=False, scope="session")
def postgres_shm_size() -> int | str | None:
    """Return an optional shared-memory size override for PostgreSQL containers."""
    return env_str("POSTGRES_SHM_SIZE")


@pytest.fixture(autouse=False, scope="session")
def postgres_mem_limit() -> str | None:
    """Return an optional memory limit override for PostgreSQL containers."""
    return env_str("POSTGRES_MEM_LIMIT")


@pytest.fixture(autouse=False, scope="session")
def postgres_tmpfs() -> dict[str, str] | None:
    """Return an optional tmpfs mount mapping for PostgreSQL containers."""
    return None


@pytest.fixture(autouse=False, scope="session")
def postgres_env() -> Mapping[str, str] | None:
    """Return optional extra environment variables for PostgreSQL containers."""
    return None


@pytest.fixture(autouse=False, scope="session")
def postgres_gucs() -> Mapping[str, str] | None:
    """Return optional PostgreSQL GUC parameters appended as ``-c key=value`` flags."""
    return None


@pytest.fixture(autouse=False, scope="session")
def postgres_init_sql() -> str | Path | Sequence[str | Path] | None:
    """Return optional SQL statements or ``.sql`` paths run against the provisioned PostgreSQL database."""
    return None


postgres_11_service = _make_postgres_service_fixture(
    "postgres_11_service",
    image="postgres:11",
    name="postgres-11",
    port_fixture="postgres_11_port",
    doc="Provide a PostgreSQL 11 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_12_service = _make_postgres_service_fixture(
    "postgres_12_service",
    image="postgres:12",
    name="postgres-12",
    port_fixture="postgres_12_port",
    doc="Provide a PostgreSQL 12 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_13_service = _make_postgres_service_fixture(
    "postgres_13_service",
    image="postgres:13",
    name="postgres-13",
    port_fixture="postgres_13_port",
    doc="Provide a PostgreSQL 13 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_14_service = _make_postgres_service_fixture(
    "postgres_14_service",
    image="postgres:14",
    name="postgres-14",
    port_fixture="postgres_14_port",
    doc="Provide a PostgreSQL 14 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_15_service = _make_postgres_service_fixture(
    "postgres_15_service",
    image="postgres:15",
    name="postgres-15",
    port_fixture="postgres_15_port",
    doc="Provide a PostgreSQL 15 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_16_service = _make_postgres_service_fixture(
    "postgres_16_service",
    image="postgres:16",
    name="postgres-16",
    port_fixture="postgres_16_port",
    doc="Provide a PostgreSQL 16 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_17_service = _make_postgres_service_fixture(
    "postgres_17_service",
    image="postgres:17",
    name="postgres-17",
    port_fixture="postgres_17_port",
    doc="Provide a PostgreSQL 17 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_18_service = _make_postgres_service_fixture(
    "postgres_18_service",
    image="postgres:18",
    name="postgres-18",
    port_fixture="postgres_18_port",
    doc="Provide a PostgreSQL 18 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_19_service = _make_postgres_service_fixture(
    "postgres_19_service",
    image="postgres:19",
    name="postgres-19",
    port_fixture="postgres_19_port",
    doc="Provide a PostgreSQL 19 service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)

postgres_11_connection = _make_postgres_connection_fixture(
    "postgres_11_connection",
    service_fixture="postgres_11_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 11.",
)
postgres_12_connection = _make_postgres_connection_fixture(
    "postgres_12_connection",
    service_fixture="postgres_12_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 12.",
)
postgres_13_connection = _make_postgres_connection_fixture(
    "postgres_13_connection",
    service_fixture="postgres_13_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 13.",
)
postgres_14_connection = _make_postgres_connection_fixture(
    "postgres_14_connection",
    service_fixture="postgres_14_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 14.",
)
postgres_15_connection = _make_postgres_connection_fixture(
    "postgres_15_connection",
    service_fixture="postgres_15_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 15.",
)
postgres_16_connection = _make_postgres_connection_fixture(
    "postgres_16_connection",
    service_fixture="postgres_16_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 16.",
)
postgres_17_connection = _make_postgres_connection_fixture(
    "postgres_17_connection",
    service_fixture="postgres_17_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 17.",
)
postgres_18_connection = _make_postgres_connection_fixture(
    "postgres_18_connection",
    service_fixture="postgres_18_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 18.",
)
postgres_19_connection = _make_postgres_connection_fixture(
    "postgres_19_connection",
    service_fixture="postgres_19_service",
    doc="Provide a deprecated psycopg connection to PostgreSQL 19.",
)


@pytest.fixture(autouse=False, scope="session")
def postgres_image() -> str:
    """Return the default PostgreSQL container image tag."""
    return _default_postgres_image()


@pytest.fixture(autouse=False, scope="session")
def postgres_template_name() -> str | None:
    """Return the template name prefix for ``"template"`` isolation (None means ``"pytest_databases_template"``)."""
    return None


@pytest.fixture(autouse=False, scope="session")
def postgres_template_setup() -> Callable[[PostgresService], object] | str | Path | Sequence[str | Path] | None:
    """Return the template setup: a callable receiving the staging service, or SQL statements / ``.sql`` paths."""
    return None


@pytest.fixture(autouse=False, scope="session")
def postgres_template_lock_dir() -> Path | str | None:
    """Return the directory for template lock files (None means the system temp directory)."""
    return None


@pytest.fixture(autouse=False, scope="session")
def postgres_template_fingerprint_sources() -> Sequence[str | bytes | Path]:
    """Return extra strings, bytes, files, or directories folded into the template name digest."""
    return ()


@pytest.fixture(autouse=False, scope="session")
def postgres_template_options(
    postgres_template_name: str | None,
    postgres_template_setup: Callable[[PostgresService], object] | str | Path | Sequence[str | Path] | None,
    postgres_template_lock_dir: Path | str | None,
    postgres_template_fingerprint_sources: Sequence[str | bytes | Path],
) -> PostgresTemplateOptions:
    """Combine the ``postgres_template_*`` fixtures; every PostgreSQL family service uses it."""
    return PostgresTemplateOptions(
        name=postgres_template_name,
        setup=postgres_template_setup,
        lock_dir=postgres_template_lock_dir,
        fingerprint_sources=postgres_template_fingerprint_sources,
    )


postgres_service = _make_postgres_service_fixture(
    "postgres_service",
    image_fixture="postgres_image",
    name="postgres",
    port_fixture="postgres_port",
    doc="Provide the default PostgreSQL service.",
    timeout_fixture_name="postgres_startup_timeout",
    command_fixture_name="postgres_command",
)
postgres_logical_port = _make_port_fixture(
    "postgres_logical_port",
    "POSTGRES_LOGICAL_PORT",
    "Return an optional pinned host port for the logical-replication PostgreSQL container.",
)
postgres_replication_primary_port = _make_port_fixture(
    "postgres_replication_primary_port",
    "POSTGRES_REPLICATION_PRIMARY_PORT",
    "Return an optional pinned host port for the primary container of postgres_replication_service.",
)
postgres_replication_replica_port = _make_port_fixture(
    "postgres_replication_replica_port",
    "POSTGRES_REPLICATION_REPLICA_PORT",
    "Return an optional pinned host port for the replica container of postgres_replication_service.",
)


xdist_postgres_logical_isolation_level = _make_flavor_isolation_fixture("postgres_logical", "logical PostgreSQL")
(
    postgres_logical_template_name,
    postgres_logical_template_setup,
    postgres_logical_template_lock_dir,
    postgres_logical_template_fingerprint_sources,
    postgres_logical_template_options,
) = _make_flavor_template_fixtures("postgres_logical", "logical PostgreSQL")
postgres_logical_command, postgres_logical_shm_size = _make_flavor_tuning_fixtures(
    "postgres_logical", "logical PostgreSQL"
)


@pytest.fixture(autouse=False, scope="session")
def postgres_logical_service(
    docker_service: DockerService,
    postgres_image: str,
    xdist_postgres_logical_isolation_level: PostgresXdistIsolationLevel,
    postgres_host: str,
    postgres_user: str,
    postgres_password: str,
    postgres_database: str,
    postgres_logical_port: int | None,
    postgres_logical_template_options: PostgresTemplateOptions,
    postgres_startup_timeout: int,
    postgres_logical_command: list[str] | str | None,
    postgres_logical_shm_size: int | str | None,
    postgres_mem_limit: str | None,
    postgres_tmpfs: dict[str, str] | None,
    postgres_env: Mapping[str, str] | None,
    postgres_gucs: Mapping[str, str] | None,
    postgres_init_sql: str | Path | Sequence[str | Path] | None,
) -> Generator[PostgresService, None, None]:
    """Provide a PostgreSQL service configured with ``wal_level=logical`` for CDC and replication tests.

    Yields:
        Active :class:`PostgresService` instance with logical replication enabled.
    """
    with provide_postgres_logical_service(
        docker_service,
        image=postgres_image,
        name="postgres-logical",
        host=postgres_host,
        user=postgres_user,
        password=postgres_password,
        xdist_postgres_isolate=xdist_postgres_logical_isolation_level,
        host_port=postgres_logical_port,
        timeout=postgres_startup_timeout,
        template=postgres_logical_template_options,
        database=postgres_database,
        command=postgres_logical_command,
        gucs=postgres_gucs,
        env=postgres_env,
        shm_size=postgres_logical_shm_size,
        mem_limit=postgres_mem_limit,
        tmpfs=postgres_tmpfs,
        init_sql=postgres_init_sql,
    ) as service:
        yield service


@pytest.fixture(autouse=False, scope="session")
def postgres_replication_service(
    docker_service: DockerService,
    postgres_image: str,
    xdist_postgres_isolation_level: PostgresXdistIsolationLevel,
    postgres_host: str,
    postgres_user: str,
    postgres_password: str,
    postgres_database: str,
    postgres_replication_primary_port: int | None,
    postgres_replication_replica_port: int | None,
    postgres_template_options: PostgresTemplateOptions,
    postgres_startup_timeout: int,
    postgres_shm_size: int | str | None,
    postgres_mem_limit: str | None,
    postgres_tmpfs: dict[str, str] | None,
    postgres_env: Mapping[str, str] | None,
    postgres_init_sql: str | Path | Sequence[str | Path] | None,
) -> Generator[PostgresReplicationService, None, None]:
    """Provide a primary and streaming-replica PostgreSQL service pair sharing an isolated network.

    Yields:
        Active :class:`PostgresReplicationService` instance.
    """
    with provide_postgres_replication_service(
        docker_service,
        image=postgres_image,
        name="postgres-replication",
        host=postgres_host,
        user=postgres_user,
        password=postgres_password,
        xdist_postgres_isolate=xdist_postgres_isolation_level,
        primary_host_port=postgres_replication_primary_port,
        replica_host_port=postgres_replication_replica_port,
        timeout=postgres_startup_timeout,
        template=postgres_template_options,
        database=postgres_database,
        env=postgres_env,
        shm_size=postgres_shm_size,
        mem_limit=postgres_mem_limit,
        tmpfs=postgres_tmpfs,
        init_sql=postgres_init_sql,
    ) as service:
        yield service


postgres_connection = _make_postgres_connection_fixture(
    "postgres_connection",
    service_fixture="postgres_service",
    doc="Provide a deprecated psycopg connection to the default PostgreSQL service.",
)


@pytest.fixture(autouse=False, scope="session")
def pgvector_image() -> str:
    """Return the default pgvector container image tag."""
    return "pgvector/pgvector:pg19"


pgvector_port = _make_port_fixture(
    "pgvector_port",
    "PGVECTOR_PORT",
    "Return an optional pinned host port for the default pgvector service.",
)
pgvector_13_port = _make_port_fixture(
    "pgvector_13_port",
    "PGVECTOR_13_PORT",
    "Return an optional pinned host port for pgvector PG13.",
)
pgvector_14_port = _make_port_fixture(
    "pgvector_14_port",
    "PGVECTOR_14_PORT",
    "Return an optional pinned host port for pgvector PG14.",
)
pgvector_15_port = _make_port_fixture(
    "pgvector_15_port",
    "PGVECTOR_15_PORT",
    "Return an optional pinned host port for pgvector PG15.",
)
pgvector_16_port = _make_port_fixture(
    "pgvector_16_port",
    "PGVECTOR_16_PORT",
    "Return an optional pinned host port for pgvector PG16.",
)
pgvector_17_port = _make_port_fixture(
    "pgvector_17_port",
    "PGVECTOR_17_PORT",
    "Return an optional pinned host port for pgvector PG17.",
)
pgvector_18_port = _make_port_fixture(
    "pgvector_18_port",
    "PGVECTOR_18_PORT",
    "Return an optional pinned host port for pgvector PG18.",
)
pgvector_19_port = _make_port_fixture(
    "pgvector_19_port",
    "PGVECTOR_19_PORT",
    "Return an optional pinned host port for pgvector PG19.",
)

xdist_pgvector_isolation_level = _make_flavor_isolation_fixture("pgvector", "pgvector")
(
    pgvector_template_name,
    pgvector_template_setup,
    pgvector_template_lock_dir,
    pgvector_template_fingerprint_sources,
    pgvector_template_options,
) = _make_flavor_template_fixtures("pgvector", "pgvector")


@pytest.fixture(scope="session")
def pgvector_startup_timeout(postgres_startup_timeout: int) -> int:
    """Return startup readiness timeout in seconds for pgvector containers."""
    return env_positive_int("PGVECTOR_STARTUP_TIMEOUT", default=postgres_startup_timeout)


pgvector_command, pgvector_shm_size = _make_flavor_tuning_fixtures("pgvector", "pgvector")


pgvector_service = _make_postgres_service_fixture(
    "pgvector_service",
    image_fixture="pgvector_image",
    name="pgvector",
    port_fixture="pgvector_port",
    doc="Provide the default pgvector service.",
    isolation_fixture_name="xdist_pgvector_isolation_level",
    template_options_fixture_name="pgvector_template_options",
    timeout_fixture_name="pgvector_startup_timeout",
    command_fixture_name="pgvector_command",
    shm_size_fixture_name="pgvector_shm_size",
    default_init_sql=PGVECTOR_INIT_SQL,
)
pgvector_13_service = _make_postgres_service_fixture(
    "pgvector_13_service",
    image="pgvector/pgvector:pg13",
    name="pgvector-13",
    port_fixture="pgvector_13_port",
    doc="Provide a pgvector PG13 service.",
    isolation_fixture_name="xdist_pgvector_isolation_level",
    template_options_fixture_name="pgvector_template_options",
    timeout_fixture_name="pgvector_startup_timeout",
    command_fixture_name="pgvector_command",
    shm_size_fixture_name="pgvector_shm_size",
    default_init_sql=PGVECTOR_INIT_SQL,
)
pgvector_14_service = _make_postgres_service_fixture(
    "pgvector_14_service",
    image="pgvector/pgvector:pg14",
    name="pgvector-14",
    port_fixture="pgvector_14_port",
    doc="Provide a pgvector PG14 service.",
    isolation_fixture_name="xdist_pgvector_isolation_level",
    template_options_fixture_name="pgvector_template_options",
    timeout_fixture_name="pgvector_startup_timeout",
    command_fixture_name="pgvector_command",
    shm_size_fixture_name="pgvector_shm_size",
    default_init_sql=PGVECTOR_INIT_SQL,
)
pgvector_15_service = _make_postgres_service_fixture(
    "pgvector_15_service",
    image="pgvector/pgvector:pg15",
    name="pgvector-15",
    port_fixture="pgvector_15_port",
    doc="Provide a pgvector PG15 service.",
    isolation_fixture_name="xdist_pgvector_isolation_level",
    template_options_fixture_name="pgvector_template_options",
    timeout_fixture_name="pgvector_startup_timeout",
    command_fixture_name="pgvector_command",
    shm_size_fixture_name="pgvector_shm_size",
    default_init_sql=PGVECTOR_INIT_SQL,
)
pgvector_16_service = _make_postgres_service_fixture(
    "pgvector_16_service",
    image="pgvector/pgvector:pg16",
    name="pgvector-16",
    port_fixture="pgvector_16_port",
    doc="Provide a pgvector PG16 service.",
    isolation_fixture_name="xdist_pgvector_isolation_level",
    template_options_fixture_name="pgvector_template_options",
    timeout_fixture_name="pgvector_startup_timeout",
    command_fixture_name="pgvector_command",
    shm_size_fixture_name="pgvector_shm_size",
    default_init_sql=PGVECTOR_INIT_SQL,
)
pgvector_17_service = _make_postgres_service_fixture(
    "pgvector_17_service",
    image="pgvector/pgvector:pg17",
    name="pgvector-17",
    port_fixture="pgvector_17_port",
    doc="Provide a pgvector PG17 service.",
    isolation_fixture_name="xdist_pgvector_isolation_level",
    template_options_fixture_name="pgvector_template_options",
    timeout_fixture_name="pgvector_startup_timeout",
    command_fixture_name="pgvector_command",
    shm_size_fixture_name="pgvector_shm_size",
    default_init_sql=PGVECTOR_INIT_SQL,
)
pgvector_18_service = _make_postgres_service_fixture(
    "pgvector_18_service",
    image="pgvector/pgvector:pg18",
    name="pgvector-18",
    port_fixture="pgvector_18_port",
    doc="Provide a pgvector PG18 service.",
    isolation_fixture_name="xdist_pgvector_isolation_level",
    template_options_fixture_name="pgvector_template_options",
    timeout_fixture_name="pgvector_startup_timeout",
    command_fixture_name="pgvector_command",
    shm_size_fixture_name="pgvector_shm_size",
    default_init_sql=PGVECTOR_INIT_SQL,
)
pgvector_19_service = _make_postgres_service_fixture(
    "pgvector_19_service",
    image="pgvector/pgvector:pg19",
    name="pgvector-19",
    port_fixture="pgvector_19_port",
    doc="Provide a pgvector PG19 service.",
    isolation_fixture_name="xdist_pgvector_isolation_level",
    template_options_fixture_name="pgvector_template_options",
    timeout_fixture_name="pgvector_startup_timeout",
    command_fixture_name="pgvector_command",
    shm_size_fixture_name="pgvector_shm_size",
    default_init_sql=PGVECTOR_INIT_SQL,
)

pgvector_connection = _make_postgres_connection_fixture(
    "pgvector_connection",
    service_fixture="pgvector_service",
    doc="Provide a deprecated psycopg connection to the default pgvector service.",
)
pgvector_13_connection = _make_postgres_connection_fixture(
    "pgvector_13_connection",
    service_fixture="pgvector_13_service",
    doc="Provide a deprecated psycopg connection to pgvector PG13.",
)
pgvector_14_connection = _make_postgres_connection_fixture(
    "pgvector_14_connection",
    service_fixture="pgvector_14_service",
    doc="Provide a deprecated psycopg connection to pgvector PG14.",
)
pgvector_15_connection = _make_postgres_connection_fixture(
    "pgvector_15_connection",
    service_fixture="pgvector_15_service",
    doc="Provide a deprecated psycopg connection to pgvector PG15.",
)
pgvector_16_connection = _make_postgres_connection_fixture(
    "pgvector_16_connection",
    service_fixture="pgvector_16_service",
    doc="Provide a deprecated psycopg connection to pgvector PG16.",
)
pgvector_17_connection = _make_postgres_connection_fixture(
    "pgvector_17_connection",
    service_fixture="pgvector_17_service",
    doc="Provide a deprecated psycopg connection to pgvector PG17.",
)
pgvector_18_connection = _make_postgres_connection_fixture(
    "pgvector_18_connection",
    service_fixture="pgvector_18_service",
    doc="Provide a deprecated psycopg connection to pgvector PG18.",
)
pgvector_19_connection = _make_postgres_connection_fixture(
    "pgvector_19_connection",
    service_fixture="pgvector_19_service",
    doc="Provide a deprecated psycopg connection to pgvector PG19.",
)


@pytest.fixture(autouse=False, scope="session")
def paradedb_image() -> str:
    """Return the default ParadeDB container image tag."""
    return "paradedb/paradedb:latest-pg19"


paradedb_port = _make_port_fixture(
    "paradedb_port",
    "PARADEDB_PORT",
    "Return an optional pinned host port for the default ParadeDB service.",
)
paradedb_15_port = _make_port_fixture(
    "paradedb_15_port",
    "PARADEDB_15_PORT",
    "Return an optional pinned host port for ParadeDB PG15.",
)
paradedb_16_port = _make_port_fixture(
    "paradedb_16_port",
    "PARADEDB_16_PORT",
    "Return an optional pinned host port for ParadeDB PG16.",
)
paradedb_17_port = _make_port_fixture(
    "paradedb_17_port",
    "PARADEDB_17_PORT",
    "Return an optional pinned host port for ParadeDB PG17.",
)
paradedb_18_port = _make_port_fixture(
    "paradedb_18_port",
    "PARADEDB_18_PORT",
    "Return an optional pinned host port for ParadeDB PG18.",
)
paradedb_19_port = _make_port_fixture(
    "paradedb_19_port",
    "PARADEDB_19_PORT",
    "Return an optional pinned host port for ParadeDB PG19.",
)

xdist_paradedb_isolation_level = _make_flavor_isolation_fixture("paradedb", "ParadeDB")
(
    paradedb_template_name,
    paradedb_template_setup,
    paradedb_template_lock_dir,
    paradedb_template_fingerprint_sources,
    paradedb_template_options,
) = _make_flavor_template_fixtures("paradedb", "ParadeDB")


@pytest.fixture(scope="session")
def paradedb_startup_timeout(postgres_startup_timeout: int) -> int:
    """Return startup readiness timeout in seconds for ParadeDB containers."""
    return env_positive_int("PARADEDB_STARTUP_TIMEOUT", default=postgres_startup_timeout)


paradedb_command, paradedb_shm_size = _make_flavor_tuning_fixtures("paradedb", "ParadeDB")


paradedb_service = _make_postgres_service_fixture(
    "paradedb_service",
    image_fixture="paradedb_image",
    name="paradedb",
    port_fixture="paradedb_port",
    doc="Provide the default ParadeDB service.",
    isolation_fixture_name="xdist_paradedb_isolation_level",
    template_options_fixture_name="paradedb_template_options",
    timeout_fixture_name="paradedb_startup_timeout",
    command_fixture_name="paradedb_command",
    shm_size_fixture_name="paradedb_shm_size",
)
paradedb_15_service = _make_postgres_service_fixture(
    "paradedb_15_service",
    image="paradedb/paradedb:latest-pg15",
    name="paradedb-15",
    port_fixture="paradedb_15_port",
    doc="Provide a ParadeDB PG15 service.",
    isolation_fixture_name="xdist_paradedb_isolation_level",
    template_options_fixture_name="paradedb_template_options",
    timeout_fixture_name="paradedb_startup_timeout",
    command_fixture_name="paradedb_command",
    shm_size_fixture_name="paradedb_shm_size",
)
paradedb_16_service = _make_postgres_service_fixture(
    "paradedb_16_service",
    image="paradedb/paradedb:latest-pg16",
    name="paradedb-16",
    port_fixture="paradedb_16_port",
    doc="Provide a ParadeDB PG16 service.",
    isolation_fixture_name="xdist_paradedb_isolation_level",
    template_options_fixture_name="paradedb_template_options",
    timeout_fixture_name="paradedb_startup_timeout",
    command_fixture_name="paradedb_command",
    shm_size_fixture_name="paradedb_shm_size",
)
paradedb_17_service = _make_postgres_service_fixture(
    "paradedb_17_service",
    image="paradedb/paradedb:latest-pg17",
    name="paradedb-17",
    port_fixture="paradedb_17_port",
    doc="Provide a ParadeDB PG17 service.",
    isolation_fixture_name="xdist_paradedb_isolation_level",
    template_options_fixture_name="paradedb_template_options",
    timeout_fixture_name="paradedb_startup_timeout",
    command_fixture_name="paradedb_command",
    shm_size_fixture_name="paradedb_shm_size",
)
paradedb_18_service = _make_postgres_service_fixture(
    "paradedb_18_service",
    image="paradedb/paradedb:latest-pg18",
    name="paradedb-18",
    port_fixture="paradedb_18_port",
    doc="Provide a ParadeDB PG18 service.",
    isolation_fixture_name="xdist_paradedb_isolation_level",
    template_options_fixture_name="paradedb_template_options",
    timeout_fixture_name="paradedb_startup_timeout",
    command_fixture_name="paradedb_command",
    shm_size_fixture_name="paradedb_shm_size",
)
paradedb_19_service = _make_postgres_service_fixture(
    "paradedb_19_service",
    image="paradedb/paradedb:latest-pg19",
    name="paradedb-19",
    port_fixture="paradedb_19_port",
    doc="Provide a ParadeDB PG19 service.",
    isolation_fixture_name="xdist_paradedb_isolation_level",
    template_options_fixture_name="paradedb_template_options",
    timeout_fixture_name="paradedb_startup_timeout",
    command_fixture_name="paradedb_command",
    shm_size_fixture_name="paradedb_shm_size",
)

paradedb_connection = _make_postgres_connection_fixture(
    "paradedb_connection",
    service_fixture="paradedb_service",
    doc="Provide a deprecated psycopg connection to the default ParadeDB service.",
)
paradedb_15_connection = _make_postgres_connection_fixture(
    "paradedb_15_connection",
    service_fixture="paradedb_15_service",
    doc="Provide a deprecated psycopg connection to ParadeDB PG15.",
)
paradedb_16_connection = _make_postgres_connection_fixture(
    "paradedb_16_connection",
    service_fixture="paradedb_16_service",
    doc="Provide a deprecated psycopg connection to ParadeDB PG16.",
)
paradedb_17_connection = _make_postgres_connection_fixture(
    "paradedb_17_connection",
    service_fixture="paradedb_17_service",
    doc="Provide a deprecated psycopg connection to ParadeDB PG17.",
)
paradedb_18_connection = _make_postgres_connection_fixture(
    "paradedb_18_connection",
    service_fixture="paradedb_18_service",
    doc="Provide a deprecated psycopg connection to ParadeDB PG18.",
)
paradedb_19_connection = _make_postgres_connection_fixture(
    "paradedb_19_connection",
    service_fixture="paradedb_19_service",
    doc="Provide a deprecated psycopg connection to ParadeDB PG19.",
)


@pytest.fixture(autouse=False, scope="session")
def alloydb_omni_image() -> str:
    """Return the default AlloyDB Omni container image tag on Google Container Registry."""
    return "gcr.io/alloydb-omni/alloydbomni:18"


alloydb_omni_port = _make_port_fixture(
    "alloydb_omni_port",
    "ALLOYDB_OMNI_PORT",
    "Return an optional pinned host port for the default AlloyDB Omni service.",
)
alloydb_omni_15_port = _make_port_fixture(
    "alloydb_omni_15_port",
    "ALLOYDB_OMNI_15_PORT",
    "Return an optional pinned host port for AlloyDB Omni 15.",
)
alloydb_omni_16_port = _make_port_fixture(
    "alloydb_omni_16_port",
    "ALLOYDB_OMNI_16_PORT",
    "Return an optional pinned host port for AlloyDB Omni 16.",
)
alloydb_omni_17_port = _make_port_fixture(
    "alloydb_omni_17_port",
    "ALLOYDB_OMNI_17_PORT",
    "Return an optional pinned host port for AlloyDB Omni 17.",
)
alloydb_omni_18_port = _make_port_fixture(
    "alloydb_omni_18_port",
    "ALLOYDB_OMNI_18_PORT",
    "Return an optional pinned host port for AlloyDB Omni 18.",
)


xdist_alloydb_omni_isolation_level = _make_flavor_isolation_fixture("alloydb_omni", "AlloyDB Omni")
(
    alloydb_omni_template_name,
    alloydb_omni_template_setup,
    alloydb_omni_template_lock_dir,
    alloydb_omni_template_fingerprint_sources,
    alloydb_omni_template_options,
) = _make_flavor_template_fixtures("alloydb_omni", "AlloyDB Omni")


@pytest.fixture(scope="session")
def alloydb_omni_startup_timeout() -> int:
    """Return startup readiness timeout in seconds for AlloyDB Omni containers."""
    return env_positive_int("ALLOYDB_OMNI_STARTUP_TIMEOUT", default=DEFAULT_ALLOYDB_OMNI_STARTUP_TIMEOUT)


@pytest.fixture(scope="session")
def alloydb_omni_shm_size() -> str | None:
    """Return shared-memory size for AlloyDB Omni containers."""
    return os.getenv("ALLOYDB_OMNI_SHM_SIZE", DEFAULT_ALLOYDB_OMNI_SHM_SIZE) or None


@pytest.fixture(scope="session")
def alloydb_omni_command(alloydb_omni_image: str) -> list[str] | str | None:
    """Return postmaster command for ``alloydb_omni_service``, omitting ``pg_textsearch`` for 15/16 tags."""
    override = os.getenv("ALLOYDB_OMNI_COMMAND")
    if override is not None:
        return shlex.split(override) or None
    return build_alloydb_omni_command(include_textsearch=not _is_legacy_alloydb_omni_image(alloydb_omni_image))


@pytest.fixture(scope="session")
def alloydb_omni_legacy_command() -> list[str] | str | None:
    """Return postmaster command for AlloyDB Omni 15 and 16 containers without ``pg_textsearch``."""
    override = os.getenv("ALLOYDB_OMNI_LEGACY_COMMAND")
    if override is None:
        override = os.getenv("ALLOYDB_OMNI_COMMAND")
    if override is not None:
        return shlex.split(override) or None
    return build_alloydb_omni_command(include_textsearch=False)


alloydb_omni_service = _make_postgres_service_fixture(
    "alloydb_omni_service",
    image_fixture="alloydb_omni_image",
    name="alloydb-omni",
    port_fixture="alloydb_omni_port",
    doc="Provide the default AlloyDB Omni service.",
    isolation_fixture_name="xdist_alloydb_omni_isolation_level",
    template_options_fixture_name="alloydb_omni_template_options",
    timeout_fixture_name="alloydb_omni_startup_timeout",
    command_fixture_name="alloydb_omni_command",
    shm_size_fixture_name="alloydb_omni_shm_size",
    default_init_sql=ALLOYDB_OMNI_INIT_SQL,
)
alloydb_omni_15_service = _make_postgres_service_fixture(
    "alloydb_omni_15_service",
    image="gcr.io/alloydb-omni/alloydbomni:15",
    name="alloydb-omni-15",
    port_fixture="alloydb_omni_15_port",
    doc="Provide an AlloyDB Omni 15 service.",
    isolation_fixture_name="xdist_alloydb_omni_isolation_level",
    template_options_fixture_name="alloydb_omni_template_options",
    timeout_fixture_name="alloydb_omni_startup_timeout",
    command_fixture_name="alloydb_omni_legacy_command",
    shm_size_fixture_name="alloydb_omni_shm_size",
    default_init_sql=ALLOYDB_OMNI_INIT_SQL,
)
alloydb_omni_16_service = _make_postgres_service_fixture(
    "alloydb_omni_16_service",
    image="gcr.io/alloydb-omni/alloydbomni:16",
    name="alloydb-omni-16",
    port_fixture="alloydb_omni_16_port",
    doc="Provide an AlloyDB Omni 16 service.",
    isolation_fixture_name="xdist_alloydb_omni_isolation_level",
    template_options_fixture_name="alloydb_omni_template_options",
    timeout_fixture_name="alloydb_omni_startup_timeout",
    command_fixture_name="alloydb_omni_legacy_command",
    shm_size_fixture_name="alloydb_omni_shm_size",
    default_init_sql=ALLOYDB_OMNI_INIT_SQL,
)
alloydb_omni_17_service = _make_postgres_service_fixture(
    "alloydb_omni_17_service",
    image="gcr.io/alloydb-omni/alloydbomni:17",
    name="alloydb-omni-17",
    port_fixture="alloydb_omni_17_port",
    doc="Provide an AlloyDB Omni 17 service.",
    isolation_fixture_name="xdist_alloydb_omni_isolation_level",
    template_options_fixture_name="alloydb_omni_template_options",
    timeout_fixture_name="alloydb_omni_startup_timeout",
    command_fixture_name="_alloydb_omni_modern_command",
    shm_size_fixture_name="alloydb_omni_shm_size",
    default_init_sql=ALLOYDB_OMNI_INIT_SQL,
)
alloydb_omni_18_service = _make_postgres_service_fixture(
    "alloydb_omni_18_service",
    image="gcr.io/alloydb-omni/alloydbomni:18",
    name="alloydb-omni-18",
    port_fixture="alloydb_omni_18_port",
    doc="Provide an AlloyDB Omni 18 service.",
    isolation_fixture_name="xdist_alloydb_omni_isolation_level",
    template_options_fixture_name="alloydb_omni_template_options",
    timeout_fixture_name="alloydb_omni_startup_timeout",
    command_fixture_name="_alloydb_omni_modern_command",
    shm_size_fixture_name="alloydb_omni_shm_size",
    default_init_sql=ALLOYDB_OMNI_INIT_SQL,
)

alloydb_omni_connection = _make_postgres_connection_fixture(
    "alloydb_omni_connection",
    service_fixture="alloydb_omni_service",
    doc="Provide a deprecated psycopg connection to the default AlloyDB Omni service.",
)
alloydb_omni_15_connection = _make_postgres_connection_fixture(
    "alloydb_omni_15_connection",
    service_fixture="alloydb_omni_15_service",
    doc="Provide a deprecated psycopg connection to AlloyDB Omni 15.",
)
alloydb_omni_16_connection = _make_postgres_connection_fixture(
    "alloydb_omni_16_connection",
    service_fixture="alloydb_omni_16_service",
    doc="Provide a deprecated psycopg connection to AlloyDB Omni 16.",
)
alloydb_omni_17_connection = _make_postgres_connection_fixture(
    "alloydb_omni_17_connection",
    service_fixture="alloydb_omni_17_service",
    doc="Provide a deprecated psycopg connection to AlloyDB Omni 17.",
)
alloydb_omni_18_connection = _make_postgres_connection_fixture(
    "alloydb_omni_18_connection",
    service_fixture="alloydb_omni_18_service",
    doc="Provide a deprecated psycopg connection to AlloyDB Omni 18.",
)


@pytest.fixture(scope="session")
def _alloydb_omni_modern_command(request: pytest.FixtureRequest) -> list[str] | str | None:
    """Return postmaster command for AlloyDB Omni 17 and 18, honoring external ``alloydb_omni_command`` overrides."""
    if has_external_fixture_override(request, "alloydb_omni_command"):
        return cast("list[str] | str | None", request.getfixturevalue("alloydb_omni_command"))
    override = os.getenv("ALLOYDB_OMNI_COMMAND")
    if override is not None:
        return shlex.split(override) or None
    return build_alloydb_omni_command(include_textsearch=True)


@dataclasses.dataclass(frozen=True)
class _DefaultPostgresSessionOptions:
    """Resolved fixture and environment options for :func:`provide_default_postgres_session`."""

    external_host: str | None
    external_port: int | None
    isolate: PostgresXdistIsolationLevel
    user: str
    password: str
    database: str
    timeout: int
    template: PostgresTemplateOptions | None
    host: str
    host_port: int | None
    image: str
    command: list[str] | str | None
    env: Mapping[str, str] | None = None
    shm_size: int | str | None = None
    mem_limit: str | None = None
    tmpfs: dict[str, str] | None = None
    gucs: Mapping[str, str] | None = None


def _is_legacy_alloydb_omni_image(image: str) -> bool:
    """Return whether ``image`` names an AlloyDB Omni 15 or 16 tag lacking ``pg_textsearch``."""
    without_digest = image.split("@", 1)[0]
    last_segment = without_digest.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        return False
    tag = last_segment.split(":", 1)[1]
    return tag in {"15", "16"} or tag.startswith(("15.", "15-", "16.", "16-"))


def _resolve_optional_postgres_template(request: pytest.FixtureRequest) -> PostgresTemplateOptions | None:
    """Build ``PostgresTemplateOptions`` when user template fixtures are registered in the active session."""
    if is_fixture_registered(request, "postgres_template_options"):
        return request.getfixturevalue("postgres_template_options")
    has_override = any(
        is_fixture_registered(request, fixture_name)
        for fixture_name in (
            "postgres_template_setup",
            "postgres_template_name",
            "postgres_template_fingerprint_sources",
            "postgres_template_lock_dir",
            "embedded_postgres_template_setup",
            "embedded_postgres_template_name",
            "embedded_postgres_template_fingerprint_sources",
            "embedded_postgres_template_lock_dir",
        )
    )
    if not has_override:
        return None
    embedded_pg_module = importlib.import_module("pytest_databases.embedded.postgres")
    resolved = embedded_pg_module.resolve_postgres_template_fields(request, prefer_embedded=False)
    if resolved is None:
        return None
    name, setup, fingerprint_sources, lock_dir = resolved
    return PostgresTemplateOptions(
        name=name,
        setup=setup,
        lock_dir=lock_dir,
        fingerprint_sources=fingerprint_sources,
    )


def _resolve_registered_fixture(
    request: pytest.FixtureRequest,
    fixture_name: str,
    default_fn: Callable[[], Any] | None = None,
) -> Any:
    """Return ``fixture_name`` value when registered for ``request``, else call ``default_fn`` (or return ``None``)."""
    matched = first_registered_fixture(request, (fixture_name,))
    if matched is not None:
        return request.getfixturevalue(matched)
    return default_fn() if default_fn is not None else None


def _resolve_default_postgres_session_options(request: pytest.FixtureRequest) -> _DefaultPostgresSessionOptions:
    """Resolve session fallback options from registered fixtures or ``POSTGRES_*`` environment defaults."""
    external_host: str | None = _resolve_registered_fixture(
        request,
        "postgres_external_host",
        lambda: env_str("POSTGRES_EXTERNAL_HOST"),
    )
    isolate: PostgresXdistIsolationLevel = _resolve_registered_fixture(
        request,
        "xdist_postgres_isolation_level",
        lambda: "database",
    )
    user: str = _resolve_registered_fixture(
        request,
        "postgres_user",
        lambda: os.environ.get("POSTGRES_USER", "postgres"),
    )
    password: str = _resolve_registered_fixture(request, "postgres_password", lambda: "super-secret")
    database: str = _resolve_registered_fixture(
        request,
        "postgres_database",
        lambda: os.environ.get("POSTGRES_DATABASE", "pytest_databases"),
    )
    timeout: int = _resolve_registered_fixture(
        request,
        "postgres_startup_timeout",
        lambda: env_positive_int("POSTGRES_STARTUP_TIMEOUT", default=DEFAULT_POSTGRES_STARTUP_TIMEOUT),
    )
    template = _resolve_optional_postgres_template(request)
    if external_host:
        return _DefaultPostgresSessionOptions(
            external_host=external_host,
            external_port=_resolve_registered_fixture(
                request,
                "postgres_external_port",
                lambda: env_port("POSTGRES_EXTERNAL_PORT"),
            ),
            isolate="database" if isolate == "server" else isolate,
            user=user,
            password=password,
            database=database,
            timeout=timeout,
            template=template,
            host="127.0.0.1",
            host_port=None,
            image="",
            command=None,
        )
    return _DefaultPostgresSessionOptions(
        external_host=None,
        external_port=None,
        isolate=isolate,
        user=user,
        password=password,
        database=database,
        timeout=timeout,
        template=template,
        host=_resolve_registered_fixture(
            request,
            "postgres_host",
            lambda: os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        ),
        host_port=_resolve_registered_fixture(request, "postgres_port", lambda: env_port("POSTGRES_PORT")),
        image=_resolve_registered_fixture(request, "postgres_image", _default_postgres_image),
        command=_resolve_registered_fixture(
            request,
            "postgres_command",
            lambda: env_command("POSTGRES_COMMAND"),
        ),
        env=_resolve_registered_fixture(request, "postgres_env"),
        shm_size=_resolve_registered_fixture(request, "postgres_shm_size", lambda: env_str("POSTGRES_SHM_SIZE")),
        mem_limit=_resolve_registered_fixture(request, "postgres_mem_limit", lambda: env_str("POSTGRES_MEM_LIMIT")),
        tmpfs=_resolve_registered_fixture(request, "postgres_tmpfs"),
        gucs=_resolve_registered_fixture(request, "postgres_gucs"),
    )


def _default_postgres_image() -> str:
    """Resolve the default PostgreSQL image tag from ``POSTGRES_IMAGE`` or ``POSTGRES_VERSION``."""
    explicit = os.environ.get("POSTGRES_IMAGE", "").strip()
    if explicit:
        return explicit
    version = os.environ.get("POSTGRES_VERSION", "").strip()
    if version:
        return f"postgres:{version}"
    return "postgres:19"


@contextlib.contextmanager
def _provide_postgres_container(
    docker_service: DockerService,
    image: str,
    name: str,
    host: str,
    user: str,
    password: str,
    xdist_postgres_isolate: PostgresXdistIsolationLevel,
    host_port: int | None = None,
    timeout: int = 60,
    pause: float = 0.5,
    template: PostgresTemplateOptions | None = None,
    *,
    database: str = "pytest_databases",
    command: str | list[str] | None = None,
    gucs: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    shm_size: int | str | None = None,
    mem_limit: str | None = None,
    volumes: dict[str, dict[str, str]] | list[str] | None = None,
    tmpfs: dict[str, str] | None = None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
    network: str | None = None,
    network_aliases: Sequence[str] | None = None,
    readiness_sql: str = "SELECT 1",
    expected_readiness: bytes = b"1",
) -> Generator[PostgresService, None, None]:
    """Start, verify, provision, and yield a PostgreSQL-compatible container service.

    Yields:
        Active :class:`PostgresService` instance.
    """
    effective_command = build_postgres_command(gucs, base_command=command)
    resolved_name, db_name, container_env, effective_user, effective_password = _prepare_postgres_container_config(
        name=name, database=database, user=user, password=password, isolate=xdist_postgres_isolate, extra_env=env
    )
    worker_num = get_xdist_worker_num()
    check = _build_postgres_readiness_check(
        effective_user,
        effective_password,
        readiness_sql,
        expected_readiness,
        timeout=timeout,
    )
    with docker_service.run(
        image=image,
        check=check,
        container_host=host,
        container_port=5432,
        name=resolved_name,
        command=effective_command,
        env=container_env,
        timeout=timeout,
        pause=pause,
        transient=xdist_postgres_isolate == "server",
        host_port=host_port,
        shm_size=shm_size,
        mem_limit=mem_limit,
        volumes=volumes,
        tmpfs=tmpfs,
        network=network,
        network_aliases=network_aliases,
    ) as service:
        pg_service, teardown_ctx = _provision_and_build_postgres_service(
            service,
            user=effective_user,
            password=effective_password,
            db_name=db_name,
            isolate=xdist_postgres_isolate,
            template=template,
            init_sql=init_sql,
            lock_dir=docker_service.temp_dir,
        )
        try:
            yield pg_service
        finally:
            if xdist_postgres_isolate == "template" and worker_num is not None and teardown_ctx is not None:
                _teardown_template_worker_database(teardown_ctx, db_name=db_name)


def _prepare_postgres_container_config(
    *,
    name: str,
    database: str,
    user: str,
    password: str,
    isolate: PostgresXdistIsolationLevel,
    extra_env: Mapping[str, str] | None,
) -> tuple[str, str, dict[str, str], str, str]:
    """Validate PostgreSQL credentials/identifiers and compute container targets and environment."""
    if not user:
        msg = "PostgreSQL user must be non-empty."
        raise ValueError(msg)
    base_db = validate_identifier(database)
    resolved_name, db_name = _resolve_postgres_targets(name, base_db, isolate)
    container_env = _build_postgres_env(user=user, password=password, database=base_db, extra_env=extra_env)
    effective_user = container_env.get("POSTGRES_USER", user)
    if not effective_user:
        msg = "PostgreSQL user must be non-empty."
        raise ValueError(msg)
    effective_password = container_env.get("POSTGRES_PASSWORD", "")
    return resolved_name, db_name, container_env, effective_user, effective_password


def _build_postgres_readiness_check(
    user: str,
    password: str,
    readiness_sql: str,
    expected_readiness: bytes,
    *,
    timeout: float = 60.0,
) -> Callable[[ServiceContainer], bool]:
    """Build the PostgreSQL readiness predicate prechecking host TCP port before ``psql``."""

    def check(_service: ServiceContainer) -> bool:
        if not tcp_port_open(_service.host, _service.port, timeout=min(2.0, float(timeout))):
            return False
        exit_code, output = exec_psql(
            _service.container,
            user=user,
            password=password,
            database="postgres",
            sql=readiness_sql,
            tuples_only=True,
            timeout=min(5.0, float(timeout)),
        )
        return exit_code == 0 and _last_output_line(output) == expected_readiness

    return check


def _initialize_postgres_container_database(
    service: ServiceContainer,
    *,
    user: str,
    password: str,
    db_name: str,
    isolate: PostgresXdistIsolationLevel,
    template: PostgresTemplateOptions | None,
    init_sql: str | Path | Sequence[str | Path] | None,
    lock_dir: Path | str | None = None,
) -> PostgresService:
    """Provision the container database, apply one-time ``init_sql``, and return a :class:`PostgresService`."""
    pg_service, _ = _provision_and_build_postgres_service(
        service,
        user=user,
        password=password,
        db_name=db_name,
        isolate=isolate,
        template=template,
        init_sql=init_sql,
        lock_dir=lock_dir,
    )
    return pg_service


def _provision_and_build_postgres_service(
    service: ServiceContainer,
    *,
    user: str,
    password: str,
    db_name: str,
    isolate: PostgresXdistIsolationLevel,
    template: PostgresTemplateOptions | None,
    init_sql: str | Path | Sequence[str | Path] | None,
    lock_dir: Path | str | None,
) -> tuple[
    PostgresService, tuple[PostgresService | ExternalPostgresService, str, Path | str | None, str, float] | None
]:
    """Provision ``db_name``, run one-time ``init_sql``, and return the service plus optional teardown context."""
    teardown_ctx = _provision_container_database(
        service,
        user=user,
        password=password,
        db_name=db_name,
        isolate=isolate,
        template=template,
        init_sql=init_sql,
        lock_dir=lock_dir,
    )
    if isolate != "template":
        _apply_container_init_sql(
            service.container,
            user=user,
            password=password,
            db_name=db_name,
            init_sql=init_sql,
            lock_dir=lock_dir,
        )
    pg_service = PostgresService(
        host=service.host,
        port=service.port,
        container=service.container,
        container_port=service.container_port,
        database=db_name,
        user=user,
        password=password,
    )
    return pg_service, teardown_ctx


def _resolve_postgres_targets(
    name: str,
    base_db: str,
    isolate: PostgresXdistIsolationLevel,
) -> tuple[str, str]:
    """Resolve the container logical name and isolated database name for the active xdist worker."""
    worker_num = get_xdist_worker_num()
    if worker_num is None:
        return name, base_db
    suffix = f"_{worker_num}"
    if isolate == "server":
        return f"{name}{suffix}", base_db
    return name, validate_identifier(f"{base_db}{suffix}")


def _build_postgres_env(
    *,
    user: str,
    password: str,
    database: str,
    extra_env: Mapping[str, str] | None,
) -> dict[str, str]:
    """Compose container environment variables for PostgreSQL-compatible images."""
    container_env: dict[str, str] = {
        "POSTGRES_USER": user,
        "POSTGRES_DB": database,
    }
    trust_auth = bool(extra_env and extra_env.get("POSTGRES_HOST_AUTH_METHOD") == "trust")
    if password or not trust_auth:
        container_env["POSTGRES_PASSWORD"] = password
    if extra_env:
        container_env.update(extra_env)
    return container_env


def _template_ops_lock_path(
    lock_dir: Path | str | None,
    *,
    scope: str,
    template_name: str,
) -> Path:
    """Return the cross-worker file lock path for PostgreSQL template clone and teardown operations."""
    base_dir = Path(lock_dir) if isinstance(lock_dir, (str, Path)) else Path(tempfile.gettempdir())
    base_dir.mkdir(parents=True, exist_ok=True)
    return base_dir / f"pytest-databases-pg-tpl-ops-{simple_string_hash(f'{scope}:{template_name}')}.lock"


def _clone_from_template_locked(
    admin: PostgresService | ExternalPostgresService,
    *,
    template_name: str,
    db_name: str,
    lock_dir: Path | str | None,
    scope: str,
    lock_timeout: float,
) -> None:
    """Serialize template cloning across xdist workers and retry transient template contention."""
    lock_path = _template_ops_lock_path(lock_dir, scope=scope, template_name=template_name)
    with filelock.FileLock(str(lock_path), timeout=lock_timeout):
        for attempt in range(_TEMPLATE_CLONE_ATTEMPTS):
            try:
                admin.create_worker_database_from_template(template_name, db_name)
            except RuntimeError as exc:
                message = str(exc).lower()
                if attempt + 1 >= _TEMPLATE_CLONE_ATTEMPTS or not any(
                    marker in message for marker in _TEMPLATE_CONTENTION_MARKERS
                ):
                    raise
                time.sleep(0.2 * (attempt + 1))
            else:
                return


def _teardown_template_worker_database(
    teardown_ctx: tuple[PostgresService | ExternalPostgresService, str, Path | str | None, str, float],
    *,
    db_name: str,
) -> None:
    """Drop an xdist worker's template-cloned database under the template ops lock."""
    admin, template_name, effective_lock_dir, scope, lock_timeout = teardown_ctx
    lock_path = _template_ops_lock_path(effective_lock_dir, scope=scope, template_name=template_name)
    with (
        contextlib.suppress(RuntimeError, APIError, filelock.Timeout),
        filelock.FileLock(str(lock_path), timeout=min(30.0, lock_timeout)),
    ):
        admin.drop_database_force(db_name)


def _provision_template_database(
    admin: PostgresService | ExternalPostgresService,
    *,
    db_name: str,
    template: PostgresTemplateOptions | None,
    init_sql: str | Path | Sequence[str | Path] | None,
    lock_dir: Path | str | None,
) -> tuple[PostgresService | ExternalPostgresService, str, Path | str | None, str, float]:
    """Ensure template exists and clone ``db_name`` under the template ops lock."""
    options = template or PostgresTemplateOptions()
    effective_lock_dir = options.lock_dir or (lock_dir if isinstance(lock_dir, (str, Path)) else None)
    setup_fn, setup_sql = split_template_setup(options.setup)
    template_name = admin.ensure_template(
        options.name or DEFAULT_TEMPLATE_NAME,
        setup_fn=setup_fn,
        setup_sql=setup_sql,
        init_sql=init_sql,
        fingerprint_sources=options.fingerprint_sources,
        lock_dir=effective_lock_dir,
        lock_timeout=options.lock_timeout,
    )
    scope = f"{admin.host}_{admin.port}"
    _clone_from_template_locked(
        admin,
        template_name=template_name,
        db_name=db_name,
        lock_dir=effective_lock_dir,
        scope=scope,
        lock_timeout=options.lock_timeout,
    )
    return (admin, template_name, effective_lock_dir, scope, options.lock_timeout)


def _provision_container_database(
    service: ServiceContainer,
    *,
    user: str,
    password: str,
    db_name: str,
    isolate: PostgresXdistIsolationLevel,
    template: PostgresTemplateOptions | None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
    lock_dir: Path | str | None = None,
) -> tuple[PostgresService | ExternalPostgresService, str, Path | str | None, str, float] | None:
    """Create or clone ``db_name`` inside a started PostgreSQL container."""
    if isolate != "template":
        create_worker_database(service.container, user=user, password=password, db_name=db_name)
        return None
    admin = PostgresService(
        host=service.host,
        port=service.port,
        container=service.container,
        container_port=service.container_port,
        database="postgres",
        user=user,
        password=password,
    )
    return _provision_template_database(
        admin,
        db_name=db_name,
        template=template,
        init_sql=init_sql,
        lock_dir=lock_dir,
    )


def _apply_container_init_sql(
    container: Container,
    *,
    user: str,
    password: str,
    db_name: str,
    init_sql: str | Path | Sequence[str | Path] | None,
    lock_dir: Path | str | None = None,
) -> None:
    """Execute ``init_sql`` statements once per ``(container, db_name)`` via ``psql``."""
    run_container_init_scripts(
        container,
        f"postgres:{db_name}",
        init_sql,
        lambda statement: exec_psql(
            container,
            user=user,
            password=password,
            database=db_name,
            sql=statement,
        ),
        error_prefix=f"PostgreSQL init_sql failed on database {db_name!r}",
        fingerprint_fn=lambda stmts: compute_fingerprint(*(stmt.encode("utf-8") for stmt in stmts)),
        lock_dir=lock_dir,
    )


def _wait_for_external_postgres(
    host: str,
    port: int,
    *,
    user: str,
    password: str,
    database: str,
    timeout: float,
    pause: float,
) -> None:
    """Poll an external PostgreSQL endpoint over the v3 wire protocol until ``SELECT 1`` succeeds."""
    deadline = time.monotonic() + timeout
    last_detail = "endpoint did not accept TCP connections"
    while True:
        if tcp_port_open(host, port, timeout=min(2.0, timeout)):
            exit_code, output = run_simple_query(
                host,
                port,
                user=user,
                database=database,
                sql="SELECT 1",
                password=password,
                timeout=min(5.0, timeout),
            )
            if exit_code == 0 and output.strip() == b"1":
                return
            last_detail = output.decode(errors="replace").strip() or f"exit code {exit_code}"
        if time.monotonic() >= deadline:
            msg = f"External PostgreSQL endpoint {host}:{port} was not ready within {timeout}s: {last_detail}"
            raise TimeoutError(msg)
        time.sleep(pause)


def _provision_external_database(
    admin: ExternalPostgresService,
    *,
    db_name: str,
    isolate: PostgresXdistIsolationLevel,
    template: PostgresTemplateOptions | None,
    lock_dir: Path | str | None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
) -> tuple[PostgresService | ExternalPostgresService, str, Path | str | None, str, float] | None:
    """Create or template-clone ``db_name`` on an external PostgreSQL endpoint."""
    if isolate == "template":
        return _provision_template_database(
            admin,
            db_name=db_name,
            template=template,
            init_sql=init_sql,
            lock_dir=lock_dir,
        )

    endpoint_scope = f"extpg:{admin.host}:{admin.port}:{db_name}"
    lock_key = simple_string_hash(endpoint_scope)
    with container_file_lock(
        endpoint_scope,
        f"pytest-databases-extpg-{lock_key}.lock",
        lock_dir=lock_dir if lock_dir is not None else tempfile.gettempdir(),
        timeout=120.0,
    ):
        exists_code, exists_out = admin.exec_sql(f"SELECT 1 FROM pg_database WHERE datname = '{db_name}';")
        if exists_code != 0 or exists_out.strip() != b"1":
            create_code, create_out = admin.exec_sql(f'CREATE DATABASE "{db_name}";')
            if create_code != 0 and b"already exists" not in create_out:
                detail = create_out.decode(errors="replace").strip()
                msg = f"External PostgreSQL CREATE DATABASE {db_name!r} failed: {detail}"
                raise RuntimeError(msg)
    verify_code, verify_out = admin.exec_sql("SELECT 1", database=db_name)
    if verify_code != 0 or verify_out.strip() != b"1":
        detail = verify_out.decode(errors="replace").strip()
        msg = f"Verification SELECT against external database {db_name!r} failed: {detail}"
        raise RuntimeError(msg)
    return None


def _apply_external_init_sql(
    target: ExternalPostgresService,
    *,
    admin: ExternalPostgresService,
    init_sql: str | Path | Sequence[str | Path] | None,
    lock_dir: Path | str | None,
) -> None:
    """Execute ``init_sql`` once per ``(cluster_identity, database, digest)`` on an external endpoint."""
    statements = read_init_scripts(init_sql)
    if not statements:
        return
    fingerprint = compute_fingerprint(*(stmt.encode("utf-8") for stmt in statements))
    sys_code, sys_out = admin.exec_sql("SELECT system_identifier FROM pg_control_system();")
    sys_id = sys_out.decode(errors="replace").strip() if sys_code == 0 else ""

    def _run() -> None:
        for statement in statements:
            exit_code, output = target.exec_sql(statement)
            if exit_code != 0:
                detail = output.decode(errors="replace").strip()
                msg = f"External PostgreSQL init_sql failed on {target.database!r}: {detail}"
                raise RuntimeError(msg)

    if sys_id:
        endpoint_id = f"extpg:{target.host}:{target.port}:{sys_id}"
        run_container_init_once(endpoint_id, f"postgres:{target.database}", fingerprint, _run, lock_dir=lock_dir)
        return
    endpoint_scope = f"extpg:{target.host}:{target.port}:{target.database}:{fingerprint}"
    key = simple_string_hash(endpoint_scope)
    with container_file_lock(
        endpoint_scope,
        f"pytest-databases-extpg-init-{key}.lock",
        lock_dir=lock_dir if lock_dir is not None else tempfile.gettempdir(),
        timeout=180.0,
    ):
        _run()


def _last_output_line(output: bytes) -> bytes:
    """Return the final stripped non-empty line from subprocess or container output."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else b""


@dataclasses.dataclass(frozen=True)
class _PostgresReplicationTargets:
    """Resolved network, container names, DNS aliases, database name, and ports for streaming replication."""

    network: str
    primary_name: str
    replica_name: str
    primary_alias: str
    replica_alias: str
    db_name: str
    transient: bool
    primary_host_port: int | None
    replica_host_port: int | None


def _validate_positive_finite(value: object, name: str) -> float:
    """Validate that ``value`` is a positive finite non-bool number and return it as ``float``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        msg = f"{name} must be a positive finite number."
        raise ValueError(msg)
    return float(value)


def _sanitize_network_alias(name: str) -> str:
    """Normalize ``name`` into an RFC-1123 container network DNS alias."""
    normalized = _NETWORK_ALIAS_UNSAFE.sub("-", name.strip().lower()).strip("-")
    normalized = normalized[:63].rstrip("-")
    if not normalized:
        msg = f"Invalid network alias derived from {name!r}"
        raise ValueError(msg)
    return normalized


def _resolve_replication_targets(
    *,
    name: str,
    base_db: str,
    isolate: PostgresXdistIsolationLevel,
    primary_host_port: int | None,
    replica_host_port: int | None,
) -> _PostgresReplicationTargets:
    """Resolve network, container names, DNS aliases, database name, and host ports for xdist isolation."""
    worker_num = get_xdist_worker_num()
    resolved_network, db_name = _resolve_postgres_targets(name, base_db, isolate)
    _sanitize_network_alias(resolved_network)
    transient = isolate == "server"
    if transient and worker_num is not None:
        primary_name = f"{name}-primary_{worker_num}"
        replica_name = f"{name}-replica_{worker_num}"
        effective_primary_port = None
        effective_replica_port = None
    else:
        primary_name = f"{name}-primary"
        replica_name = f"{name}-replica"
        effective_primary_port = primary_host_port
        effective_replica_port = replica_host_port
    return _PostgresReplicationTargets(
        network=resolved_network,
        primary_name=primary_name,
        replica_name=replica_name,
        primary_alias=_sanitize_network_alias(primary_name),
        replica_alias=_sanitize_network_alias(replica_name),
        db_name=db_name,
        transient=transient,
        primary_host_port=effective_primary_port,
        replica_host_port=effective_replica_port,
    )


def _build_postgres_replication_primary_check(
    user: str,
    password: str,
) -> Callable[[ServiceContainer], bool]:
    """Build primary readiness probe checking TCP reachability before ``SELECT 1``."""

    def check(_service: ServiceContainer) -> bool:
        if not tcp_port_open(_service.host, _service.port):
            return False
        exit_code, output = exec_psql(
            _service.container,
            user=user,
            password=password,
            database="postgres",
            sql="SELECT 1",
            tuples_only=True,
        )
        return exit_code == 0 and output.strip() == b"1"

    return check


def _build_postgres_replication_replica_check(
    user: str,
    password: str,
) -> Callable[[ServiceContainer], bool]:
    """Build replica readiness probe verifying TCP reachability and active WAL streaming."""

    def check(_service: ServiceContainer) -> bool:
        if not tcp_port_open(_service.host, _service.port):
            return False
        exit_code, output = exec_psql(
            _service.container,
            user=user,
            password=password,
            database="postgres",
            sql="SELECT pg_is_in_recovery() AND EXISTS (SELECT 1 FROM pg_stat_wal_receiver WHERE status = 'streaming')",
            tuples_only=True,
        )
        return exit_code == 0 and output.strip() == b"t"

    return check


def _build_postgres_replica_env(
    *,
    replication_password: str,
    primary_alias: str,
    replication_user: str,
    extra_env: Mapping[str, str] | None,
) -> dict[str, str]:
    """Build replica container environment stripping reserved init keys and wiring primary connection env."""
    replica_env: dict[str, str] = (
        {key: value for key, value in extra_env.items() if key not in _POSTGRES_REPLICA_RESERVED_ENV}
        if extra_env
        else {}
    )
    replica_env.update({
        "PGDATA": "/var/lib/postgresql/replica-data",
        "PGPASSWORD": replication_password,
        "POSTGRES_PRIMARY_HOST": primary_alias,
        "POSTGRES_PRIMARY_PORT": "5432",
        "POSTGRES_REPL_USER": replication_user,
    })
    return replica_env


def _ensure_postgres_replication_role(
    container: Container,
    *,
    admin_user: str,
    admin_password: str,
    replication_user: str,
    replication_password: str,
) -> None:
    """Create or update the PostgreSQL ``REPLICATION LOGIN`` role on the primary container."""
    escaped_password = replication_password.replace("'", "''")
    exists_code, exists_out = exec_psql(
        container,
        user=admin_user,
        password=admin_password,
        database="postgres",
        sql=f"SELECT 1 FROM pg_roles WHERE rolname = '{replication_user}'",
        tuples_only=True,
    )
    if exists_code != 0:
        detail = exists_out.decode(errors="replace").strip()
        msg = f"Failed to inspect PostgreSQL replication role {replication_user!r}: {detail}"
        raise RuntimeError(msg)
    role_verb = "ALTER ROLE" if exists_out.strip() == b"1" else "CREATE ROLE"
    role_sql = f"{role_verb} \"{replication_user}\" WITH REPLICATION LOGIN PASSWORD '{escaped_password}';"
    role_code, role_out = exec_psql(
        container,
        user=admin_user,
        password=admin_password,
        database="postgres",
        sql=role_sql,
    )
    if role_code != 0:
        detail = role_out.decode(errors="replace").strip()
        msg = f"Failed to configure PostgreSQL replication role {replication_user!r}: {detail}"
        raise RuntimeError(msg)


def _ensure_postgres_hba_rule(
    container: Container,
    *,
    admin_user: str,
    admin_password: str,
    replication_user: str,
) -> None:
    """Append the replication ``pg_hba.conf`` entry if missing and reload PostgreSQL config."""
    hba_code, hba_out = exec_psql(
        container,
        user=admin_user,
        password=admin_password,
        database="postgres",
        sql="SHOW hba_file;",
        tuples_only=True,
    )
    hba_file = hba_out.decode(errors="replace").strip()
    if hba_code != 0 or not hba_file:
        msg = f"Failed to resolve PostgreSQL pg_hba.conf path: {hba_file}"
        raise RuntimeError(msg)
    hba_rule = f"host replication {replication_user} all scram-sha-256"
    hba_script = 'if ! grep -Fqx -- "$2" "$1"; then printf "%s\\n" "$2" >> "$1"; fi'
    try:
        hba_res = container.exec_run(["sh", "-eu", "-c", hba_script, "pg-hba-update", hba_file, hba_rule])
    except APIError as exc:
        msg = f"Failed to update pg_hba.conf at {hba_file!r}: {exc}"
        raise RuntimeError(msg) from exc
    hba_rc = hba_res.exit_code if hba_res.exit_code is not None else -1
    if hba_rc != 0:
        detail = exec_output_to_bytes(hba_res.output).decode(errors="replace").strip()
        msg = f"Failed to update pg_hba.conf at {hba_file!r} (exit {hba_rc}): {detail}"
        raise RuntimeError(msg)
    reload_code, reload_out = exec_psql(
        container,
        user=admin_user,
        password=admin_password,
        database="postgres",
        sql="SELECT pg_reload_conf();",
        tuples_only=True,
    )
    if reload_code != 0:
        detail = reload_out.decode(errors="replace").strip()
        msg = f"Failed to reload PostgreSQL configuration: {detail}"
        raise RuntimeError(msg)


def _bootstrap_postgres_replication_primary(
    container: Container,
    *,
    admin_user: str,
    admin_password: str,
    replication_user: str,
    replication_password: str,
    lock_dir: Path | str | None,
) -> None:
    """Create or update the replication role and ``pg_hba.conf`` entry once per primary container."""
    fingerprint = compute_fingerprint(
        replication_user.encode("utf-8"),
        replication_password.encode("utf-8"),
        admin_user.encode("utf-8"),
    )

    def _configure() -> None:
        _ensure_postgres_replication_role(
            container,
            admin_user=admin_user,
            admin_password=admin_password,
            replication_user=replication_user,
            replication_password=replication_password,
        )
        _ensure_postgres_hba_rule(
            container,
            admin_user=admin_user,
            admin_password=admin_password,
            replication_user=replication_user,
        )

    run_container_init_once(
        container,
        "postgres:replication_primary",
        fingerprint,
        _configure,
        lock_dir=lock_dir,
    )
