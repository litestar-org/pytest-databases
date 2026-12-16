"""Embedded PostgreSQL service that runs local ``initdb`` / ``postgres`` binaries without a container runtime.

Binaries come from an explicit directory, ``PG_BIN_DIR``, the ``pgembed`` or ``pgserver`` packages (the
``embedded-postgres`` extra), the ``PATH``, ``pg_config --bindir``, or common system locations. The cluster uses
``trust`` authentication on a loopback TCP port with Unix sockets disabled, and SQL runs over the PostgreSQL wire
protocol, so neither ``psql`` nor a Python driver is required.
"""

from __future__ import annotations

import atexit
import contextlib
import dataclasses
import functools
import importlib
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, overload, runtime_checkable

import filelock
import pytest

from pytest_databases._service import resolve_postgres_backend
from pytest_databases.embedded._pgwire import run_simple_query
from pytest_databases.helpers import (
    DEFAULT_TEMPLATE_NAME,
    PostgresTemplateSupport,
    first_registered_fixture,
    get_xdist_worker_id,
    get_xdist_worker_num,
    has_external_fixture_override,
    is_fixture_registered,
    read_init_scripts,
    simple_string_hash,
    split_template_setup,
    tcp_port_open,
    validate_identifier,
)
from pytest_databases.types import PostgresServiceProtocol

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from pytest_databases.types import PostgresXdistIsolationLevel

__all__ = (
    "DEFAULT_EMBEDDED_POSTGRES_CONF",
    "DEFAULT_EMBEDDED_POSTGRES_STARTUP_TIMEOUT",
    "EmbeddedPostgresService",
    "PostgresBinaries",
    "PostgresServiceProtocol",
    "embedded_postgres_bin_dir",
    "embedded_postgres_conf",
    "embedded_postgres_database",
    "embedded_postgres_locale",
    "embedded_postgres_port",
    "embedded_postgres_service",
    "embedded_postgres_startup_timeout",
    "embedded_postgres_template_fingerprint_sources",
    "embedded_postgres_template_lock_dir",
    "embedded_postgres_template_name",
    "embedded_postgres_template_setup",
    "embedded_postgres_user",
    "init_cluster",
    "postgres_any_service",
    "provide_default_embedded_postgres_session",
    "provide_embedded_postgres_service",
    "provide_postgres_any_service",
    "resolve_postgres_binaries",
    "resolve_postgres_template_fields",
    "start_cluster",
    "stop_cluster",
    "xdist_embedded_postgres_isolation_level",
)

DEFAULT_EMBEDDED_POSTGRES_STARTUP_TIMEOUT: float = 30.0
DEFAULT_EMBEDDED_POSTGRES_CONF: tuple[tuple[str, str], ...] = (
    ("fsync", "off"),
    ("synchronous_commit", "off"),
    ("full_page_writes", "off"),
    ("shared_buffers", "32MB"),
    ("max_connections", "100"),
)
_CONF_KEY_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_CONF_PLAIN_VALUE = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_]*|-?[0-9]+(?:\.[0-9]+)?[A-Za-z]*)")

_PACKAGE_BIN_MODULES = ("pgembed._commands", "pgembed", "pgserver._commands", "pgserver.postgres_server", "pgserver")
_SYSTEM_BIN_GLOBS = (
    ("/usr/lib/postgresql", "*/bin"),
    ("/opt/homebrew/opt", "postgresql@*/bin"),
    ("/usr/local/opt", "postgresql@*/bin"),
    ("/usr", "pgsql-*/bin"),
)
_LOG_TAIL_LINES = 20
_SHARED_STATE_PREFIX = "embedded_postgres"
_DEFAULT_LOCALE_CANDIDATES: tuple[str | None, ...] = ("C.UTF-8", "en_US.UTF-8", None)
_LOCALE_ERROR_MARKERS: tuple[str, ...] = ("locale", "lc_collate", "lc_ctype", "encoding mismatch")
_TEMPLATE_CONTENTION_MARKERS: tuple[str, ...] = ("being accessed by other users", "tuple concurrently updated")
_SHARED_LEASE_GLOB: str = f"{_SHARED_STATE_PREFIX}_worker_*.active"


@runtime_checkable
class _TemplateOptionsProtocol(Protocol):
    """Structural protocol matching ``PostgresTemplateOptions`` without importing Docker modules."""

    @property
    def name(self) -> str | None: ...

    @property
    def setup(self) -> Any: ...

    @property
    def fingerprint_sources(self) -> Sequence[str | bytes | Path]: ...

    @property
    def lock_dir(self) -> Path | str | None: ...


@dataclasses.dataclass(frozen=True)
class PostgresBinaries:
    """Paths to the local PostgreSQL server binaries.

    ``pg_ctl`` is optional; without it the server is stopped with signals.
    """

    initdb: Path
    postgres: Path
    pg_ctl: Path | None = None

    @classmethod
    def from_directory(cls, directory: Path) -> PostgresBinaries | None:
        """Return the binaries in ``directory``, or None when ``initdb`` or ``postgres`` is missing.

        Returns:
            The discovered binaries or None.
        """
        initdb = directory / "initdb"
        postgres = directory / "postgres"
        if not (cls._is_executable(initdb) and cls._is_executable(postgres)):
            return None
        pg_ctl = directory / "pg_ctl"
        return cls(initdb=initdb, postgres=postgres, pg_ctl=pg_ctl if cls._is_executable(pg_ctl) else None)

    @staticmethod
    def _is_executable(path: Path) -> bool:
        """Return whether ``path`` is an executable regular file.

        Returns:
            True when executable.
        """
        return path.is_file() and os.access(path, os.X_OK)


@dataclasses.dataclass
class EmbeddedPostgresService(PostgresTemplateSupport):
    """Connection metadata and helpers for an embedded PostgreSQL server.

    The cluster defaults to ``trust`` authentication with an empty ``password``. Template helpers
    (:meth:`ensure_template`, :meth:`create_worker_database_from_template`, :meth:`sweep_worker_databases`,
    :meth:`clone_template_database`, :meth:`drop_database_force`) behave as on the container service.
    """

    host: str
    port: int
    user: str
    database: str
    data_dir: Path
    binaries: PostgresBinaries
    process: subprocess.Popen[bytes] | None = None
    password: str = ""

    def exec_sql(
        self,
        sql: str,
        *,
        database: str | None = None,
        tuples_only: bool = False,
        timeout: float = 30.0,
    ) -> tuple[int, bytes]:
        """Run ``sql`` against ``database`` (defaults to this service's database).

        Output mirrors ``psql -tA``; exit code ``1`` is an SQL error and ``2`` a connection failure.

        Returns:
            The exit code and output bytes.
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
        """Run ``sql`` against ``database``; output is always tuples-only.

        Returns:
            The exit code and output bytes.
        """
        return self.exec_sql(sql, database=database, tuples_only=tuples_only)


class _SharedCluster:
    """One cluster shared by xdist workers and stopped by the last worker to leave.

    Each worker holds an OS-level ``filelock.FileLock`` lease file while it uses the cluster; the cluster state
    (port, PID, data directory) is a JSON file next to the lease files, guarded by a coordination lock. Every worker
    registers an ``atexit`` handler that releases its lease, reaps any unlocked stale leases left by crashed workers,
    and stops the cluster when no live leases remain.
    """

    def __init__(
        self,
        shared_dir: Path,
        *,
        worker_id: str,
        binaries: PostgresBinaries,
        user: str,
        port: int,
        startup_timeout: float = DEFAULT_EMBEDDED_POSTGRES_STARTUP_TIMEOUT,
        locale: str | None = None,
        postgresql_conf: Mapping[str, str] | None = None,
    ) -> None:
        self._shared_dir = shared_dir
        self._worker_id = worker_id
        self._binaries = binaries
        self._user = user
        self._port = port
        self._startup_timeout = _validate_startup_timeout(startup_timeout)
        self._locale = locale
        self._postgresql_conf = postgresql_conf
        self._lock_file = shared_dir / f"{_SHARED_STATE_PREFIX}_cluster.lock"
        self._state_file = shared_dir / f"{_SHARED_STATE_PREFIX}_cluster.json"
        self._lease_file: Path | None = None
        self._lease_lock: filelock.BaseFileLock | None = None
        self._released: bool = False
        self._process: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> EmbeddedPostgresService:
        self._released = False
        atexit.register(self._release)
        try:
            state = self._acquire_and_provision()
        except BaseException:
            atexit.unregister(self._release)
            self._release()
            raise
        return EmbeddedPostgresService(
            host=state["host"],
            port=state["port"],
            user=self._user,
            database="postgres",
            data_dir=Path(state["data_dir"]),
            binaries=self._binaries,
        )

    def _acquire_and_provision(self) -> dict[str, Any]:
        """Acquire this worker's lease under the cluster lock and provision the server if needed.

        Returns:
            The live cluster state dictionary.
        """
        self._shared_dir.mkdir(parents=True, exist_ok=True)
        with filelock.FileLock(str(self._lock_file), timeout=180.0):
            lease_file = (
                self._shared_dir
                / f"{_SHARED_STATE_PREFIX}_worker_{self._worker_id}_{os.getpid()}_{uuid.uuid4().hex[:8]}.active"
            )
            lease_lock = filelock.FileLock(str(lease_file))
            lease_lock.acquire(blocking=False)
            self._lease_file = lease_file
            self._lease_lock = lease_lock
            state = self._read_live_state()
            if state is None:
                state = self._provision()
                self._state_file.write_text(json.dumps(state), encoding="utf-8")
            return state

    def __exit__(self, *_exc_info: object) -> None:
        atexit.unregister(self._release)
        self._release()

    def _provision(self) -> dict[str, Any]:
        """Initialize and start the shared cluster.

        Returns:
            The cluster state written to the JSON file.
        """
        data_dir = self._shared_dir / f"{_SHARED_STATE_PREFIX}_data"
        shutil.rmtree(data_dir, ignore_errors=True)
        init_cluster(
            self._binaries,
            data_dir,
            user=self._user,
            locale=self._locale,
            postgresql_conf=self._postgresql_conf,
        )
        process, port = start_cluster(
            self._binaries,
            data_dir,
            host="127.0.0.1",
            port=self._port,
            user=self._user,
            startup_timeout=self._startup_timeout,
        )
        self._process = process
        return {"host": "127.0.0.1", "port": port, "data_dir": str(data_dir), "pid": process.pid}

    def _read_live_state(self) -> dict[str, Any] | None:
        """Return the recorded cluster state when its postmaster is alive and answers ``SELECT 1``.

        Returns:
            The state, or None when there is no usable cluster.
        """
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        pid, port, host = state.get("pid"), state.get("port"), state.get("host", "127.0.0.1")
        if not isinstance(pid, int) or not isinstance(port, int):
            return None
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            pass
        probe = run_simple_query(host, port, user=self._user, database="postgres", sql="SELECT 1", timeout=2.0)
        return state if probe == (0, b"1") else None

    def _release(self) -> None:
        """Release this worker's lease, reap stale leases, and stop the cluster when no live workers remain."""
        if self._released:
            return
        self._released = True
        if self._lease_lock is None and self._process is None:
            return
        with filelock.FileLock(str(self._lock_file), timeout=60.0):
            if self._lease_lock is not None and self._lease_file is not None:
                if self._lease_lock.is_locked:
                    self._lease_lock.release()
                with contextlib.suppress(OSError):
                    self._lease_file.unlink()
                self._lease_lock = None
                self._lease_file = None
            has_live_workers = self._reap_stale_leases()
            if not has_live_workers:
                self._stop_recorded_cluster()
        if self._process is not None and self._process.poll() is not None:
            self._process = None

    def _reap_stale_leases(self) -> bool:
        """Probe worker lease files, unlink stale unlocked files, and report whether live leases remain.

        Must be called while holding ``self._lock_file``.

        Returns:
            True when at least one active worker lease is locked by a live process.
        """
        has_active = False
        for candidate in sorted(self._shared_dir.glob(_SHARED_LEASE_GLOB)):
            probe = filelock.FileLock(str(candidate))
            try:
                probe.acquire(blocking=False)
            except filelock.Timeout:
                has_active = True
                continue
            probe.release()
            with contextlib.suppress(OSError):
                candidate.unlink()
        return has_active

    def _stop_recorded_cluster(self) -> None:
        """Stop the cluster named in the state file, delete its data directory, and remove the state file."""
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        data_dir = state.get("data_dir")
        if isinstance(data_dir, str):
            stop_cluster(self._binaries, Path(data_dir), None)
            shutil.rmtree(data_dir, ignore_errors=True)
        with contextlib.suppress(FileNotFoundError):
            self._state_file.unlink()


def resolve_postgres_binaries(bin_dir: Path | str | None = None) -> PostgresBinaries:
    """Find ``initdb`` and ``postgres`` (and ``pg_ctl`` when present).

    Search order: ``bin_dir``, ``PG_BIN_DIR``, the ``pgembed`` / ``pgserver`` packages, the ``PATH``,
    ``pg_config --bindir``, then common system install directories. A candidate missing either required binary is
    skipped.

    Returns:
        The discovered binaries.

    Raises:
        RuntimeError: If ``bin_dir`` lacks the binaries, or no candidate has them.
    """
    if bin_dir is not None:
        explicit = PostgresBinaries.from_directory(Path(bin_dir))
        if explicit is None:
            msg = f"PostgreSQL server binaries ('initdb', 'postgres') were not found in {bin_dir}."
            raise RuntimeError(msg)
        return explicit
    for candidate in _candidate_bin_dirs():
        discovered = PostgresBinaries.from_directory(candidate)
        if discovered is not None:
            return discovered
    msg = (
        "PostgreSQL server binaries ('initdb', 'postgres') were not found. Install the 'embedded-postgres' extra "
        "(pip install 'pytest-databases[embedded-postgres]'), put PostgreSQL on PATH, or set PG_BIN_DIR."
    )
    raise RuntimeError(msg)


def _clear_uninitialized_dir(data_dir: Path) -> None:
    """Remove partial files and directories inside an uninitialized cluster directory."""
    if (data_dir / "PG_VERSION").exists() or not data_dir.is_dir():
        return
    for child in data_dir.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                child.unlink()


def _format_postgresql_conf(overrides: Mapping[str, str] | None) -> str:
    """Merge ``DEFAULT_EMBEDDED_POSTGRES_CONF`` with validated ``overrides`` and format ``postgresql.conf`` lines.

    Returns:
        Formatted ``postgresql.conf`` settings surrounded by newlines.

    Raises:
        ValueError: If any parameter name is invalid or any value contains a newline.
    """
    merged: dict[str, str] = dict(DEFAULT_EMBEDDED_POSTGRES_CONF)
    if overrides:
        for key, value in overrides.items():
            if _CONF_KEY_PATTERN.fullmatch(key) is None:
                msg = f"Invalid postgresql.conf parameter name: {key!r}"
                raise ValueError(msg)
            if "\n" in value or "\r" in value:
                msg = f"postgresql.conf value for {key!r} must not contain newlines."
                raise ValueError(msg)
            merged[key] = value
    lines: list[str] = []
    for key, value in merged.items():
        if _CONF_PLAIN_VALUE.fullmatch(value) is not None:
            formatted_value = value
        else:
            escaped = value.replace("\\", "\\\\").replace("'", "''")
            formatted_value = f"'{escaped}'"
        lines.append(f"{key} = {formatted_value}")
    return "\n" + "\n".join(lines) + "\n"


def _validate_startup_timeout(value: float) -> float:
    """Validate that ``value`` is a positive finite number of seconds.

    Returns:
        The validated timeout as a ``float``.

    Raises:
        ValueError: If ``value`` is a bool, non-numeric, non-finite, or not positive.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        msg = "startup_timeout must be a positive finite number."
        raise ValueError(msg)
    return float(value)


def _default_embedded_startup_timeout() -> float:
    """Read and validate ``EMBEDDED_POSTGRES_STARTUP_TIMEOUT`` or return the default timeout."""
    raw = os.getenv("EMBEDDED_POSTGRES_STARTUP_TIMEOUT")
    if raw is None or not raw.strip():
        return DEFAULT_EMBEDDED_POSTGRES_STARTUP_TIMEOUT
    try:
        parsed = float(raw)
    except ValueError as exc:
        msg = "startup_timeout must be a positive finite number."
        raise ValueError(msg) from exc
    return _validate_startup_timeout(parsed)


def _default_embedded_locale() -> str | None:
    """Read ``EMBEDDED_POSTGRES_LOCALE`` from the environment, normalizing blank values to None."""
    return os.getenv("EMBEDDED_POSTGRES_LOCALE", "").strip() or None


def init_cluster(
    binaries: PostgresBinaries,
    data_dir: Path,
    *,
    user: str = "postgres",
    locale: str | None = None,
    postgresql_conf: Mapping[str, str] | None = None,
) -> None:
    """Run ``initdb`` with trust authentication, explicit UTF-8 locale fallback, and ``postgresql.conf`` tuning.

    An existing cluster (``PG_VERSION`` present) is left alone. When ``locale`` is omitted, ``initdb`` tries
    ``C.UTF-8``, then ``en_US.UTF-8``, then ``--no-locale`` on locale-related failures. Explicit ``locale`` values
    are passed verbatim without fallback. ``postgresql_conf`` entries are merged on top of
    :data:`DEFAULT_EMBEDDED_POSTGRES_CONF` and appended to ``postgresql.conf``.

    Raises:
        ValueError: If ``locale`` is empty/whitespace-only or ``postgresql_conf`` has invalid keys or newline values.
        RuntimeError: If ``initdb`` fails.
    """
    if (data_dir / "PG_VERSION").exists():
        return

    candidates: tuple[str | None, ...]
    if locale is not None:
        normalized_locale = locale.strip()
        if not normalized_locale:
            msg = "locale must be a non-empty string."
            raise ValueError(msg)
        candidates = (normalized_locale,)
    else:
        candidates = _DEFAULT_LOCALE_CANDIDATES

    formatted_conf = _format_postgresql_conf(postgresql_conf)
    data_dir.mkdir(parents=True, exist_ok=True)

    for index, candidate in enumerate(candidates):
        locale_flag = f"--locale={candidate}" if candidate is not None else "--no-locale"
        result = subprocess.run(
            [
                str(binaries.initdb),
                "-D",
                str(data_dir),
                "-U",
                user,
                "--auth=trust",
                "--no-sync",
                "--encoding=UTF8",
                locale_flag,
            ],
            capture_output=True,
            check=False,
        )
        if result.returncode == 0:
            break
        stderr = result.stderr.decode(errors="replace").strip()
        if (
            locale is None
            and index < len(candidates) - 1
            and any(marker in stderr.lower() for marker in _LOCALE_ERROR_MARKERS)
        ):
            _clear_uninitialized_dir(data_dir)
            continue
        msg = f"initdb failed on {data_dir}: {stderr}"
        raise RuntimeError(msg)

    with (data_dir / "postgresql.conf").open("a", encoding="utf-8") as conf_file:
        conf_file.write(formatted_conf)


def start_cluster(
    binaries: PostgresBinaries,
    data_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    user: str = "postgres",
    startup_timeout: float = 15.0,
) -> tuple[subprocess.Popen[bytes], int]:
    """Start ``postgres`` on ``host:port`` (a free port when ``port`` is 0) and wait for ``SELECT 1``.

    Unix sockets are disabled (``-k ""``). With a dynamic port, a server that exits during startup (usually a port
    race) is retried on a new port up to three times. The server log is ``data_dir/postgresql.log``.

    Returns:
        The server process and its port.

    Raises:
        RuntimeError: If the server exits during startup.
        TimeoutError: If the server does not answer within ``startup_timeout``; the message carries the last query
            result and the log tail.
    """
    attempts = 3 if port == 0 else 1
    log_file = data_dir / "postgresql.log"
    for attempt in range(attempts):
        allocated_port = port or _find_free_port(host)
        with log_file.open("ab") as log_fp:
            process = subprocess.Popen(
                [str(binaries.postgres), "-D", str(data_dir), "-h", host, "-p", str(allocated_port), "-k", ""],
                stdout=subprocess.DEVNULL,
                stderr=log_fp,
            )
        last_result: tuple[int, bytes] = (-1, b"server port not open yet")
        deadline = time.monotonic() + startup_timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            if tcp_port_open(host, allocated_port, timeout=0.2):
                last_result = run_simple_query(
                    host, allocated_port, user=user, database="postgres", sql="SELECT 1", timeout=2.0
                )
                if last_result == (0, b"1"):
                    return process, allocated_port
            time.sleep(0.1)
        else:
            _terminate(process, timeout=5.0)
            msg = (
                f"Embedded PostgreSQL on {host}:{allocated_port} did not answer SELECT 1 within {startup_timeout}s "
                f"(last result: exit {last_result[0]}, {last_result[1].decode(errors='replace').strip()!r}). "
                f"Log tail:\n{_log_tail(log_file)}"
            )
            raise TimeoutError(msg)
        if attempt < attempts - 1:
            continue
        msg = f"Embedded PostgreSQL exited with code {process.returncode} during startup. Log tail:\n{_log_tail(log_file)}"
        raise RuntimeError(msg)
    msg = "Embedded PostgreSQL did not start"
    raise RuntimeError(msg)


def stop_cluster(
    binaries: PostgresBinaries,
    data_dir: Path,
    process: subprocess.Popen[bytes] | None = None,
    timeout: float = 10.0,
) -> None:
    """Stop the server for ``data_dir`` with a fast shutdown and reap ``process`` when given.

    Uses ``pg_ctl stop -m fast`` when available, otherwise ``SIGINT`` to the postmaster (``process`` or the PID in
    ``postmaster.pid``), escalating to ``SIGKILL`` after ``timeout`` seconds.
    """
    if binaries.pg_ctl is not None and (data_dir / "postmaster.pid").exists():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [str(binaries.pg_ctl), "stop", "-D", str(data_dir), "-m", "fast", "-w", "-t", str(int(timeout))],
                capture_output=True,
                timeout=timeout + 5,
                check=False,
            )
    if process is not None:
        _terminate(process, timeout=timeout)
        return
    pid = _postmaster_pid(data_dir)
    if pid is None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGINT)
    deadline = time.monotonic() + timeout
    while (data_dir / "postmaster.pid").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    if (data_dir / "postmaster.pid").exists():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


@contextmanager
def provide_embedded_postgres_service(
    *,
    data_dir: Path | str | None = None,
    bin_dir: Path | str | None = None,
    binaries: PostgresBinaries | None = None,
    host: str = "127.0.0.1",
    port: int = 0,
    user: str = "postgres",
    password: str = "",
    database: str = "postgres",
    cleanup_mode: Literal["delete", "keep"] = "delete",
    timeout: float = 15.0,
    init_sql: str | Path | Sequence[str | Path] | None = None,
    locale: str | None = None,
    postgresql_conf: Mapping[str, str] | None = None,
) -> Generator[EmbeddedPostgresService, None, None]:
    """Start a private embedded PostgreSQL cluster for the duration of the context.

    Args:
        data_dir: Cluster directory; an existing cluster is reused and never deleted. None creates a temporary one.
        bin_dir: Directory holding ``initdb`` / ``postgres``; ignored when ``binaries`` is given.
        binaries: Already resolved binaries.
        host: Loopback address to listen on.
        port: TCP port, or 0 for a free port.
        user: Superuser created by ``initdb`` (trust authentication by default).
        password: Role password attached to :class:`EmbeddedPostgresService` (empty string for trust auth).
        database: Database to create and return; ``"postgres"`` uses the default database.
        cleanup_mode: ``"delete"`` removes the temporary ``data_dir`` on exit, ``"keep"`` leaves it for inspection.
        timeout: Seconds to wait for the server to answer.
        init_sql: Optional SQL statement, ``.sql`` path, or sequence executed directly against ``database``.
        locale: Optional explicit ``initdb`` locale.
        postgresql_conf: Optional ``postgresql.conf`` GUC overrides merged onto :data:`DEFAULT_EMBEDDED_POSTGRES_CONF`.

    Yields:
        The running service.
    """
    resolved_timeout = _validate_startup_timeout(timeout)
    resolved = binaries or resolve_postgres_binaries(bin_dir)
    if data_dir is not None:
        temporary_dir: Path | None = None
        target_dir = Path(data_dir)
    else:
        temporary_dir = Path(tempfile.mkdtemp(prefix="pytest_databases_pg_"))
        target_dir = temporary_dir
    try:
        init_cluster(resolved, target_dir, user=user, locale=locale, postgresql_conf=postgresql_conf)
        process, allocated_port = start_cluster(
            resolved, target_dir, host=host, port=port, user=user, startup_timeout=resolved_timeout
        )
        stop_handler = functools.partial(stop_cluster, resolved, target_dir, process)
        atexit.register(stop_handler)
        try:
            service = EmbeddedPostgresService(
                host=host,
                port=allocated_port,
                user=user,
                database=database,
                data_dir=target_dir,
                binaries=resolved,
                process=process,
                password=password,
            )
            if database != "postgres":
                _create_database(service, database)
            _apply_embedded_init_sql(service, init_sql=init_sql)
            yield service
        finally:
            atexit.unregister(stop_handler)
            stop_handler()
    finally:
        if temporary_dir is not None and cleanup_mode == "delete":
            shutil.rmtree(temporary_dir, ignore_errors=True)


@contextmanager
def provide_default_embedded_postgres_session(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[EmbeddedPostgresService, None, None]:
    """Yield ``embedded_postgres_service`` if registered, else provision an xdist-safe embedded session cluster.

    Yields:
        Active :class:`EmbeddedPostgresService` pointed at the worker database.
    """
    if is_fixture_registered(request, "embedded_postgres_service"):
        yield request.getfixturevalue("embedded_postgres_service")
        return

    matched = first_registered_fixture(request, ("embedded_postgres_bin_dir",))
    binaries = resolve_postgres_binaries(request.getfixturevalue(matched) if matched is not None else None)
    if has_external_fixture_override(request, "embedded_postgres_user"):
        user: str = request.getfixturevalue("embedded_postgres_user")
    elif has_external_fixture_override(request, "postgres_user"):
        user = request.getfixturevalue("postgres_user")
    else:
        matched = first_registered_fixture(request, ("embedded_postgres_user", "postgres_user"))
        user = request.getfixturevalue(matched) if matched is not None else "postgres"
    if has_external_fixture_override(request, "embedded_postgres_database"):
        database: str = request.getfixturevalue("embedded_postgres_database")
    elif has_external_fixture_override(request, "postgres_database"):
        database = request.getfixturevalue("postgres_database")
    else:
        matched = first_registered_fixture(request, ("embedded_postgres_database", "postgres_database"))
        database = request.getfixturevalue(matched) if matched is not None else "pytest_databases"
    matched = first_registered_fixture(request, ("embedded_postgres_port",))
    port: int = request.getfixturevalue(matched) if matched is not None else 0
    if has_external_fixture_override(request, "xdist_embedded_postgres_isolation_level"):
        isolation: PostgresXdistIsolationLevel = request.getfixturevalue("xdist_embedded_postgres_isolation_level")
    elif has_external_fixture_override(request, "xdist_postgres_isolation_level"):
        isolation = request.getfixturevalue("xdist_postgres_isolation_level")
    else:
        matched = first_registered_fixture(
            request,
            ("xdist_embedded_postgres_isolation_level", "xdist_postgres_isolation_level"),
        )
        isolation = request.getfixturevalue(matched) if matched is not None else "template"
    if has_external_fixture_override(request, "embedded_postgres_startup_timeout"):
        startup_timeout: float = request.getfixturevalue("embedded_postgres_startup_timeout")
    else:
        matched = first_registered_fixture(request, ("embedded_postgres_startup_timeout",))
        startup_timeout = (
            request.getfixturevalue(matched) if matched is not None else _default_embedded_startup_timeout()
        )
    if has_external_fixture_override(request, "embedded_postgres_conf"):
        postgresql_conf: Mapping[str, str] | None = request.getfixturevalue("embedded_postgres_conf")
    elif has_external_fixture_override(request, "postgres_gucs"):
        postgresql_conf = request.getfixturevalue("postgres_gucs")
    else:
        matched = first_registered_fixture(request, ("embedded_postgres_conf", "postgres_gucs"))
        postgresql_conf = request.getfixturevalue(matched) if matched is not None else None
    if has_external_fixture_override(request, "embedded_postgres_locale"):
        locale: str | None = request.getfixturevalue("embedded_postgres_locale")
    else:
        matched = first_registered_fixture(request, ("embedded_postgres_locale",))
        locale = request.getfixturevalue(matched) if matched is not None else _default_embedded_locale()
    raw_name, template_setup, fingerprint_sources, lock_dir = resolve_postgres_template_fields(
        request,
        prefer_embedded=True,
    )
    worker_id = get_xdist_worker_id()
    with _yield_session_embedded_service(
        tmp_path_factory,
        binaries=binaries,
        user=user,
        database=database,
        port=port,
        isolation=isolation,
        template_name=raw_name or DEFAULT_TEMPLATE_NAME,
        template_setup=template_setup,
        fingerprint_sources=fingerprint_sources,
        lock_dir=lock_dir,
        private_data_dir=(
            tmp_path_factory.mktemp("embedded_postgres") if (worker_id is None or isolation == "server") else None
        ),
        startup_timeout=startup_timeout,
        locale=locale,
        postgresql_conf=postgresql_conf,
    ) as service:
        yield service


@pytest.fixture(scope="session")
def embedded_postgres_user() -> str:
    """Return the superuser name (trust authentication, no password)."""
    return "postgres"


@pytest.fixture(scope="session")
def embedded_postgres_database() -> str:
    """Return the base name of the database the service yields (``<name>_<worker>`` under xdist)."""
    return "pytest_databases"


@pytest.fixture(scope="session")
def embedded_postgres_port() -> int:
    """Return the server port (0 picks a free port)."""
    return 0


@pytest.fixture(scope="session")
def embedded_postgres_bin_dir() -> Path | str | None:
    """Return a directory holding ``initdb`` / ``postgres`` (None searches the usual locations)."""
    return None


@pytest.fixture(scope="session")
def xdist_embedded_postgres_isolation_level() -> PostgresXdistIsolationLevel:
    """Return the isolation level: ``"template"`` (default), ``"database"``, or ``"server"``."""
    return "template"


@pytest.fixture(scope="session")
def embedded_postgres_template_name() -> str | None:
    """Return the template name prefix (None means ``"pytest_databases_template"``)."""
    return None


@pytest.fixture(scope="session")
def embedded_postgres_template_setup() -> (
    Callable[[EmbeddedPostgresService], object] | str | Path | Sequence[str | Path] | None
):
    """Return the template setup: a callable receiving the staging service, or SQL statements / ``.sql`` paths."""
    return None


@pytest.fixture(scope="session")
def embedded_postgres_template_fingerprint_sources() -> Sequence[str | bytes | Path]:
    """Return extra strings, bytes, files, or directories folded into the template name digest."""
    return ()


@pytest.fixture(scope="session")
def embedded_postgres_template_lock_dir() -> Path | str | None:
    """Return the directory for template lock files (None means the system temp directory)."""
    return None


@pytest.fixture(scope="session")
def embedded_postgres_startup_timeout() -> float:
    """Return the startup timeout in seconds (``EMBEDDED_POSTGRES_STARTUP_TIMEOUT`` or ``30.0``)."""
    return _default_embedded_startup_timeout()


@pytest.fixture(scope="session")
def embedded_postgres_conf() -> Mapping[str, str] | None:
    """Return ``postgresql.conf`` GUC overrides merged onto :data:`DEFAULT_EMBEDDED_POSTGRES_CONF`."""
    return None


@pytest.fixture(scope="session")
def embedded_postgres_locale() -> str | None:
    """Return the explicit ``initdb`` locale (``EMBEDDED_POSTGRES_LOCALE`` or None for UTF-8 fallback)."""
    return _default_embedded_locale()


@pytest.fixture(scope="session")
def embedded_postgres_service(
    tmp_path_factory: pytest.TempPathFactory,
    embedded_postgres_user: str,
    embedded_postgres_database: str,
    embedded_postgres_port: int,
    embedded_postgres_bin_dir: Path | str | None,
    xdist_embedded_postgres_isolation_level: PostgresXdistIsolationLevel,
    embedded_postgres_template_name: str | None,
    embedded_postgres_template_setup: Callable[[EmbeddedPostgresService], object]
    | str
    | Path
    | Sequence[str | Path]
    | None,
    embedded_postgres_template_fingerprint_sources: Sequence[str | bytes | Path],
    embedded_postgres_template_lock_dir: Path | str | None,
    embedded_postgres_startup_timeout: float,
    embedded_postgres_conf: Mapping[str, str] | None,
    embedded_postgres_locale: str | None,
) -> Generator[EmbeddedPostgresService, None, None]:
    """Provide an embedded PostgreSQL service.

    Without xdist, or with ``"server"`` isolation, each process starts its own cluster. Under xdist with
    ``"template"`` or ``"database"`` isolation, workers share one cluster and each gets its own database. With
    ``"template"`` the database is cloned from a template built once from ``embedded_postgres_template_setup``.

    Yields:
        The service pointed at this process's database.
    """
    binaries = resolve_postgres_binaries(embedded_postgres_bin_dir)
    with _yield_session_embedded_service(
        tmp_path_factory,
        binaries=binaries,
        user=embedded_postgres_user,
        database=embedded_postgres_database,
        port=embedded_postgres_port,
        isolation=xdist_embedded_postgres_isolation_level,
        template_name=embedded_postgres_template_name or DEFAULT_TEMPLATE_NAME,
        template_setup=embedded_postgres_template_setup,
        fingerprint_sources=embedded_postgres_template_fingerprint_sources,
        lock_dir=embedded_postgres_template_lock_dir,
        startup_timeout=embedded_postgres_startup_timeout,
        locale=embedded_postgres_locale,
        postgresql_conf=embedded_postgres_conf,
    ) as service:
        yield service


@contextmanager
def provide_postgres_any_service(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[PostgresServiceProtocol, None, None]:
    """Yield a session-scoped Docker or embedded PostgreSQL service selected via ``--postgres-backend``.

    Yields:
        Active PostgreSQL service conforming to :class:`~pytest_databases.types.PostgresServiceProtocol`.
    """
    backend = resolve_postgres_backend(request.config)
    if backend == "embedded":
        with provide_default_embedded_postgres_session(request, tmp_path_factory) as service:
            yield service
        return
    docker_pg_module = importlib.import_module("pytest_databases.docker.postgres")
    with docker_pg_module.provide_default_postgres_session(request) as service:
        yield service


@pytest.fixture(autouse=False, scope="session")
def postgres_any_service(
    request: pytest.FixtureRequest,
    tmp_path_factory: pytest.TempPathFactory,
) -> Generator[PostgresServiceProtocol, None, None]:
    """Provide a session-scoped Docker or embedded PostgreSQL service selected via ``--postgres-backend``.

    Yields:
        Active PostgreSQL service conforming to :class:`~pytest_databases.types.PostgresServiceProtocol`.
    """
    with provide_postgres_any_service(request, tmp_path_factory) as service:
        yield service


def _template_ops_lock(
    lock_dir: Path | str | None,
    *,
    scope: str,
    timeout: float = 180.0,
) -> filelock.BaseFileLock:
    """Return a cluster-scoped file lock serializing template clones and teardown database drops."""
    base_dir = Path(lock_dir) if lock_dir is not None else Path(tempfile.gettempdir())
    base_dir.mkdir(parents=True, exist_ok=True)
    digest = simple_string_hash(f"embpg:{scope}")
    return filelock.FileLock(str(base_dir / f"pytest-databases-emb-tpl-ops-{digest}.lock"), timeout=timeout)


@contextmanager
def _yield_session_embedded_service(
    tmp_path_factory: pytest.TempPathFactory,
    *,
    binaries: PostgresBinaries,
    user: str,
    database: str,
    port: int,
    isolation: PostgresXdistIsolationLevel,
    template_name: str,
    template_setup: Callable[[EmbeddedPostgresService], object] | str | Path | Sequence[str | Path] | None,
    fingerprint_sources: Sequence[str | bytes | Path],
    lock_dir: Path | str | None,
    private_data_dir: Path | None = None,
    startup_timeout: float = DEFAULT_EMBEDDED_POSTGRES_STARTUP_TIMEOUT,
    locale: str | None = None,
    postgresql_conf: Mapping[str, str] | None = None,
) -> Generator[EmbeddedPostgresService, None, None]:
    """Yield a private or xdist-shared embedded cluster pointed at the prepared worker database."""
    resolved_timeout = _validate_startup_timeout(startup_timeout)
    worker_id = get_xdist_worker_id()
    worker_num = get_xdist_worker_num()
    db_name = f"{database}_{worker_num}" if (worker_num is not None and isolation != "server") else database
    if worker_id is None or isolation == "server":
        with provide_embedded_postgres_service(
            data_dir=private_data_dir,
            binaries=binaries,
            port=port,
            user=user,
            database="postgres",
            timeout=resolved_timeout,
            locale=locale,
            postgresql_conf=postgresql_conf,
        ) as admin:
            yield _prepare_database(
                admin,
                db_name=db_name,
                isolation=isolation,
                template_name=template_name,
                template_setup=template_setup,
                fingerprint_sources=fingerprint_sources,
                lock_dir=lock_dir,
            )
        return
    shared_dir = tmp_path_factory.getbasetemp().parent
    effective_lock_dir = lock_dir or shared_dir
    with _SharedCluster(
        shared_dir,
        worker_id=worker_id,
        binaries=binaries,
        user=user,
        port=port,
        startup_timeout=resolved_timeout,
        locale=locale,
        postgresql_conf=postgresql_conf,
    ) as admin:
        try:
            yield _prepare_database(
                admin,
                db_name=db_name,
                isolation=isolation,
                template_name=template_name,
                template_setup=template_setup,
                fingerprint_sources=fingerprint_sources,
                lock_dir=effective_lock_dir,
            )
        finally:
            if isolation in {"template", "database"}:
                with (
                    contextlib.suppress(RuntimeError, filelock.Timeout),
                    _template_ops_lock(effective_lock_dir, scope=f"{admin.host}_{admin.port}", timeout=30.0),
                ):
                    admin.drop_database_force(db_name)


@overload
def resolve_postgres_template_fields(
    request: pytest.FixtureRequest,
    *,
    prefer_embedded: Literal[True],
) -> tuple[str | None, Any, Sequence[str | bytes | Path], Path | str | None]: ...


@overload
def resolve_postgres_template_fields(
    request: pytest.FixtureRequest,
    *,
    prefer_embedded: Literal[False],
) -> tuple[str | None, Any, Sequence[str | bytes | Path], Path | str | None] | None: ...


@overload
def resolve_postgres_template_fields(
    request: pytest.FixtureRequest,
    *,
    prefer_embedded: bool,
) -> tuple[str | None, Any, Sequence[str | bytes | Path], Path | str | None] | None: ...


def resolve_postgres_template_fields(
    request: pytest.FixtureRequest,
    *,
    prefer_embedded: bool,
) -> tuple[str | None, Any, Sequence[str | bytes | Path], Path | str | None] | None:
    """Resolve ``(name, setup, fingerprint_sources, lock_dir)`` across embedded and Docker template fixtures.

    When ``prefer_embedded`` is ``True``, ``embedded_postgres_template_*`` fixtures take precedence, followed by
    a valid ``postgres_template_options`` override (loaded lazily only when at least one embedded template fixture
    is missing), and finally individual ``postgres_template_*`` fixtures.

    When ``prefer_embedded`` is ``False``, ``postgres_template_*`` fixtures take precedence over
    ``embedded_postgres_template_*`` fixtures, returning ``None`` when none of those eight fixtures are registered.

    Returns:
        Resolved ``(name, setup, fingerprint_sources, lock_dir)`` tuple, or ``None`` when ``prefer_embedded`` is
        ``False`` and no template fixtures are registered.
    """
    if prefer_embedded:
        embedded_missing = any(
            not is_fixture_registered(request, f"embedded_postgres_template_{field}")
            for field in ("name", "setup", "fingerprint_sources", "lock_dir")
        )
        docker_opts: _TemplateOptionsProtocol | None = None
        if embedded_missing and is_fixture_registered(request, "postgres_template_options"):
            candidate_opts = request.getfixturevalue("postgres_template_options")
            if isinstance(candidate_opts, _TemplateOptionsProtocol):
                docker_opts = candidate_opts

        def _resolve_preferred_embedded_field(field: str, docker_value: Any, default: Any) -> Any:
            embedded_fixture = f"embedded_postgres_template_{field}"
            if is_fixture_registered(request, embedded_fixture):
                return request.getfixturevalue(embedded_fixture)
            if docker_opts is not None:
                return docker_value
            matched = first_registered_fixture(request, (f"postgres_template_{field}",))
            return request.getfixturevalue(matched) if matched is not None else default

        return (
            _resolve_preferred_embedded_field(
                "name",
                docker_opts.name if docker_opts is not None else None,
                None,
            ),
            _resolve_preferred_embedded_field(
                "setup",
                docker_opts.setup if docker_opts is not None else None,
                None,
            ),
            _resolve_preferred_embedded_field(
                "fingerprint_sources",
                docker_opts.fingerprint_sources if docker_opts is not None else (),
                (),
            ),
            _resolve_preferred_embedded_field(
                "lock_dir",
                docker_opts.lock_dir if docker_opts is not None else None,
                None,
            ),
        )

    field_candidates = (
        ("postgres_template_name", "embedded_postgres_template_name"),
        ("postgres_template_setup", "embedded_postgres_template_setup"),
        ("postgres_template_fingerprint_sources", "embedded_postgres_template_fingerprint_sources"),
        ("postgres_template_lock_dir", "embedded_postgres_template_lock_dir"),
    )
    matched_fixtures = [first_registered_fixture(request, candidates) for candidates in field_candidates]
    if not any(matched_fixtures):
        return None
    name = request.getfixturevalue(matched_fixtures[0]) if matched_fixtures[0] is not None else None
    setup = request.getfixturevalue(matched_fixtures[1]) if matched_fixtures[1] is not None else None
    fingerprint_sources = request.getfixturevalue(matched_fixtures[2]) if matched_fixtures[2] is not None else ()
    lock_dir = request.getfixturevalue(matched_fixtures[3]) if matched_fixtures[3] is not None else None
    return name, setup, fingerprint_sources, lock_dir


def _prepare_database(
    admin: EmbeddedPostgresService,
    *,
    db_name: str,
    isolation: PostgresXdistIsolationLevel,
    template_name: str,
    template_setup: Callable[[EmbeddedPostgresService], object] | str | Path | Sequence[str | Path] | None,
    fingerprint_sources: Sequence[str | bytes | Path],
    lock_dir: Path | str | None,
    init_sql: str | Path | Sequence[str | Path] | None = None,
) -> EmbeddedPostgresService:
    """Create ``db_name`` from the template (``"template"`` isolation) or empty, replacing any leftover.

    Returns:
        A copy of ``admin`` pointed at ``db_name``.
    """
    if isolation == "template":
        setup_fn, setup_sql = split_template_setup(template_setup)
        template = admin.ensure_template(
            template_name,
            setup_fn=setup_fn,
            setup_sql=setup_sql,
            init_sql=init_sql,
            fingerprint_sources=fingerprint_sources,
            lock_dir=lock_dir,
        )
        with _template_ops_lock(lock_dir, scope=f"{admin.host}_{admin.port}"):
            for attempt in range(5):
                try:
                    admin.create_worker_database_from_template(template, db_name)
                    break
                except RuntimeError as exc:
                    if attempt == 4 or not any(marker in str(exc).lower() for marker in _TEMPLATE_CONTENTION_MARKERS):
                        raise
                    time.sleep(0.2 * (attempt + 1))
        return dataclasses.replace(admin, database=db_name)

    admin.drop_database_force(db_name)
    _create_database(admin, db_name)
    target = dataclasses.replace(admin, database=db_name)
    _apply_embedded_init_sql(target, init_sql=init_sql)
    return target


def _apply_embedded_init_sql(
    target: EmbeddedPostgresService,
    *,
    init_sql: str | Path | Sequence[str | Path] | None,
) -> None:
    """Execute ``init_sql`` scripts sequentially against ``target``."""
    for statement in read_init_scripts(init_sql):
        exit_code, output = target.exec_sql(statement)
        if exit_code != 0:
            detail = output.decode(errors="replace").strip()
            msg = f"Embedded PostgreSQL init_sql failed on {target.database!r} (exit {exit_code}): {detail}"
            raise RuntimeError(msg)


def _create_database(service: EmbeddedPostgresService, database: str) -> None:
    """Run ``CREATE DATABASE``.

    Raises:
        RuntimeError: If the statement fails.
    """
    name = validate_identifier(database)
    exit_code, output = service.exec_sql(f'CREATE DATABASE "{name}";', database="postgres")
    if exit_code != 0:
        msg = f"Failed to create database {name!r}: {output.decode(errors='replace').strip()}"
        raise RuntimeError(msg)


def _candidate_bin_dirs() -> list[Path]:
    """List directories that may hold the PostgreSQL server binaries, in search order.

    Returns:
        The candidate directories.
    """
    candidates: list[Path] = []
    env_dir = os.environ.get("PG_BIN_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    for module_name in _PACKAGE_BIN_MODULES:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        except OSError:
            fallback_dir = _package_install_bin_dir(module_name.split(".", 1)[0])
            if fallback_dir is not None and fallback_dir not in candidates:
                candidates.append(fallback_dir)
            continue
        bin_path = getattr(module, "POSTGRES_BIN_PATH", None)
        if bin_path is not None:
            candidate = Path(bin_path)
            if candidate not in candidates:
                candidates.append(candidate)
    which_postgres = shutil.which("postgres")
    if which_postgres is not None:
        candidates.append(Path(which_postgres).parent)
    candidates.extend(_pg_config_bin_dirs())
    for root, pattern in _SYSTEM_BIN_GLOBS:
        root_path = Path(root)
        if root_path.is_dir():
            matches = [path for path in root_path.glob(pattern) if path.is_dir()]
            candidates.extend(sorted(matches, key=_version_key, reverse=True))
    return candidates


def _package_install_bin_dir(package_name: str) -> Path | None:
    """Locate a bundled ``pginstall/bin`` directory without executing package import hooks.

    Used when importing ``pgembed`` or ``pgserver`` fails with an ``OSError`` (for example,
    ``platformdirs`` rejecting an unwritable runtime directory in a sandboxed container).

    Returns:
        The ``pginstall/bin`` directory if present on disk, otherwise ``None``.
    """
    try:
        spec = importlib.util.find_spec(package_name)
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.submodule_search_locations:
        return None
    for location in spec.submodule_search_locations:
        bin_dir = Path(location) / "pginstall" / "bin"
        if bin_dir.is_dir():
            return bin_dir
    return None


def _pg_config_bin_dirs() -> list[Path]:
    """Return the ``pg_config --bindir`` directory when ``pg_config`` is on the PATH.

    Returns:
        Zero or one directory.
    """
    pg_config = shutil.which("pg_config")
    if pg_config is None:
        return []
    try:
        result = subprocess.run([pg_config, "--bindir"], capture_output=True, text=True, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    bindir = result.stdout.strip()
    return [Path(bindir)] if result.returncode == 0 and bindir else []


def _version_key(path: Path) -> list[int | str]:
    """Sort key that orders embedded version numbers numerically.

    Returns:
        The key.
    """
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", str(path))]


def _find_free_port(host: str) -> int:
    """Return a port that is free on ``host`` right now.

    Returns:
        The port number.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _log_tail(log_file: Path) -> str:
    """Return the last lines of the server log.

    Returns:
        The log tail, or a placeholder when the log is missing.
    """
    try:
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "<no server log>"
    return "\n".join(lines[-_LOG_TAIL_LINES:])


def _postmaster_pid(data_dir: Path) -> int | None:
    """Read the postmaster PID from ``postmaster.pid``.

    Returns:
        The PID, or None when the file is missing or malformed.
    """
    try:
        first_line = (data_dir / "postmaster.pid").read_text(encoding="utf-8").splitlines()[0]
    except (OSError, IndexError):
        return None
    return int(first_line) if first_line.strip().isdigit() else None


def _terminate(process: subprocess.Popen[bytes], *, timeout: float) -> None:
    """Stop ``process`` with ``SIGINT`` (fast shutdown), then ``SIGKILL``, and reap it."""
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=timeout)
