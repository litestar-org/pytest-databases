"""Unit and live container tests for the clientless MailDotNull HTTP/SMTP provider."""

from __future__ import annotations

import ipaddress
import json
import textwrap
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from pytest_databases.docker import maildotnull as maildotnull_mod
from pytest_databases.docker.maildotnull import (
    DEFAULT_MAILDOTNULL_IMAGE,
    MAILDOTNULL_HTTP_PORT,
    MAILDOTNULL_PROVIDERS,
    MAILDOTNULL_SMTP_PORT,
    MAILDOTNULL_SMTPS_PORT,
    MAILDOTNULL_STARTTLS_PORT,
    MailDotNullProvider,
    MailDotNullService,
    is_maildotnull_ready,
    provide_maildotnull_service,
)
from tests.conftest import assert_plugin_imports_without, scrub_xdist_env, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Generator

    from pytest_databases.types import XdistIsolationLevel


def test_plugin_imports_without_email_clients(pytester: pytest.Pytester) -> None:
    """Verify ``pytest_databases.docker.maildotnull`` imports cleanly without third-party email or HTTP clients."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.maildotnull",
        ("aiosmtplib", "httpx", "aiohttp", "requests", "resend", "sendgrid", "boto3"),
        expected_attrs=(
            "DEFAULT_MAILDOTNULL_IMAGE",
            "MAILDOTNULL_HTTP_PORT",
            "MAILDOTNULL_PROVIDERS",
            "MAILDOTNULL_SMTP_PORT",
            "MAILDOTNULL_SMTPS_PORT",
            "MAILDOTNULL_STARTTLS_PORT",
            "MailDotNullService",
            "is_maildotnull_ready",
            "maildotnull_inbox",
            "maildotnull_service",
            "provide_maildotnull_service",
        ),
    )


@pytest.mark.parametrize(
    ("host", "expected_web_url", "expected_smtp_url", "expected_smtps_url"),
    [
        pytest.param(
            "127.0.0.1",
            "http://127.0.0.1:48025",
            "smtp://127.0.0.1:41025",
            "smtps://127.0.0.1:41465",
            id="ipv4",
        ),
        pytest.param(
            "::1",
            "http://[::1]:48025",
            "smtp://[::1]:41025",
            "smtps://[::1]:41465",
            id="ipv6",
        ),
    ],
)
def test_maildotnull_service_properties(
    host: str,
    expected_web_url: str,
    expected_smtp_url: str,
    expected_smtps_url: str,
) -> None:
    """Verify ``MailDotNullService`` exposes HTTP/SMTP ports, bracketed URLs, and ``connection_config``."""
    service = MailDotNullService(
        container=MagicMock(),
        host=host,
        port=48025,
        smtp_port=41025,
        starttls_port=41587,
        smtps_port=41465,
    )
    assert service.http_port == 48025
    assert service.smtp_port == 41025
    assert service.starttls_port == 41587
    assert service.smtps_port == 41465
    assert service.web_url == expected_web_url
    assert service.endpoint_url == expected_web_url
    assert service.api_url == f"{expected_web_url}/api"
    assert service.smtp_url == expected_smtp_url
    assert service.smtps_url == expected_smtps_url
    assert service.connection_config == {
        "host": host,
        "port": 41025,
        "use_tls": False,
    }


@pytest.mark.parametrize(
    ("provider", "expected_base_suffix", "expected_send_path"),
    [
        pytest.param("resend", "", "/emails", id="resend"),
        pytest.param("sendgrid", "", "/v3/mail/send", id="sendgrid"),
        pytest.param("mailgun", "", "/v3/example.com/messages", id="mailgun"),
        pytest.param("postmark", "", "/email", id="postmark"),
        pytest.param("brevo", "/v3", "/v3/smtp/email", id="brevo"),
        pytest.param("mailjet", "", "/v3.1/send", id="mailjet"),
        pytest.param("ses", "", "/v2/email/outbound-emails", id="ses"),
    ],
)
def test_maildotnull_provider_urls(
    provider: MailDotNullProvider,
    expected_base_suffix: str,
    expected_send_path: str,
) -> None:
    """Verify ``provider_base_url`` and ``provider_send_url`` across all supported providers."""
    assert len(MAILDOTNULL_PROVIDERS) == 7
    service = MailDotNullService(container=MagicMock(), host="127.0.0.1", port=48025, smtp_port=41025)
    assert service.provider_base_url(provider) == f"http://127.0.0.1:48025{expected_base_suffix}"
    assert service.provider_send_url(provider) == f"http://127.0.0.1:48025{expected_send_path}"


@pytest.mark.parametrize(
    ("domain", "expected_segment"),
    [
        pytest.param("mg.example.com", "mg.example.com", id="custom-domain"),
        pytest.param("sub/domain space", "sub%2Fdomain%20space", id="percent-encoded-domain"),
    ],
)
def test_maildotnull_mailgun_domain_encoding(domain: str, expected_segment: str) -> None:
    """Verify Mailgun ``provider_send_url`` inserts and percent-encodes custom domains."""
    service = MailDotNullService(container=MagicMock(), host="127.0.0.1", port=48025, smtp_port=41025)
    assert (
        service.provider_send_url("mailgun", domain=domain) == f"http://127.0.0.1:48025/v3/{expected_segment}/messages"
    )


@pytest.mark.parametrize(
    ("method_name", "args", "kwargs", "match"),
    [
        pytest.param("provider_base_url", ("unknown",), {}, "Unsupported MailDotNull provider", id="base-unknown"),
        pytest.param("provider_send_url", ("unknown",), {}, "Unsupported MailDotNull provider", id="send-unknown"),
        pytest.param("provider_send_url", ("mailgun",), {"domain": ""}, "Mailgun domain must not be blank", id="empty"),
        pytest.param(
            "provider_send_url",
            ("mailgun",),
            {"domain": "   "},
            "Mailgun domain must not be blank",
            id="whitespace",
        ),
    ],
)
def test_maildotnull_provider_url_validation(
    method_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    match: str,
) -> None:
    """Verify unknown provider names and blank Mailgun domains raise ``ValueError``."""
    service = MailDotNullService(container=MagicMock(), host="127.0.0.1", port=48025, smtp_port=41025)
    with pytest.raises(ValueError, match=match):
        getattr(service, method_name)(*args, **kwargs)


@pytest.mark.parametrize(
    (
        "provider",
        "payload",
        "domain",
        "headers",
        "mock_status",
        "mock_resp_headers",
        "mock_resp_body",
        "expected_url",
        "expected_data",
        "expected_headers",
    ),
    [
        pytest.param(
            "resend",
            {"from": "a@example.com", "to": ["b@example.com"], "subject": "Hi"},
            "example.com",
            {"Authorization": "Bearer test-token-placeholder"},
            200,
            {"content-type": "application/json"},
            b'{"id":"msg-1"}',
            "http://127.0.0.1:48025/emails",
            json.dumps({"from": "a@example.com", "to": ["b@example.com"], "subject": "Hi"}).encode("utf-8"),
            {"Authorization": "Bearer test-token-placeholder", "Content-Type": "application/json"},
            id="mapping-default-json-content-type",
        ),
        pytest.param(
            "sendgrid",
            {"subject": "Custom CT"},
            "example.com",
            {"content-type": "application/vnd.custom+json"},
            202,
            {},
            b"",
            "http://127.0.0.1:48025/v3/mail/send",
            json.dumps({"subject": "Custom CT"}).encode("utf-8"),
            {"content-type": "application/vnd.custom+json"},
            id="mapping-preserves-lowercase-content-type",
        ),
        pytest.param(
            "mailgun",
            b"from=a&to=b",
            "mg.example.com",
            {"content-type": "application/x-www-form-urlencoded"},
            200,
            {"x-mailgun": "ok"},
            b'{"id":"mg-1"}',
            "http://127.0.0.1:48025/v3/mg.example.com/messages",
            b"from=a&to=b",
            {"content-type": "application/x-www-form-urlencoded"},
            id="bytes-passthrough-custom-content-type",
        ),
        pytest.param(
            "ses",
            {"Subject": "Rate limited"},
            "example.com",
            None,
            429,
            {"retry-after": "1"},
            b'{"error":"rate-limit"}',
            "http://127.0.0.1:48025/v2/email/outbound-emails",
            json.dumps({"Subject": "Rate limited"}).encode("utf-8"),
            {"Content-Type": "application/json"},
            id="429-status-passthrough",
        ),
    ],
)
def test_maildotnull_send_provider_email(
    monkeypatch: pytest.MonkeyPatch,
    provider: MailDotNullProvider,
    payload: dict[str, Any] | bytes,
    domain: str,
    headers: dict[str, str] | None,
    mock_status: int,
    mock_resp_headers: dict[str, str],
    mock_resp_body: bytes,
    expected_url: str,
    expected_data: bytes,
    expected_headers: dict[str, str] | None,
) -> None:
    """Verify ``send_provider_email`` serializes payloads, preserves ``content-type``, and passes through ``4xx``."""
    recorded: list[tuple[str, str, bytes | None, dict[str, str] | None, float]] = []

    def _fake_send_http_request(
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, dict[str, str], bytes]:
        recorded.append((url, method, data, headers, timeout))
        return mock_status, mock_resp_headers, mock_resp_body

    monkeypatch.setattr(maildotnull_mod, "send_http_request", _fake_send_http_request)
    service = MailDotNullService(container=MagicMock(), host="127.0.0.1", port=48025, smtp_port=41025)
    status, resp_headers, resp_body = service.send_provider_email(
        provider,
        payload,
        domain=domain,
        headers=headers,
        timeout=5.0,
    )

    assert (status, resp_headers, resp_body) == (mock_status, mock_resp_headers, mock_resp_body)
    assert recorded == [(expected_url, "POST", expected_data, expected_headers, 5.0)]


@pytest.mark.parametrize(
    ("tcp_ok", "http_ok", "expected", "expected_urls"),
    [
        pytest.param(False, True, False, [], id="smtp-tcp-closed"),
        pytest.param(True, True, True, ["http://127.0.0.1:48025/api/messages"], id="ready-ok"),
        pytest.param(True, False, False, ["http://127.0.0.1:48025/api/messages"], id="http-probe-fails"),
    ],
)
def test_is_maildotnull_ready_branches(
    monkeypatch: pytest.MonkeyPatch,
    tcp_ok: bool,
    http_ok: bool,
    expected: bool,
    expected_urls: list[str],
) -> None:
    """Verify ``is_maildotnull_ready`` gates ``GET /api/messages`` behind SMTP TCP connectivity."""
    requested_urls: list[str] = []

    def _fake_http_get_ok(url: str, *, timeout: float = 2.0) -> bool:
        requested_urls.append(url)
        return http_ok

    monkeypatch.setattr(maildotnull_mod, "tcp_port_open", lambda *_a, **_kw: tcp_ok)
    monkeypatch.setattr(maildotnull_mod, "http_get_ok", _fake_http_get_ok)

    assert is_maildotnull_ready("127.0.0.1", 48025, 41025, timeout=1.5) is expected
    assert requested_urls == expected_urls


@pytest.mark.parametrize(
    (
        "worker_num",
        "isolation_level",
        "extra_env",
        "expected_name",
        "expected_transient",
        "expected_http",
        "expected_smtp",
        "expected_starttls",
        "expected_smtps",
    ),
    [
        pytest.param(None, "server", None, "maildotnull", False, 28025, 21025, 21587, 21465, id="single-server"),
        pytest.param(
            None,
            "database",
            {"HOSTNAME": "127.0.0.1", "CUSTOM_FLAG": "1"},
            "maildotnull",
            False,
            28025,
            21025,
            21587,
            21465,
            id="single-database-env-override",
        ),
        pytest.param(
            0,
            "server",
            {"CUSTOM_FLAG": "1"},
            "maildotnull_0",
            True,
            None,
            None,
            None,
            None,
            id="xdist-gw0-server",
        ),
        pytest.param(2, "server", None, "maildotnull_2", True, None, None, None, None, id="xdist-gw2-server"),
        pytest.param(
            1,
            "database",
            {"CUSTOM_FLAG": "1"},
            "maildotnull",
            False,
            28025,
            21025,
            21587,
            21465,
            id="xdist-gw1-database",
        ),
    ],
)
def test_provide_maildotnull_service_xdist_and_ports(
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int | None,
    isolation_level: XdistIsolationLevel,
    extra_env: dict[str, str] | None,
    expected_name: str,
    expected_transient: bool,
    expected_http: int | None,
    expected_smtp: int | None,
    expected_starttls: int | None,
    expected_smtps: int | None,
) -> None:
    """Verify ``provide_maildotnull_service`` wires xdist isolation, port bindings, env defaults, and readiness retry."""
    fake_container = MagicMock()
    fake_service = SimpleNamespace(container=fake_container, host="127.0.0.1", port=48025)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False

    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx
    docker_service.resolve_port.side_effect = [
        41025,
        41587,
        41465,
        RuntimeError("binding pending"),
        41025,
    ]

    monkeypatch.setattr(maildotnull_mod, "get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr(
        maildotnull_mod,
        "is_maildotnull_ready",
        lambda host, http, smtp: (host, http, smtp) == ("127.0.0.1", 48025, 41025),
    )

    with provide_maildotnull_service(
        docker_service,
        isolation_level=isolation_level,
        http_port=28025,
        smtp_port=21025,
        starttls_port=21587,
        smtps_port=21465,
        env=extra_env,
    ) as svc:
        check = docker_service.run.call_args.kwargs["check"]
        assert check(fake_service) is False
        assert check(fake_service) is True
        assert svc.host == "127.0.0.1"
        assert svc.port == 48025
        assert svc.http_port == 48025
        assert svc.smtp_port == 41025
        assert svc.starttls_port == 41587
        assert svc.smtps_port == 41465

    expected_env = {
        "HOSTNAME": str(ipaddress.IPv4Address(0)),
        **(extra_env or {}),
    }
    run_kwargs = docker_service.run.call_args.kwargs
    assert run_kwargs["image"] == DEFAULT_MAILDOTNULL_IMAGE
    assert run_kwargs["container_port"] == MAILDOTNULL_HTTP_PORT
    assert run_kwargs["extra_ports"] == {
        MAILDOTNULL_SMTP_PORT: expected_smtp,
        MAILDOTNULL_STARTTLS_PORT: expected_starttls,
        MAILDOTNULL_SMTPS_PORT: expected_smtps,
    }
    assert run_kwargs["host_port"] == expected_http
    assert run_kwargs["name"] == expected_name
    assert run_kwargs["transient"] is expected_transient
    assert run_kwargs["env"] == expected_env


def test_maildotnull_fixture_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MailDotNull configuration fixtures read defaults and ``MAILDOTNULL_*`` environment overrides."""
    for var_name in (
        "MAILDOTNULL_IMAGE",
        "MAILDOTNULL_HTTP_PORT",
        "MAILDOTNULL_SMTP_PORT",
        "MAILDOTNULL_STARTTLS_PORT",
        "MAILDOTNULL_SMTPS_PORT",
    ):
        monkeypatch.delenv(var_name, raising=False)

    assert unwrap_fixture(maildotnull_mod.xdist_maildotnull_isolation_level)() == "server"
    assert unwrap_fixture(maildotnull_mod.maildotnull_image)() == DEFAULT_MAILDOTNULL_IMAGE
    assert unwrap_fixture(maildotnull_mod.maildotnull_http_port)() is None
    assert unwrap_fixture(maildotnull_mod.maildotnull_smtp_port)() is None
    assert unwrap_fixture(maildotnull_mod.maildotnull_starttls_port)() is None
    assert unwrap_fixture(maildotnull_mod.maildotnull_smtps_port)() is None

    monkeypatch.setenv("MAILDOTNULL_IMAGE", "maildotnull/maildotnull:0.1.19")
    monkeypatch.setenv("MAILDOTNULL_HTTP_PORT", "18025")
    monkeypatch.setenv("MAILDOTNULL_SMTP_PORT", "11025")
    monkeypatch.setenv("MAILDOTNULL_STARTTLS_PORT", "11587")
    monkeypatch.setenv("MAILDOTNULL_SMTPS_PORT", "11465")

    assert unwrap_fixture(maildotnull_mod.maildotnull_image)() == "maildotnull/maildotnull:0.1.19"
    assert unwrap_fixture(maildotnull_mod.maildotnull_http_port)() == 18025
    assert unwrap_fixture(maildotnull_mod.maildotnull_smtp_port)() == 11025
    assert unwrap_fixture(maildotnull_mod.maildotnull_starttls_port)() == 11587
    assert unwrap_fixture(maildotnull_mod.maildotnull_smtps_port)() == 11465


def test_maildotnull_inbox_and_error_testing_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all inbox inspection and ``/api/error-testing`` fault-injection helpers."""
    calls: list[tuple[str, str, bytes | None, dict[str, str] | None]] = []
    list_responses = [
        json.dumps([{"id": "m1", "subject": "Array"}]).encode(),
        json.dumps({"messages": [{"id": "m2", "subject": "Envelope"}]}).encode(),
        json.dumps({"messages": None}).encode(),
    ]
    list_index = 0

    def _fake_http_request(
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, bytes]:
        nonlocal list_index
        calls.append((method, url, data, headers))
        if method == "GET" and url.endswith("/api/messages"):
            body = list_responses[list_index]
            list_index += 1
            return 200, body
        if method == "GET" and url.endswith("/api/messages/id%2F1"):
            return 200, json.dumps({"id": "id/1", "subject": "Hello"}).encode()
        if method == "GET" and url.endswith("/api/messages/id%2F1/attachments/0"):
            return 200, b"attachment-bytes"
        if method == "PATCH":
            return 200, b"{}"
        if method == "DELETE":
            return 204, b""
        if method == "GET" and url.endswith("/api/error-testing"):
            return 200, json.dumps({"http": "off", "smtp": "off"}).encode()
        if method == "PUT" and url.endswith("/api/error-testing"):
            if data is not None and b"delaySeconds" in data and b"rate-limit" not in data:
                return 200, b""
            return 200, data or b"{}"
        return 404, b"not found"

    monkeypatch.setattr(maildotnull_mod, "http_request", _fake_http_request)
    service = MailDotNullService(container=MagicMock(), host="127.0.0.1", port=48025, smtp_port=41025)

    assert service.list_messages() == [{"id": "m1", "subject": "Array"}]
    assert service.list_messages() == [{"id": "m2", "subject": "Envelope"}]
    assert service.list_messages() == []
    assert service.get_message("id/1") == {"id": "id/1", "subject": "Hello"}
    assert service.get_attachment("id/1", 0) == b"attachment-bytes"

    service.mark_read()
    service.mark_read("id/1", read=False)
    service.delete_messages([])
    service.delete_messages(["id/1", "m2"])
    service.clear()

    assert service.get_error_testing() == {"http": "off", "smtp": "off"}
    assert service.set_error_testing(
        http="rate-limit",
        providers={"resend": "server-error"},
        smtp="reject",
        smtp_auth="required",
        delay_seconds=5,
    ) == {
        "http": "rate-limit",
        "providers": {"resend": "server-error"},
        "smtp": "reject",
        "smtpAuth": "required",
        "delaySeconds": 5,
    }
    assert service.reset_error_testing() == {}

    with pytest.raises(RuntimeError, match="boom"), service.error_testing(http="rate-limit") as state:
        assert state == {"http": "rate-limit"}
        msg = "boom"
        raise RuntimeError(msg)

    expected_reset_payload = json.dumps({
        "http": "off",
        "providers": dict.fromkeys(MAILDOTNULL_PROVIDERS, "inherit"),
        "smtp": "off",
        "smtpAuth": "optional",
        "delaySeconds": 10,
    }).encode("utf-8")

    assert calls == [
        ("GET", "http://127.0.0.1:48025/api/messages", None, None),
        ("GET", "http://127.0.0.1:48025/api/messages", None, None),
        ("GET", "http://127.0.0.1:48025/api/messages", None, None),
        ("GET", "http://127.0.0.1:48025/api/messages/id%2F1", None, None),
        ("GET", "http://127.0.0.1:48025/api/messages/id%2F1/attachments/0", None, None),
        ("PATCH", "http://127.0.0.1:48025/api/messages", None, None),
        (
            "PATCH",
            "http://127.0.0.1:48025/api/messages/id%2F1",
            json.dumps({"read": False}).encode("utf-8"),
            {"Content-Type": "application/json"},
        ),
        ("DELETE", "http://127.0.0.1:48025/api/messages/id%2F1", None, None),
        ("DELETE", "http://127.0.0.1:48025/api/messages/m2", None, None),
        ("DELETE", "http://127.0.0.1:48025/api/messages", None, None),
        ("GET", "http://127.0.0.1:48025/api/error-testing", None, None),
        (
            "PUT",
            "http://127.0.0.1:48025/api/error-testing",
            json.dumps({
                "http": "rate-limit",
                "providers": {"resend": "server-error"},
                "smtp": "reject",
                "smtpAuth": "required",
                "delaySeconds": 5,
            }).encode("utf-8"),
            {"Content-Type": "application/json"},
        ),
        (
            "PUT",
            "http://127.0.0.1:48025/api/error-testing",
            expected_reset_payload,
            {"Content-Type": "application/json"},
        ),
        (
            "PUT",
            "http://127.0.0.1:48025/api/error-testing",
            json.dumps({"http": "rate-limit"}).encode("utf-8"),
            {"Content-Type": "application/json"},
        ),
        (
            "PUT",
            "http://127.0.0.1:48025/api/error-testing",
            expected_reset_payload,
            {"Content-Type": "application/json"},
        ),
    ]


@pytest.mark.parametrize(
    ("method_name", "args", "kwargs", "status", "body", "exc_type", "match", "expect_http_call"),
    [
        pytest.param("list_messages", (), {}, 500, b"boom", RuntimeError, "HTTP 500: boom", True, id="http-500"),
        pytest.param(
            "get_error_testing",
            (),
            {},
            200,
            b"not-json",
            RuntimeError,
            "returned invalid JSON",
            True,
            id="invalid-json",
        ),
        pytest.param(
            "list_messages",
            (),
            {},
            200,
            b'"bad"',
            TypeError,
            "Unexpected MailDotNull /messages",
            True,
            id="list-non-collection",
        ),
        pytest.param(
            "list_messages",
            (),
            {},
            200,
            b'{"messages": "bad"}',
            TypeError,
            "Unexpected MailDotNull /messages messages",
            True,
            id="list-non-list-field",
        ),
        pytest.param(
            "get_message",
            ("m1",),
            {},
            200,
            b"[]",
            TypeError,
            "Unexpected MailDotNull /messages/m1",
            True,
            id="get-non-dict",
        ),
        pytest.param(
            "get_error_testing",
            (),
            {},
            200,
            b"[]",
            TypeError,
            "Unexpected MailDotNull /error-testing",
            True,
            id="get-error-testing-non-dict",
        ),
        pytest.param(
            "set_error_testing",
            (),
            {"http": "off"},
            200,
            b"[]",
            TypeError,
            "Unexpected MailDotNull /error-testing",
            True,
            id="set-error-testing-non-dict",
        ),
        pytest.param(
            "mark_read",
            (),
            {"read": False},
            200,
            b"{}",
            ValueError,
            "requires a specific message_id",
            False,
            id="bulk-unread-guard",
        ),
        pytest.param(
            "get_attachment",
            ("m1", -1),
            {},
            200,
            b"",
            ValueError,
            "Attachment index must be non-negative",
            False,
            id="negative-attachment-index",
        ),
        pytest.param(
            "set_error_testing",
            (),
            {"delay_seconds": 0},
            200,
            b"{}",
            ValueError,
            "delay_seconds must be between 1 and 300",
            False,
            id="delay-too-low",
        ),
        pytest.param(
            "set_error_testing",
            (),
            {"delay_seconds": 301},
            200,
            b"{}",
            ValueError,
            "delay_seconds must be between 1 and 300",
            False,
            id="delay-too-high",
        ),
    ],
)
def test_maildotnull_api_error_branches(
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    status: int,
    body: bytes,
    exc_type: type[Exception],
    match: str,
    expect_http_call: bool,
) -> None:
    """Verify ``MailDotNullService`` validation guards and HTTP/JSON error propagation."""
    http_calls = 0

    def _fake_http_request(*_args: Any, **_kwargs: Any) -> tuple[int, bytes]:
        nonlocal http_calls
        http_calls += 1
        return status, body

    monkeypatch.setattr(maildotnull_mod, "http_request", _fake_http_request)
    service = MailDotNullService(container=MagicMock(), host="127.0.0.1", port=48025, smtp_port=41025)
    with pytest.raises(exc_type, match=match):
        getattr(service, method_name)(*args, **kwargs)
    assert (http_calls > 0) is expect_http_call


def test_maildotnull_wait_for_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``wait_for_messages`` supports polling convergence, predicate filtering, and timeout errors."""
    service = MailDotNullService(container=MagicMock(), host="127.0.0.1", port=48025, smtp_port=41025)
    responses: list[list[dict[str, Any]]] = [
        [],
        [{"id": "m1", "subject": "Noise"}],
        [{"id": "m1", "subject": "Noise"}, {"id": "m2", "subject": "Target"}],
    ]
    index = 0

    def _fake_list(*, timeout: float = 10.0) -> list[dict[str, Any]]:
        nonlocal index
        current = responses[min(index, len(responses) - 1)]
        index += 1
        return current

    monkeypatch.setattr(service, "list_messages", _fake_list)
    result = service.wait_for_messages(
        1,
        predicate=lambda msg: msg.get("subject") == "Target",
        timeout=2.0,
        pause=0.01,
    )
    assert result == [{"id": "m2", "subject": "Target"}]

    monkeypatch.setattr(service, "list_messages", lambda *_a, **_kw: [{"id": "m1", "subject": "Noise"}])
    with pytest.raises(TimeoutError, match=r"waiting for 2 MailDotNull message\(s\); saw 1\."):
        service.wait_for_messages(2, timeout=0.02, pause=0.01)

    with pytest.raises(TimeoutError, match=r"waiting for 1 MailDotNull message\(s\) matching predicate; saw 0\."):
        service.wait_for_messages(1, predicate=lambda msg: msg.get("subject") == "Missing", timeout=0.02, pause=0.01)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        pytest.param({"count": -1}, "count must be non-negative", id="negative-count"),
        pytest.param({"timeout": -0.1}, "timeout must be non-negative", id="negative-timeout"),
        pytest.param({"pause": 0.0}, "pause must be positive", id="zero-pause"),
        pytest.param({"pause": -0.5}, "pause must be positive", id="negative-pause"),
    ],
)
def test_maildotnull_wait_for_messages_validation(kwargs: dict[str, Any], match: str) -> None:
    """Verify ``wait_for_messages`` rejects invalid numeric parameters."""
    service = MailDotNullService(container=MagicMock(), host="127.0.0.1", port=48025, smtp_port=41025)
    with pytest.raises(ValueError, match=match):
        service.wait_for_messages(**kwargs)


def test_maildotnull_all_fixtures_inprocess(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify MailDotNull fixtures resolve in-process and ``maildotnull_inbox`` resets faults and clears twice."""
    events: list[str] = []
    fake_service = MailDotNullService(
        container=MagicMock(),
        host="127.0.0.1",
        port=48025,
        smtp_port=41025,
        starttls_port=41587,
        smtps_port=41465,
    )

    def _fake_reset(*, timeout: float = 10.0) -> dict[str, Any]:
        events.append(f"reset:{timeout}")
        return {"http": "off"}

    def _fake_clear(*, timeout: float = 10.0) -> None:
        events.append(f"clear:{timeout}")

    monkeypatch.setattr(fake_service, "reset_error_testing", _fake_reset)
    monkeypatch.setattr(fake_service, "clear", _fake_clear)

    @maildotnull_mod.contextlib.contextmanager
    def _fake_provide(*_args: Any, **_kwargs: Any) -> Generator[MailDotNullService, None, None]:
        yield fake_service

    monkeypatch.setattr(maildotnull_mod, "provide_maildotnull_service", _fake_provide)

    pytester.makepyfile(
        textwrap.dedent("""
        import pytest
        from pytest_databases.docker.maildotnull import DEFAULT_MAILDOTNULL_IMAGE, MailDotNullService

        pytest_plugins = ["pytest_databases.docker.maildotnull"]

        @pytest.fixture(scope="session")
        def docker_service():
            return object()

        def test_fixtures(
            maildotnull_service: MailDotNullService,
            maildotnull_inbox: MailDotNullService,
            xdist_maildotnull_isolation_level: str,
            maildotnull_image: str,
            maildotnull_http_port: int | None,
            maildotnull_smtp_port: int | None,
            maildotnull_starttls_port: int | None,
            maildotnull_smtps_port: int | None,
        ) -> None:
            assert maildotnull_service is maildotnull_inbox
            assert maildotnull_service.http_port == 48025
            assert maildotnull_service.smtp_port == 41025
            assert xdist_maildotnull_isolation_level == "server"
            assert maildotnull_image == DEFAULT_MAILDOTNULL_IMAGE
            assert maildotnull_http_port is None
            assert maildotnull_smtp_port is None
            assert maildotnull_starttls_port is None
            assert maildotnull_smtps_port is None
        """)
    )

    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)
    assert events == ["reset:10.0", "clear:10.0", "reset:10.0", "clear:10.0"]


def test_maildotnull_live_http_smtp_and_fault_injection(pytester: pytest.Pytester) -> None:
    """Verify live MailDotNull container handles provider HTTP sends, SMTP mail, inbox APIs, and fault injection."""
    pytester.makepyfile(
        textwrap.dedent("""
        import smtplib
        from email.message import EmailMessage

        from pytest_databases.docker.maildotnull import MailDotNullService

        pytest_plugins = ["pytest_databases.docker.maildotnull"]


        def test_maildotnull_end_to_end(maildotnull_inbox: MailDotNullService) -> None:
            assert maildotnull_inbox.list_messages() == []

            resend_status, _, _ = maildotnull_inbox.send_provider_email(
                "resend",
                {
                    "from": "sender@example.com",
                    "to": ["alice@example.com"],
                    "subject": "Resend Hello",
                    "text": "Sent via Resend endpoint.",
                },
                headers={"Authorization": "Bearer test-token-placeholder"},
            )
            assert 200 <= resend_status < 300

            smtp_msg = EmailMessage()
            smtp_msg["Subject"] = "SMTP Hello"
            smtp_msg["From"] = "sender@example.com"
            smtp_msg["To"] = "bob@example.com"
            smtp_msg.set_content("Sent via plain SMTP.")
            with smtplib.SMTP(maildotnull_inbox.host, maildotnull_inbox.smtp_port) as smtp:
                smtp.send_message(smtp_msg)

            captured = maildotnull_inbox.wait_for_messages(2, timeout=5.0)
            assert len(captured) == 2
            assert {msg["subject"] for msg in captured} == {"Resend Hello", "SMTP Hello"}

            resend_msg = next(msg for msg in captured if msg["subject"] == "Resend Hello")
            msg_id = resend_msg["id"]
            detail = maildotnull_inbox.get_message(msg_id)
            assert detail["id"] == msg_id
            assert detail["subject"] == "Resend Hello"
            assert detail["source"]

            maildotnull_inbox.mark_read(msg_id, read=True)
            maildotnull_inbox.mark_read(msg_id, read=False)
            maildotnull_inbox.mark_read()

            with maildotnull_inbox.error_testing(http="rate-limit"):
                fault_status, _, _ = maildotnull_inbox.send_provider_email(
                    "resend",
                    {
                        "from": "sender@example.com",
                        "to": ["fault@example.com"],
                        "subject": "Rate Limited",
                        "text": "Should fail with 429.",
                    },
                    headers={"Authorization": "Bearer test-token-placeholder"},
                )
                assert fault_status == 429

            recovered_status, _, _ = maildotnull_inbox.send_provider_email(
                "resend",
                {
                    "from": "sender@example.com",
                    "to": ["recovered@example.com"],
                    "subject": "Recovered",
                    "text": "Should succeed after context exit.",
                },
                headers={"Authorization": "Bearer test-token-placeholder"},
            )
            assert 200 <= recovered_status < 300

            all_messages = maildotnull_inbox.wait_for_messages(3, timeout=5.0)
            maildotnull_inbox.delete_messages([msg_id])
            remaining = maildotnull_inbox.list_messages()
            assert len(remaining) == len(all_messages) - 1
            assert all(msg["id"] != msg_id for msg in remaining)

            maildotnull_inbox.clear()
            assert maildotnull_inbox.list_messages() == []
        """)
    )

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


@pytest.mark.xdist_group("maildotnull_xdist_nested")
def test_maildotnull_xdist_isolation(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``pytest-xdist`` workers receive separate MailDotNull containers with isolated inboxes and faults."""
    scrub_xdist_env(monkeypatch)
    pytester.makepyfile(
        textwrap.dedent("""
        import json
        import os
        import time
        from pathlib import Path

        from pytest_databases.docker.maildotnull import MailDotNullService

        pytest_plugins = ["pytest_databases.docker.maildotnull"]


        def _wait_for_flag(path: Path, timeout: float = 10.0) -> None:
            deadline = time.monotonic() + timeout
            while not path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert path.exists(), f"Timed out waiting for {path}"


        def _exercise_worker(maildotnull_inbox: MailDotNullService, slot: str) -> None:
            worker = os.environ["PYTEST_XDIST_WORKER"]
            worker_num = worker.replace("gw", "")
            assert maildotnull_inbox.container.name.startswith(f"pytest_databases_maildotnull_{worker_num}_")

            other = "b" if slot == "a" else "a"
            Path(f"ready_{slot}.flag").write_text(worker, encoding="utf-8")
            _wait_for_flag(Path(f"ready_{other}.flag"))

            subject = f"worker-{worker}-slot-{slot}"
            payload = {
                "from": "noreply@example.com",
                "to": [f"{worker}@example.com"],
                "subject": subject,
                "text": "isolated",
            }
            headers = {"Authorization": "Bearer test-token-placeholder"}

            if slot == "a":
                with maildotnull_inbox.error_testing(http="rate-limit"):
                    Path("fault_a.flag").write_text("active", encoding="utf-8")
                    fault_status, _, _ = maildotnull_inbox.send_provider_email(
                        "resend",
                        payload,
                        headers=headers,
                    )
                    assert fault_status == 429
                    _wait_for_flag(Path("sent_b.flag"))
                ok_status, _, _ = maildotnull_inbox.send_provider_email("resend", payload, headers=headers)
                assert 200 <= ok_status < 300
            else:
                _wait_for_flag(Path("fault_a.flag"))
                ok_status, _, _ = maildotnull_inbox.send_provider_email("resend", payload, headers=headers)
                assert 200 <= ok_status < 300
                Path("sent_b.flag").write_text("sent", encoding="utf-8")

            messages = maildotnull_inbox.wait_for_messages(1, timeout=5.0)
            assert [msg["subject"] for msg in messages] == [subject]

            Path(f"worker_{slot}.json").write_text(
                json.dumps(
                    {
                        "worker": worker,
                        "container": maildotnull_inbox.container.name,
                        "http_port": maildotnull_inbox.http_port,
                        "smtp_port": maildotnull_inbox.smtp_port,
                    }
                ),
                encoding="utf-8",
            )


        class TestWorkerA:
            def test_send(self, maildotnull_inbox: MailDotNullService) -> None:
                _exercise_worker(maildotnull_inbox, "a")


        class TestWorkerB:
            def test_send(self, maildotnull_inbox: MailDotNullService) -> None:
                _exercise_worker(maildotnull_inbox, "b")
        """)
    )

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "--dist=load", "-vv")
    result.assert_outcomes(passed=2)

    records = [json.loads((pytester.path / f"worker_{slot}.json").read_text(encoding="utf-8")) for slot in ("a", "b")]
    assert len({r["worker"] for r in records}) == 2
    assert len({r["container"] for r in records}) == 2
    assert len({r["http_port"] for r in records}) == 2
    assert len({r["smtp_port"] for r in records}) == 2
