"""Clientless Mailpit SMTP and email testing container service fixtures."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import pytest

from pytest_databases.helpers import (
    build_service_url,
    env_port,
    get_xdist_worker_num,
    http_get_ok,
    http_request,
    tcp_port_open,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence

    from pytest_databases._service import DockerService

__all__ = (
    "DEFAULT_MAILPIT_IMAGE",
    "MAILPIT_HTTP_PORT",
    "MAILPIT_SMTP_PORT",
    "MailpitService",
    "is_mailpit_ready",
    "mailpit_http_port",
    "mailpit_image",
    "mailpit_inbox",
    "mailpit_service",
    "mailpit_smtp_port",
    "provide_mailpit_service",
    "xdist_mailpit_isolation_level",
)

DEFAULT_MAILPIT_IMAGE = "axllent/mailpit:latest"
"""Default Mailpit container image tag."""

MAILPIT_SMTP_PORT = 1025
"""Default SMTP port exposed inside the Mailpit container."""

MAILPIT_HTTP_PORT = 8025
"""Default HTTP web UI and REST API port exposed inside the Mailpit container."""


@dataclasses.dataclass
class MailpitService(ServiceContainer):
    """Connection metadata and REST API helpers for a running Mailpit container.

    ``port`` (also aliased as ``smtp_port``) holds the published SMTP port mapped from container port ``1025``, and
    ``http_port`` holds the published HTTP web UI and REST API port mapped from container port ``8025``. All REST
    API helpers use the standard-library proxy-bypassing HTTP helper in :mod:`pytest_databases.helpers` with no
    third-party HTTP or SMTP client dependencies.
    """

    http_port: int

    @property
    def smtp_port(self) -> int:
        """Published SMTP TCP port (alias for ``port``)."""
        return self.port

    @property
    def smtp_url(self) -> str:
        """Formatted ``smtp://`` URL targeting this Mailpit SMTP endpoint."""
        return build_service_url("smtp", self.host, self.port)

    @property
    def web_url(self) -> str:
        """Base HTTP URL for the Mailpit web UI."""
        return build_service_url("http", self.host, self.http_port)

    @property
    def api_url(self) -> str:
        """Base URL for the Mailpit v1 REST API (``<web_url>/api/v1``)."""
        return f"{self.web_url}/api/v1"

    @property
    def connection_config(self) -> dict[str, Any]:
        """SMTP connection keyword arguments (``host``, ``port``, and ``use_tls=False``)."""
        return {
            "host": self.host,
            "port": self.port,
            "use_tls": False,
        }

    def info(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Fetch Mailpit server metadata and message statistics from ``GET /api/v1/info``.

        Args:
            timeout: Socket timeout in seconds.

        Returns:
            Decoded JSON payload from ``/api/v1/info``.
        """
        return self._request_json_object("/info", timeout=timeout)

    def list_messages(self, *, start: int = 0, limit: int = 50, timeout: float = 10.0) -> list[dict[str, Any]]:
        """List captured message summaries via ``GET /api/v1/messages``.

        Args:
            start: Zero-based pagination offset.
            limit: Maximum number of message summaries to return.
            timeout: Socket timeout in seconds.

        Returns:
            List of Mailpit message summary dictionaries.
        """
        query_string = urlencode({"start": start, "limit": limit})
        payload = self._request_json_object(f"/messages?{query_string}", timeout=timeout)
        return self._extract_messages(payload, "/messages")

    def search_messages(
        self,
        query: str,
        *,
        start: int = 0,
        limit: int = 50,
        timeout: float = 10.0,
    ) -> list[dict[str, Any]]:
        """Search captured messages via ``GET /api/v1/search``.

        Args:
            query: Mailpit search query string (for example ``"to:user@example.com"`` or ``"subject:Welcome"``).
            start: Zero-based pagination offset.
            limit: Maximum number of message summaries to return.
            timeout: Socket timeout in seconds.

        Returns:
            List of matching Mailpit message summary dictionaries.
        """
        query_string = urlencode({"query": query, "start": start, "limit": limit})
        payload = self._request_json_object(f"/search?{query_string}", timeout=timeout)
        return self._extract_messages(payload, "/search")

    def get_message(self, message_id: str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Fetch full message metadata, text/HTML bodies, and attachments via ``GET /api/v1/message/{id}``.

        Args:
            message_id: Mailpit message identifier (or ``"latest"``).
            timeout: Socket timeout in seconds.

        Returns:
            Decoded JSON message detail dictionary.
        """
        encoded_id = quote(message_id, safe="")
        return self._request_json_object(f"/message/{encoded_id}", timeout=timeout)

    def get_message_headers(self, message_id: str, *, timeout: float = 10.0) -> dict[str, list[str]]:
        """Fetch parsed RFC 5322 headers for a message via ``GET /api/v1/message/{id}/headers``.

        Args:
            message_id: Mailpit message identifier (or ``"latest"``).
            timeout: Socket timeout in seconds.

        Returns:
            Mapping of header names to lists of header values.
        """
        encoded_id = quote(message_id, safe="")
        return self._request_json_object(f"/message/{encoded_id}/headers", timeout=timeout)

    def get_message_raw(self, message_id: str, *, timeout: float = 10.0) -> str:
        """Fetch raw RFC 5322 MIME source text via ``GET /api/v1/message/{id}/raw``.

        Args:
            message_id: Mailpit message identifier (or ``"latest"``).
            timeout: Socket timeout in seconds.

        Returns:
            Raw message source decoded as UTF-8.
        """
        encoded_id = quote(message_id, safe="")
        body = self._request_bytes(f"/message/{encoded_id}/raw", timeout=timeout)
        return body.decode("utf-8", errors="replace")

    def delete_messages(
        self,
        message_ids: Sequence[str] | None = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        """Delete all captured messages or a specific set of message IDs via ``DELETE /api/v1/messages``.

        Passing an empty sequence is a no-op so callers filtering IDs never accidentally clear the entire inbox.

        Args:
            message_ids: Specific Mailpit message IDs to delete, or ``None`` to clear every message.
            timeout: Socket timeout in seconds.
        """
        if message_ids is not None:
            ids = list(message_ids)
            if not ids:
                return
            payload = json.dumps({"IDs": ids}).encode("utf-8")
            self._request_bytes(
                "/messages",
                method="DELETE",
                data=payload,
                headers={"Content-Type": "application/json"},
                timeout=timeout,
            )
            return
        self._request_bytes("/messages", method="DELETE", timeout=timeout)

    def clear(self, *, timeout: float = 10.0) -> None:
        """Delete all captured messages in the Mailpit inbox.

        Args:
            timeout: Socket timeout in seconds.
        """
        self.delete_messages(timeout=timeout)

    def wait_for_messages(
        self,
        count: int = 1,
        *,
        query: str | None = None,
        timeout: float = 10.0,
        pause: float = 0.1,
    ) -> list[dict[str, Any]]:
        """Poll Mailpit until at least ``count`` messages (optionally matching ``query``) are captured.

        Args:
            count: Minimum number of messages to wait for.
            query: Optional Mailpit search query string passed to :meth:`search_messages`.
            timeout: Maximum seconds to wait before raising ``TimeoutError``.
            pause: Sleep interval in seconds between polls.

        Returns:
            List of captured message summary dictionaries once the threshold is met.

        Raises:
            ValueError: If ``count`` or ``timeout`` is negative, or ``pause`` is not positive.
            TimeoutError: If fewer than ``count`` messages arrive before ``timeout`` elapses.
        """
        if count < 0:
            msg = f"count must be non-negative, got {count}"
            raise ValueError(msg)
        if timeout < 0:
            msg = f"timeout must be non-negative, got {timeout}"
            raise ValueError(msg)
        if pause <= 0:
            msg = f"pause must be positive, got {pause}"
            raise ValueError(msg)

        limit = max(count, 50)
        deadline = time.monotonic() + timeout
        last_count = 0
        while True:
            messages = (
                self.search_messages(query, limit=limit) if query is not None else self.list_messages(limit=limit)
            )
            last_count = len(messages)
            if last_count >= count:
                return messages
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                filter_desc = f" matching {query!r}" if query is not None else ""
                msg = (
                    f"Timed out after {timeout}s waiting for {count} Mailpit message(s){filter_desc}; saw {last_count}."
                )
                raise TimeoutError(msg)
            time.sleep(min(pause, remaining))

    def _request_bytes(
        self,
        path: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> bytes:
        """Issue a proxy-free HTTP request to ``<api_url><path>`` and return the raw response body."""
        url = f"{self.api_url}{path}"
        status, body = http_request(
            url,
            method=method,
            data=data,
            headers=headers,
            timeout=timeout,
        )
        if not 200 <= status < 300:
            detail = body.decode("utf-8", errors="replace").strip()
            msg = f"Mailpit API {method} {path} failed with HTTP {status}: {detail}"
            raise RuntimeError(msg)
        return body

    def _request_json(
        self,
        path: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> Any:
        """Issue a proxy-free HTTP request to ``<api_url><path>`` and decode its JSON response body."""
        body = self._request_bytes(
            path,
            method=method,
            data=data,
            headers=headers,
            timeout=timeout,
        )
        try:
            return json.loads(body)
        except ValueError as exc:
            detail = body.decode("utf-8", errors="replace").strip()
            msg = f"Mailpit API {method} {path} returned invalid JSON: {detail}"
            raise RuntimeError(msg) from exc

    def _request_json_object(self, path: str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Fetch a JSON object from ``<api_url><path>`` and validate its top-level mapping type."""
        payload = self._request_json(path, timeout=timeout)
        if not isinstance(payload, dict):
            msg = f"Unexpected Mailpit {path} response payload: {payload!r}"
            raise TypeError(msg)
        return payload

    @staticmethod
    def _extract_messages(payload: dict[str, Any], path: str) -> list[dict[str, Any]]:
        """Extract the ``messages`` list from a Mailpit listing or search response."""
        raw_messages = payload.get("messages") or []
        if not isinstance(raw_messages, list):
            msg = f"Unexpected Mailpit {path} messages payload: {raw_messages!r}"
            raise TypeError(msg)
        return raw_messages


def is_mailpit_ready(host: str, smtp_port: int, http_port: int, *, timeout: float = 2.0) -> bool:
    """Return whether Mailpit accepts SMTP TCP connections and answers HTTP readiness probes.

    Verifies TCP connectivity to ``host:smtp_port`` and checks ``/readyz`` (falling back to ``/api/v1/info`` for
    older Mailpit releases) on ``host:http_port`` without environment proxies.

    Args:
        host: Mailpit host address.
        smtp_port: Published SMTP TCP port.
        http_port: Published HTTP API/UI TCP port.
        timeout: Socket timeout in seconds.

    Returns:
        True when both SMTP and HTTP endpoints are ready, otherwise False.
    """
    if not tcp_port_open(host, smtp_port, timeout=timeout):
        return False
    base_url = build_service_url("http", host, http_port)
    return http_get_ok(f"{base_url}/readyz", timeout=timeout) or http_get_ok(
        f"{base_url}/api/v1/info",
        timeout=timeout,
    )


@contextlib.contextmanager
def provide_mailpit_service(
    docker_service: DockerService,
    *,
    image: str = DEFAULT_MAILPIT_IMAGE,
    isolation_level: XdistIsolationLevel = "server",
    name: str = "mailpit",
    smtp_port: int | None = None,
    http_port: int | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 30,
    pause: float = 0.25,
) -> Generator[MailpitService, None, None]:
    """Start and yield a ready Mailpit SMTP and HTTP container service.

    Enables ``MP_SMTP_AUTH_ACCEPT_ANY=1`` and ``MP_SMTP_AUTH_ALLOW_INSECURE=1`` by default so clients sending either
    unauthenticated or plaintext-authenticated SMTP requests work without TLS configuration. Pass ``env`` to override
    any ``MP_*`` variable.

    Because Mailpit stores captured mail in a single global inbox, ``isolation_level="server"`` (the default) creates
    a dedicated transient ``<name>_<worker>`` container per ``pytest-xdist`` worker with dynamic ports so inbox
    clearing in one worker never deletes another worker's captured messages. Setting ``isolation_level="database"``
    shares one container across workers.

    Args:
        docker_service: Active container service manager.
        image: Mailpit container image tag.
        isolation_level: ``pytest-xdist`` isolation level (``"server"`` or ``"database"``).
        name: Logical container service name.
        smtp_port: Optional pinned host TCP port for SMTP (ignored under xdist ``"server"`` isolation).
        http_port: Optional pinned host TCP port for HTTP UI/API (ignored under xdist ``"server"`` isolation).
        env: Optional extra environment variables merged into the Mailpit container environment.
        timeout: Startup readiness timeout in seconds.
        pause: Polling interval in seconds between readiness checks.

    Yields:
        A configured :class:`MailpitService` instance.
    """
    worker_num = get_xdist_worker_num()
    transient = worker_num is not None and isolation_level == "server"
    container_name = f"{name}_{worker_num}" if transient else name
    bound_smtp_port = None if transient else smtp_port
    bound_http_port = None if transient else http_port

    container_env: dict[str, str] = {
        "MP_SMTP_AUTH_ACCEPT_ANY": "1",
        "MP_SMTP_AUTH_ALLOW_INSECURE": "1",
    }
    if env:
        container_env.update(env)

    def check(_service: ServiceContainer) -> bool:
        try:
            resolved_http_port = docker_service.resolve_port(_service.container, MAILPIT_HTTP_PORT)
        except RuntimeError:
            return False
        return is_mailpit_ready(_service.host, _service.port, resolved_http_port)

    with docker_service.run(
        image=image,
        container_port=MAILPIT_SMTP_PORT,
        extra_ports={MAILPIT_HTTP_PORT: bound_http_port},
        host_port=bound_smtp_port,
        name=container_name,
        env=container_env,
        check=check,
        timeout=timeout,
        pause=pause,
        transient=transient,
    ) as service:
        resolved_http_port = docker_service.resolve_port(service.container, MAILPIT_HTTP_PORT)
        yield MailpitService(
            container=service.container,
            host=service.host,
            port=service.port,
            http_port=resolved_http_port,
        )


@pytest.fixture(autouse=False, scope="session")
def xdist_mailpit_isolation_level() -> XdistIsolationLevel:
    """Return the default pytest-xdist isolation level for Mailpit (``"server"``)."""
    return "server"


@pytest.fixture(autouse=False, scope="session")
def mailpit_image() -> str:
    """Return the Mailpit container image tag from ``MAILPIT_IMAGE`` or the default tag."""
    return os.environ.get("MAILPIT_IMAGE", DEFAULT_MAILPIT_IMAGE)


@pytest.fixture(autouse=False, scope="session")
def mailpit_smtp_port() -> int | None:
    """Return an optional pinned host SMTP port from ``MAILPIT_SMTP_PORT``."""
    return env_port("MAILPIT_SMTP_PORT")


@pytest.fixture(autouse=False, scope="session")
def mailpit_http_port() -> int | None:
    """Return an optional pinned host HTTP UI/API port from ``MAILPIT_HTTP_PORT``."""
    return env_port("MAILPIT_HTTP_PORT")


@pytest.fixture(autouse=False, scope="session")
def mailpit_service(
    docker_service: DockerService,
    xdist_mailpit_isolation_level: XdistIsolationLevel,
    mailpit_image: str,
    mailpit_smtp_port: int | None,
    mailpit_http_port: int | None,
) -> Generator[MailpitService, None, None]:
    """Provide a session-scoped Mailpit SMTP and HTTP API service.

    Yields:
        Active :class:`MailpitService` instance.
    """
    with provide_mailpit_service(
        docker_service,
        image=mailpit_image,
        isolation_level=xdist_mailpit_isolation_level,
        smtp_port=mailpit_smtp_port,
        http_port=mailpit_http_port,
    ) as service:
        yield service


@pytest.fixture(autouse=False, scope="function")
def mailpit_inbox(mailpit_service: MailpitService) -> Generator[MailpitService, None, None]:
    """Provide a function-scoped handle to ``mailpit_service`` with an empty inbox before and after each test.

    Clears captured messages via ``DELETE /api/v1/messages`` before yielding and again during teardown so consecutive
    tests on the same worker never observe leftover emails.

    Yields:
        Active :class:`MailpitService` instance with a clean inbox.
    """
    mailpit_service.clear()
    try:
        yield mailpit_service
    finally:
        mailpit_service.clear()
