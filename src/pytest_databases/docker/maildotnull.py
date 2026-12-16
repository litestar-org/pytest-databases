"""Clientless MailDotNull HTTP email mock and SMTP testing container service fixtures."""

from __future__ import annotations

import contextlib
import dataclasses
import ipaddress
import json
import os
import time
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import quote

import pytest

from pytest_databases.helpers import (
    build_service_url,
    env_port,
    get_xdist_worker_num,
    http_get_ok,
    http_request,
    send_http_request,
    tcp_port_open,
)
from pytest_databases.types import ServiceContainer, XdistIsolationLevel

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping, Sequence

    from pytest_databases._service import DockerService

__all__ = (
    "DEFAULT_MAILDOTNULL_IMAGE",
    "MAILDOTNULL_HTTP_PORT",
    "MAILDOTNULL_PROVIDERS",
    "MAILDOTNULL_SMTPS_PORT",
    "MAILDOTNULL_SMTP_PORT",
    "MAILDOTNULL_STARTTLS_PORT",
    "MailDotNullProvider",
    "MailDotNullService",
    "is_maildotnull_ready",
    "maildotnull_http_port",
    "maildotnull_image",
    "maildotnull_inbox",
    "maildotnull_service",
    "maildotnull_smtp_port",
    "maildotnull_smtps_port",
    "maildotnull_starttls_port",
    "provide_maildotnull_service",
    "xdist_maildotnull_isolation_level",
)

DEFAULT_MAILDOTNULL_IMAGE: Final[str] = "maildotnull/maildotnull:0.1.18"
"""Default MailDotNull container image tag."""

MAILDOTNULL_HTTP_PORT: Final[int] = 8025
"""Default HTTP web UI, REST API, and provider send port exposed inside the MailDotNull container."""

MAILDOTNULL_SMTP_PORT: Final[int] = 1025
"""Default plain SMTP port exposed inside the MailDotNull container."""

MAILDOTNULL_STARTTLS_PORT: Final[int] = 1587
"""Default STARTTLS SMTP port exposed inside the MailDotNull container."""

MAILDOTNULL_SMTPS_PORT: Final[int] = 1465
"""Default implicit-TLS SMTPS port exposed inside the MailDotNull container."""

MailDotNullProvider = Literal["resend", "sendgrid", "mailgun", "postmark", "brevo", "mailjet", "ses"]
"""Supported HTTP email provider APIs emulated by MailDotNull."""

MAILDOTNULL_PROVIDERS: Final[tuple[MailDotNullProvider, ...]] = (
    "resend",
    "sendgrid",
    "mailgun",
    "postmark",
    "brevo",
    "mailjet",
    "ses",
)
"""Ordered tuple of supported MailDotNull HTTP email provider names."""

_PROVIDER_SEND_PATHS: Final[dict[MailDotNullProvider, str]] = {
    "resend": "/emails",
    "sendgrid": "/v3/mail/send",
    "mailgun": "/v3/{domain}/messages",
    "postmark": "/email",
    "brevo": "/v3/smtp/email",
    "mailjet": "/v3.1/send",
    "ses": "/v2/email/outbound-emails",
}


_DEFAULT_BIND_HOSTNAME: Final[str] = str(ipaddress.IPv4Address(0))


class _MailDotNullHttpClientMixin:
    """Shared HTTP client, URL properties, and ``/api/error-testing`` fault-injection helpers."""

    host: str
    port: int

    @property
    def web_url(self) -> str:
        """Base HTTP URL for the MailDotNull web UI and provider endpoints."""
        return build_service_url("http", self.host, self.port)

    @property
    def endpoint_url(self) -> str:
        """Base HTTP endpoint URL (alias for ``web_url``)."""
        return self.web_url

    @property
    def api_url(self) -> str:
        """Base URL for the MailDotNull REST API (``<web_url>/api``)."""
        return f"{self.web_url}/api"

    def get_error_testing(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Fetch current fault-injection settings from ``GET /api/error-testing``.

        Args:
            timeout: Socket timeout in seconds.

        Returns:
            Decoded JSON fault-injection configuration dictionary.
        """
        return self._request_json_object("/error-testing", timeout=timeout)

    def set_error_testing(
        self,
        *,
        http: str | None = None,
        providers: Mapping[str, str] | None = None,
        smtp: str | None = None,
        smtp_auth: str | None = None,
        delay_seconds: int | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Update fault-injection settings via ``PUT /api/error-testing``.

        Args:
            http: Optional global HTTP fault mode (for example ``"off"`` or ``"rate-limit"``).
            providers: Optional mapping of provider names to per-provider fault modes.
            smtp: Optional SMTP fault mode.
            smtp_auth: Optional SMTP authentication requirement mode.
            delay_seconds: Optional simulated response delay in seconds (``1..300``).
            timeout: Socket timeout in seconds.

        Returns:
            Decoded JSON fault-injection state dictionary (or ``{}`` if response body is empty).

        Raises:
            ValueError: If ``delay_seconds`` is outside ``1..300``.
            TypeError: If the non-empty response JSON is not an object.
        """
        if delay_seconds is not None and not 1 <= delay_seconds <= 300:
            msg = f"delay_seconds must be between 1 and 300, got {delay_seconds}"
            raise ValueError(msg)

        payload_dict: dict[str, Any] = {}
        if http is not None:
            payload_dict["http"] = http
        if providers is not None:
            payload_dict["providers"] = dict(providers)
        if smtp is not None:
            payload_dict["smtp"] = smtp
        if smtp_auth is not None:
            payload_dict["smtpAuth"] = smtp_auth
        if delay_seconds is not None:
            payload_dict["delaySeconds"] = delay_seconds

        body = self._request_bytes(
            "/error-testing",
            method="PUT",
            data=json.dumps(payload_dict).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
        if not body.strip():
            return {}
        decoded = self._decode_json(body, "/error-testing", method="PUT")
        if not isinstance(decoded, dict):
            msg = f"Unexpected MailDotNull /error-testing response payload: {decoded!r}"
            raise TypeError(msg)
        return decoded

    def reset_error_testing(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Reset all global HTTP, per-provider, SMTP, auth, and delay fault-injection settings to defaults.

        Args:
            timeout: Socket timeout in seconds.

        Returns:
            Updated fault-injection configuration dictionary.
        """
        return self.set_error_testing(
            http="off",
            providers=dict.fromkeys(MAILDOTNULL_PROVIDERS, "inherit"),
            smtp="off",
            smtp_auth="optional",
            delay_seconds=10,
            timeout=timeout,
        )

    @contextlib.contextmanager
    def error_testing(
        self,
        *,
        http: str | None = None,
        providers: Mapping[str, str] | None = None,
        smtp: str | None = None,
        smtp_auth: str | None = None,
        delay_seconds: int | None = None,
        timeout: float = 10.0,
    ) -> Generator[dict[str, Any], None, None]:
        """Temporarily apply fault-injection settings and restore defaults on exit.

        Args:
            http: Optional global HTTP fault mode.
            providers: Optional per-provider fault mode overrides.
            smtp: Optional SMTP fault mode.
            smtp_auth: Optional SMTP authentication requirement mode.
            delay_seconds: Optional simulated response delay in seconds (``1..300``).
            timeout: Socket timeout in seconds.

        Yields:
            Fault-injection state dictionary returned by :meth:`set_error_testing`.
        """
        state = self.set_error_testing(
            http=http,
            providers=providers,
            smtp=smtp,
            smtp_auth=smtp_auth,
            delay_seconds=delay_seconds,
            timeout=timeout,
        )
        try:
            yield state
        finally:
            self.reset_error_testing(timeout=timeout)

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
            msg = f"MailDotNull API {method} {path} failed with HTTP {status}: {detail}"
            raise RuntimeError(msg)
        return body

    @staticmethod
    def _decode_json(body: bytes, path: str, *, method: str) -> Any:
        """Decode UTF-8 JSON bytes or raise ``RuntimeError`` with method and path context."""
        try:
            return json.loads(body)
        except ValueError as exc:
            detail = body.decode("utf-8", errors="replace").strip()
            msg = f"MailDotNull API {method} {path} returned invalid JSON: {detail}"
            raise RuntimeError(msg) from exc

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
        return self._decode_json(body, path, method=method)

    def _request_json_object(
        self,
        path: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Fetch a JSON object from ``<api_url><path>`` and validate its top-level mapping type."""
        payload = self._request_json(
            path,
            method=method,
            data=data,
            headers=headers,
            timeout=timeout,
        )
        if not isinstance(payload, dict):
            msg = f"Unexpected MailDotNull {path} response payload: {payload!r}"
            raise TypeError(msg)
        return payload


@dataclasses.dataclass
class MailDotNullService(ServiceContainer, _MailDotNullHttpClientMixin):
    """Connection metadata, provider send helpers, and REST API clients for a running MailDotNull container.

    ``port`` (also aliased as ``http_port``) holds the published HTTP port mapped from container port ``8025``, while
    ``smtp_port``, ``starttls_port``, and ``smtps_port`` hold the published SMTP family ports. All HTTP helpers use the
    standard-library proxy-bypassing functions in :mod:`pytest_databases.helpers` with no third-party HTTP or email
    client dependencies.
    """

    smtp_port: int
    starttls_port: int = 0
    smtps_port: int = 0

    @property
    def http_port(self) -> int:
        """Published HTTP TCP port (alias for ``port``)."""
        return self.port

    @property
    def smtp_url(self) -> str:
        """Formatted ``smtp://`` URL targeting this MailDotNull plain SMTP endpoint."""
        return build_service_url("smtp", self.host, self.smtp_port)

    @property
    def smtps_url(self) -> str:
        """Formatted ``smtps://`` URL targeting this MailDotNull SMTPS endpoint."""
        return build_service_url("smtps", self.host, self.smtps_port)

    @property
    def connection_config(self) -> dict[str, Any]:
        """SMTP connection keyword arguments (``host``, ``port``, and ``use_tls=False``)."""
        return {
            "host": self.host,
            "port": self.smtp_port,
            "use_tls": False,
        }

    def provider_base_url(self, provider: MailDotNullProvider) -> str:
        """Return the base URL expected by SDK clients for ``provider``.

        Args:
            provider: Emulated MailDotNull HTTP provider identifier.

        Returns:
            Base HTTP URL string for the requested provider.

        Raises:
            ValueError: If ``provider`` is not one of :data:`MAILDOTNULL_PROVIDERS`.
        """
        if provider not in _PROVIDER_SEND_PATHS:
            msg = f"Unsupported MailDotNull provider: {provider!r}"
            raise ValueError(msg)
        if provider == "brevo":
            return f"{self.web_url}/v3"
        return self.web_url

    def provider_send_url(self, provider: MailDotNullProvider, *, domain: str = "example.com") -> str:
        """Return the full email-submission endpoint URL for ``provider``.

        Args:
            provider: Emulated MailDotNull HTTP provider identifier.
            domain: Sending domain inserted and percent-encoded into Mailgun's ``/v3/{domain}/messages`` path.

        Returns:
            Full HTTP POST URL for sending email through ``provider``.

        Raises:
            ValueError: If ``provider`` is unsupported or ``domain`` is blank for ``"mailgun"``.
        """
        path_template = _PROVIDER_SEND_PATHS.get(provider)
        if path_template is None:
            msg = f"Unsupported MailDotNull provider: {provider!r}"
            raise ValueError(msg)
        if provider == "mailgun":
            clean_domain = domain.strip()
            if not clean_domain:
                msg = "Mailgun domain must not be blank"
                raise ValueError(msg)
            path = path_template.format(domain=quote(clean_domain, safe=""))
        else:
            path = path_template
        return f"{self.web_url}{path}"

    def send_provider_email(
        self,
        provider: MailDotNullProvider,
        payload: Mapping[str, Any] | bytes,
        *,
        domain: str = "example.com",
        headers: Mapping[str, str] | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, dict[str, str], bytes]:
        """Submit a provider-formatted email request without raising on ``4xx``/``5xx`` responses.

        Mapping payloads are JSON-encoded and default to ``Content-Type: application/json`` unless a case-insensitive
        ``content-type`` header is already present. Raw ``bytes`` payloads are sent verbatim.

        Args:
            provider: Emulated MailDotNull HTTP provider identifier.
            payload: JSON-serializable mapping or raw request body bytes.
            domain: Sending domain used when ``provider == "mailgun"``.
            headers: Optional HTTP request headers.
            timeout: Socket timeout in seconds.

        Returns:
            Tuple of ``(status, response_headers, response_body)``.
        """
        url = self.provider_send_url(provider, domain=domain)
        request_headers = dict(headers) if headers is not None else {}
        if isinstance(payload, bytes):
            body = payload
        else:
            body = json.dumps(dict(payload)).encode("utf-8")
            if not any(key.lower() == "content-type" for key in request_headers):
                request_headers["Content-Type"] = "application/json"
        return send_http_request(
            url,
            method="POST",
            data=body,
            headers=request_headers or None,
            timeout=timeout,
        )

    def list_messages(self, *, timeout: float = 10.0) -> list[dict[str, Any]]:
        """List captured messages from ``GET /api/messages``.

        Args:
            timeout: Socket timeout in seconds.

        Returns:
            List of captured message dictionaries.
        """
        payload = self._request_json("/messages", timeout=timeout)
        return self._extract_messages(payload, "/messages")

    def get_message(self, message_id: str, *, timeout: float = 10.0) -> dict[str, Any]:
        """Fetch full message details from ``GET /api/messages/{id}``.

        Args:
            message_id: MailDotNull message identifier.
            timeout: Socket timeout in seconds.

        Returns:
            Decoded JSON message detail dictionary.
        """
        encoded_id = quote(message_id, safe="")
        return self._request_json_object(f"/messages/{encoded_id}", timeout=timeout)

    def get_attachment(self, message_id: str, index: int, *, timeout: float = 10.0) -> bytes:
        """Fetch raw attachment bytes from ``GET /api/messages/{id}/attachments/{index}``.

        Args:
            message_id: MailDotNull message identifier.
            index: Zero-based attachment index.
            timeout: Socket timeout in seconds.

        Returns:
            Raw attachment bytes.

        Raises:
            ValueError: If ``index`` is negative.
        """
        if index < 0:
            msg = f"Attachment index must be non-negative, got {index}"
            raise ValueError(msg)
        encoded_id = quote(message_id, safe="")
        return self._request_bytes(f"/messages/{encoded_id}/attachments/{index}", timeout=timeout)

    def mark_read(self, message_id: str | None = None, *, read: bool = True, timeout: float = 10.0) -> None:
        """Mark all messages as read or update a single message's read status.

        Args:
            message_id: Specific message identifier, or ``None`` to mark all captured messages as read.
            read: Target read state when ``message_id`` is provided.
            timeout: Socket timeout in seconds.

        Raises:
            ValueError: If ``message_id`` is ``None`` and ``read`` is ``False``.
        """
        if message_id is None:
            if not read:
                msg = "mark_read(read=False) requires a specific message_id"
                raise ValueError(msg)
            self._request_bytes("/messages", method="PATCH", timeout=timeout)
            return
        encoded_id = quote(message_id, safe="")
        payload = json.dumps({"read": read}).encode("utf-8")
        self._request_bytes(
            f"/messages/{encoded_id}",
            method="PATCH",
            data=payload,
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )

    def delete_message(self, message_id: str, *, timeout: float = 10.0) -> None:
        """Delete a single captured message via ``DELETE /api/messages/{id}``.

        Args:
            message_id: MailDotNull message identifier.
            timeout: Socket timeout in seconds.
        """
        encoded_id = quote(message_id, safe="")
        self._request_bytes(f"/messages/{encoded_id}", method="DELETE", timeout=timeout)

    def delete_messages(
        self,
        message_ids: Sequence[str] | None = None,
        *,
        timeout: float = 10.0,
    ) -> None:
        """Delete all captured messages or a specific sequence of message IDs.

        Passing an empty sequence is a no-op so callers filtering IDs never accidentally clear the entire inbox.

        Args:
            message_ids: Specific MailDotNull message IDs to delete, or ``None`` to clear every message.
            timeout: Socket timeout in seconds.
        """
        if message_ids is not None:
            ids = list(message_ids)
            if not ids:
                return
            for message_id in ids:
                self.delete_message(message_id, timeout=timeout)
            return
        self._request_bytes("/messages", method="DELETE", timeout=timeout)

    def clear(self, *, timeout: float = 10.0) -> None:
        """Delete all captured messages in the MailDotNull inbox.

        Args:
            timeout: Socket timeout in seconds.
        """
        self.delete_messages(timeout=timeout)

    def wait_for_messages(
        self,
        count: int = 1,
        *,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout: float = 10.0,
        pause: float = 0.1,
    ) -> list[dict[str, Any]]:
        """Poll ``GET /api/messages`` until at least ``count`` messages (optionally matching ``predicate``) arrive.

        Args:
            count: Minimum number of matching messages to wait for.
            predicate: Optional filter predicate evaluated on each message dictionary.
            timeout: Maximum seconds to wait before raising ``TimeoutError``.
            pause: Sleep interval in seconds between polls.

        Returns:
            List of matching message dictionaries once the threshold is met.

        Raises:
            ValueError: If ``count`` or ``timeout`` is negative, or ``pause`` is not positive.
            TimeoutError: If fewer than ``count`` matching messages arrive before ``timeout`` elapses.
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

        deadline = time.monotonic() + timeout
        last_count = 0
        while True:
            messages = self.list_messages()
            matched = [message for message in messages if predicate(message)] if predicate is not None else messages
            last_count = len(matched)
            if last_count >= count:
                return matched
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                filter_desc = " matching predicate" if predicate is not None else ""
                msg = (
                    f"Timed out after {timeout}s waiting for {count} MailDotNull message(s){filter_desc}; "
                    f"saw {last_count}."
                )
                raise TimeoutError(msg)
            time.sleep(min(pause, remaining))

    @staticmethod
    def _extract_messages(payload: object, path: str) -> list[dict[str, Any]]:
        """Extract message dictionaries from a top-level list or ``{"messages": ...}`` envelope."""
        if isinstance(payload, list):
            if not all(isinstance(item, dict) for item in payload):
                msg = f"Unexpected MailDotNull {path} response payload: {payload!r}"
                raise TypeError(msg)
            return payload
        if isinstance(payload, dict):
            raw_messages = payload.get("messages")
            if raw_messages is None:
                return []
            if not isinstance(raw_messages, list) or not all(isinstance(item, dict) for item in raw_messages):
                msg = f"Unexpected MailDotNull {path} messages payload: {raw_messages!r}"
                raise TypeError(msg)
            return raw_messages
        msg = f"Unexpected MailDotNull {path} response payload: {payload!r}"
        raise TypeError(msg)


def is_maildotnull_ready(host: str, http_port: int, smtp_port: int, *, timeout: float = 2.0) -> bool:
    """Return whether MailDotNull accepts SMTP TCP connections and answers ``GET /api/messages``.

    Args:
        host: MailDotNull host address.
        http_port: Published HTTP API/UI TCP port.
        smtp_port: Published plain SMTP TCP port.
        timeout: Socket timeout in seconds.

    Returns:
        True when both SMTP and HTTP endpoints are ready, otherwise False.
    """
    if not tcp_port_open(host, smtp_port, timeout=timeout):
        return False
    base_url = build_service_url("http", host, http_port)
    return http_get_ok(f"{base_url}/api/messages", timeout=timeout)


@contextlib.contextmanager
def provide_maildotnull_service(
    docker_service: DockerService,
    *,
    image: str = DEFAULT_MAILDOTNULL_IMAGE,
    isolation_level: XdistIsolationLevel = "server",
    name: str = "maildotnull",
    http_port: int | None = None,
    smtp_port: int | None = None,
    starttls_port: int | None = None,
    smtps_port: int | None = None,
    env: Mapping[str, str] | None = None,
    timeout: int = 30,
    pause: float = 0.25,
) -> Generator[MailDotNullService, None, None]:
    """Start and yield a ready MailDotNull HTTP and SMTP container service.

    Defaults ``HOSTNAME="0.0.0.0"`` in the container environment so MailDotNull binds all interfaces under both Podman
    and Docker networking while still honoring explicit caller overrides in ``env``.

    Under ``isolation_level="server"`` (the default), each ``pytest-xdist`` worker receives a dedicated transient
    ``<name>_<worker>`` container with dynamic host ports so inbox clears and fault-injection changes stay isolated.

    Args:
        docker_service: Active container service manager.
        image: MailDotNull container image tag.
        isolation_level: ``pytest-xdist`` isolation level (``"server"`` or ``"database"``).
        name: Logical container service name.
        http_port: Optional pinned host TCP port for HTTP UI/API (ignored under xdist ``"server"`` isolation).
        smtp_port: Optional pinned host TCP port for plain SMTP (ignored under xdist ``"server"`` isolation).
        starttls_port: Optional pinned host TCP port for STARTTLS SMTP (ignored under xdist ``"server"`` isolation).
        smtps_port: Optional pinned host TCP port for SMTPS (ignored under xdist ``"server"`` isolation).
        env: Optional extra environment variables merged over the default container environment.
        timeout: Startup readiness timeout in seconds.
        pause: Polling interval in seconds between readiness checks.

    Yields:
        A configured :class:`MailDotNullService` instance.
    """
    worker_num = get_xdist_worker_num()
    transient = worker_num is not None and isolation_level == "server"
    container_name = f"{name}_{worker_num}" if transient else name
    bound_http_port = None if transient else http_port
    bound_smtp_port = None if transient else smtp_port
    bound_starttls_port = None if transient else starttls_port
    bound_smtps_port = None if transient else smtps_port

    container_env: dict[str, str] = {"HOSTNAME": _DEFAULT_BIND_HOSTNAME}
    if env:
        container_env.update(env)

    def check(_service: ServiceContainer) -> bool:
        try:
            resolved_smtp_port = docker_service.resolve_port(_service.container, MAILDOTNULL_SMTP_PORT)
        except RuntimeError:
            return False
        return is_maildotnull_ready(_service.host, _service.port, resolved_smtp_port)

    with docker_service.run(
        image=image,
        container_port=MAILDOTNULL_HTTP_PORT,
        extra_ports={
            MAILDOTNULL_SMTP_PORT: bound_smtp_port,
            MAILDOTNULL_STARTTLS_PORT: bound_starttls_port,
            MAILDOTNULL_SMTPS_PORT: bound_smtps_port,
        },
        host_port=bound_http_port,
        name=container_name,
        env=container_env,
        check=check,
        timeout=timeout,
        pause=pause,
        transient=transient,
    ) as service:
        resolved_smtp_port = docker_service.resolve_port(service.container, MAILDOTNULL_SMTP_PORT)
        resolved_starttls_port = docker_service.resolve_port(service.container, MAILDOTNULL_STARTTLS_PORT)
        resolved_smtps_port = docker_service.resolve_port(service.container, MAILDOTNULL_SMTPS_PORT)
        yield MailDotNullService(
            container=service.container,
            host=service.host,
            port=service.port,
            smtp_port=resolved_smtp_port,
            starttls_port=resolved_starttls_port,
            smtps_port=resolved_smtps_port,
        )


@pytest.fixture(autouse=False, scope="session")
def xdist_maildotnull_isolation_level() -> XdistIsolationLevel:
    """Return the default pytest-xdist isolation level for MailDotNull (``"server"``)."""
    return "server"


@pytest.fixture(autouse=False, scope="session")
def maildotnull_image() -> str:
    """Return the MailDotNull container image tag from ``MAILDOTNULL_IMAGE`` or the default tag."""
    return os.environ.get("MAILDOTNULL_IMAGE", DEFAULT_MAILDOTNULL_IMAGE)


@pytest.fixture(autouse=False, scope="session")
def maildotnull_http_port() -> int | None:
    """Return an optional pinned host HTTP UI/API port from ``MAILDOTNULL_HTTP_PORT``."""
    return env_port("MAILDOTNULL_HTTP_PORT")


@pytest.fixture(autouse=False, scope="session")
def maildotnull_smtp_port() -> int | None:
    """Return an optional pinned host plain SMTP port from ``MAILDOTNULL_SMTP_PORT``."""
    return env_port("MAILDOTNULL_SMTP_PORT")


@pytest.fixture(autouse=False, scope="session")
def maildotnull_starttls_port() -> int | None:
    """Return an optional pinned host STARTTLS SMTP port from ``MAILDOTNULL_STARTTLS_PORT``."""
    return env_port("MAILDOTNULL_STARTTLS_PORT")


@pytest.fixture(autouse=False, scope="session")
def maildotnull_smtps_port() -> int | None:
    """Return an optional pinned host SMTPS port from ``MAILDOTNULL_SMTPS_PORT``."""
    return env_port("MAILDOTNULL_SMTPS_PORT")


@pytest.fixture(autouse=False, scope="session")
def maildotnull_service(
    docker_service: DockerService,
    xdist_maildotnull_isolation_level: XdistIsolationLevel,
    maildotnull_image: str,
    maildotnull_http_port: int | None,
    maildotnull_smtp_port: int | None,
    maildotnull_starttls_port: int | None,
    maildotnull_smtps_port: int | None,
) -> Generator[MailDotNullService, None, None]:
    """Provide a session-scoped MailDotNull HTTP and SMTP service.

    Yields:
        Active :class:`MailDotNullService` instance.
    """
    with provide_maildotnull_service(
        docker_service,
        image=maildotnull_image,
        isolation_level=xdist_maildotnull_isolation_level,
        http_port=maildotnull_http_port,
        smtp_port=maildotnull_smtp_port,
        starttls_port=maildotnull_starttls_port,
        smtps_port=maildotnull_smtps_port,
    ) as service:
        yield service


@pytest.fixture(autouse=False, scope="function")
def maildotnull_inbox(maildotnull_service: MailDotNullService) -> Generator[MailDotNullService, None, None]:
    """Provide a function-scoped handle to ``maildotnull_service`` with reset fault settings and an empty inbox.

    Resets ``/api/error-testing`` and clears ``/api/messages`` before yielding and inside ``finally`` so consecutive
    tests on the same worker never observe leftover emails or fault-injection state.

    Yields:
        Active :class:`MailDotNullService` instance with clean inbox and default fault state.
    """
    maildotnull_service.reset_error_testing()
    maildotnull_service.clear()
    try:
        yield maildotnull_service
    finally:
        maildotnull_service.reset_error_testing()
        maildotnull_service.clear()
