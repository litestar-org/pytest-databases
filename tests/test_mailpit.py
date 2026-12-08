"""Unit and live container tests for the clientless Mailpit SMTP provider."""

from __future__ import annotations

import json
import textwrap
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from pytest_databases.docker import mailpit as mailpit_mod
from pytest_databases.docker.mailpit import (
    DEFAULT_MAILPIT_IMAGE,
    MAILPIT_HTTP_PORT,
    MAILPIT_SMTP_PORT,
    MailpitService,
    is_mailpit_ready,
    provide_mailpit_service,
)
from tests.conftest import assert_plugin_imports_without, scrub_xdist_env, unwrap_fixture

if TYPE_CHECKING:
    from collections.abc import Generator

    from pytest_databases.types import XdistIsolationLevel


def test_plugin_imports_without_smtp_clients(pytester: pytest.Pytester) -> None:
    """Verify ``pytest_databases.docker.mailpit`` imports cleanly without third-party SMTP or HTTP clients."""
    assert_plugin_imports_without(
        pytester,
        "pytest_databases.docker.mailpit",
        ("aiosmtplib", "httpx", "aiohttp", "requests"),
        expected_attrs=(
            "DEFAULT_MAILPIT_IMAGE",
            "MAILPIT_HTTP_PORT",
            "MAILPIT_SMTP_PORT",
            "MailpitService",
            "is_mailpit_ready",
            "mailpit_inbox",
            "mailpit_service",
            "provide_mailpit_service",
        ),
    )


@pytest.mark.parametrize(
    ("host", "expected_smtp_url", "expected_web_url"),
    [
        pytest.param("127.0.0.1", "smtp://127.0.0.1:41025", "http://127.0.0.1:48025", id="ipv4"),
        pytest.param("::1", "smtp://[::1]:41025", "http://[::1]:48025", id="ipv6"),
    ],
)
def test_mailpit_service_properties(host: str, expected_smtp_url: str, expected_web_url: str) -> None:
    """Verify ``MailpitService`` exposes SMTP/HTTP ports, formatted URLs, and ``connection_config``."""
    service = MailpitService(container=MagicMock(), host=host, port=41025, http_port=48025)
    assert service.smtp_port == 41025
    assert service.http_port == 48025
    assert service.smtp_url == expected_smtp_url
    assert service.web_url == expected_web_url
    assert service.api_url == f"{expected_web_url}/api/v1"
    assert service.connection_config == {
        "host": host,
        "port": 41025,
        "use_tls": False,
    }


@pytest.mark.parametrize(
    ("tcp_ok", "readyz_ok", "info_ok", "expected", "expected_urls"),
    [
        pytest.param(False, True, True, False, [], id="smtp-tcp-closed"),
        pytest.param(True, True, False, True, ["http://127.0.0.1:48025/readyz"], id="readyz-ok"),
        pytest.param(
            True,
            False,
            True,
            True,
            ["http://127.0.0.1:48025/readyz", "http://127.0.0.1:48025/api/v1/info"],
            id="fallback-info-ok",
        ),
        pytest.param(
            True,
            False,
            False,
            False,
            ["http://127.0.0.1:48025/readyz", "http://127.0.0.1:48025/api/v1/info"],
            id="both-http-probes-fail",
        ),
    ],
)
def test_is_mailpit_ready_branches(
    monkeypatch: pytest.MonkeyPatch,
    tcp_ok: bool,
    readyz_ok: bool,
    info_ok: bool,
    expected: bool,
    expected_urls: list[str],
) -> None:
    """Verify ``is_mailpit_ready`` gates HTTP probes behind SMTP TCP readiness and falls back to ``/api/v1/info``."""
    requested_urls: list[str] = []

    def _fake_http_get_ok(url: str, *, timeout: float = 2.0) -> bool:
        requested_urls.append(url)
        if url.endswith("/readyz"):
            return readyz_ok
        return info_ok

    monkeypatch.setattr(mailpit_mod, "tcp_port_open", lambda *_a, **_kw: tcp_ok)
    monkeypatch.setattr(mailpit_mod, "http_get_ok", _fake_http_get_ok)

    assert is_mailpit_ready("127.0.0.1", 41025, 48025, timeout=1.5) is expected
    assert requested_urls == expected_urls


def test_mailpit_rest_api_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify all ``MailpitService`` REST helpers format URLs, payloads, and responses accurately."""
    calls: list[tuple[str, str, bytes | None, dict[str, str] | None]] = []

    def _fake_http_request(
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, bytes]:
        calls.append((method, url, data, headers))
        if url.endswith("/api/v1/info"):
            return 200, json.dumps({"Version": "1.22.0", "Messages": 1}).encode()
        if "/api/v1/messages?" in url:
            return 200, json.dumps({"total": 1, "messages": [{"ID": "m1", "Subject": "Hello"}]}).encode()
        if "/api/v1/search?" in url:
            return 200, json.dumps({"total": 0, "messages": None}).encode()
        if url.endswith("/api/v1/message/id%2F1/headers"):
            return 200, json.dumps({"X-Test": ["yes"]}).encode()
        if url.endswith("/api/v1/message/id%2F1/raw"):
            return 200, b"Subject: Hello\r\n\r\nBody"
        if url.endswith("/api/v1/message/id%2F1"):
            return 200, json.dumps({"ID": "id/1", "Subject": "Hello", "Text": "Body"}).encode()
        if method == "DELETE" and url.endswith("/api/v1/messages"):
            return 200, b"ok"
        return 404, b"not found"

    monkeypatch.setattr(mailpit_mod, "http_request", _fake_http_request)
    service = MailpitService(container=MagicMock(), host="127.0.0.1", port=41025, http_port=48025)

    assert service.info() == {"Version": "1.22.0", "Messages": 1}
    assert service.list_messages(start=5, limit=10) == [{"ID": "m1", "Subject": "Hello"}]
    assert service.search_messages("to:alice@example.com", start=1, limit=20) == []
    assert service.get_message("id/1") == {"ID": "id/1", "Subject": "Hello", "Text": "Body"}
    assert service.get_message_headers("id/1") == {"X-Test": ["yes"]}
    assert service.get_message_raw("id/1") == "Subject: Hello\r\n\r\nBody"

    service.delete_messages([])
    service.delete_messages(["m1", "m2"])
    service.clear()

    assert calls == [
        ("GET", "http://127.0.0.1:48025/api/v1/info", None, None),
        ("GET", "http://127.0.0.1:48025/api/v1/messages?start=5&limit=10", None, None),
        ("GET", "http://127.0.0.1:48025/api/v1/search?query=to%3Aalice%40example.com&start=1&limit=20", None, None),
        ("GET", "http://127.0.0.1:48025/api/v1/message/id%2F1", None, None),
        ("GET", "http://127.0.0.1:48025/api/v1/message/id%2F1/headers", None, None),
        ("GET", "http://127.0.0.1:48025/api/v1/message/id%2F1/raw", None, None),
        (
            "DELETE",
            "http://127.0.0.1:48025/api/v1/messages",
            json.dumps({"IDs": ["m1", "m2"]}).encode(),
            {"Content-Type": "application/json"},
        ),
        ("DELETE", "http://127.0.0.1:48025/api/v1/messages", None, None),
    ]


@pytest.mark.parametrize(
    ("method_name", "args", "status", "body", "exc_type", "match"),
    [
        pytest.param("info", (), 500, b"boom", RuntimeError, "HTTP 500: boom", id="http-error"),
        pytest.param("info", (), 200, b"not-json", RuntimeError, "returned invalid JSON", id="invalid-json"),
        pytest.param("info", (), 200, b"[]", TypeError, "Unexpected Mailpit /info", id="info-non-dict"),
        pytest.param("list_messages", (), 200, b"[]", TypeError, "Unexpected Mailpit /messages", id="list-non-dict"),
        pytest.param(
            "list_messages",
            (),
            200,
            b'{"messages": "bad"}',
            TypeError,
            "Unexpected Mailpit /messages messages",
            id="list-non-list",
        ),
        pytest.param(
            "search_messages",
            ("x",),
            200,
            b"[]",
            TypeError,
            "Unexpected Mailpit /search",
            id="search-non-dict",
        ),
        pytest.param(
            "search_messages",
            ("x",),
            200,
            b'{"messages": "bad"}',
            TypeError,
            "Unexpected Mailpit /search messages",
            id="search-non-list",
        ),
        pytest.param(
            "get_message",
            ("m1",),
            200,
            b"[]",
            TypeError,
            "Unexpected Mailpit /message/m1",
            id="get-non-dict",
        ),
        pytest.param(
            "get_message_headers",
            ("m1",),
            200,
            b"[]",
            TypeError,
            "Unexpected Mailpit /message/m1/headers",
            id="headers-non-dict",
        ),
    ],
)
def test_mailpit_rest_api_errors(
    monkeypatch: pytest.MonkeyPatch,
    method_name: str,
    args: tuple[Any, ...],
    status: int,
    body: bytes,
    exc_type: type[Exception],
    match: str,
) -> None:
    """Verify ``MailpitService`` raises ``RuntimeError`` or ``TypeError`` on HTTP errors, bad JSON, and bad shapes."""
    monkeypatch.setattr(mailpit_mod, "http_request", lambda *_a, **_kw: (status, body))
    service = MailpitService(container=MagicMock(), host="127.0.0.1", port=41025, http_port=48025)
    with pytest.raises(exc_type, match=match):
        getattr(service, method_name)(*args)


def test_wait_for_messages_polling_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``wait_for_messages`` polls list/search endpoints until satisfied or raises ``TimeoutError``."""
    service = MailpitService(container=MagicMock(), host="127.0.0.1", port=41025, http_port=48025)
    responses: list[list[dict[str, Any]]] = [[], [{"ID": "m1"}], [{"ID": "m1"}, {"ID": "m2"}]]
    index = 0

    def _fake_list(*, start: int = 0, limit: int = 50, timeout: float = 10.0) -> list[dict[str, Any]]:
        nonlocal index
        current = responses[min(index, len(responses) - 1)]
        index += 1
        return current

    monkeypatch.setattr(service, "list_messages", _fake_list)
    result = service.wait_for_messages(2, timeout=2.0, pause=0.01)
    assert [msg["ID"] for msg in result] == ["m1", "m2"]

    monkeypatch.setattr(service, "search_messages", lambda *_a, **_kw: [{"ID": "q1"}])
    assert service.wait_for_messages(1, query="subject:Reset", timeout=1.0, pause=0.01) == [{"ID": "q1"}]

    monkeypatch.setattr(service, "search_messages", lambda *_a, **_kw: [])
    with pytest.raises(TimeoutError, match=r"waiting for 1 Mailpit message\(s\) matching 'subject:Missing'"):
        service.wait_for_messages(1, query="subject:Missing", timeout=0.02, pause=0.01)


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        pytest.param({"count": -1}, "count must be non-negative", id="negative-count"),
        pytest.param({"timeout": -0.1}, "timeout must be non-negative", id="negative-timeout"),
        pytest.param({"pause": 0.0}, "pause must be positive", id="zero-pause"),
        pytest.param({"pause": -0.5}, "pause must be positive", id="negative-pause"),
    ],
)
def test_wait_for_messages_validation(kwargs: dict[str, Any], match: str) -> None:
    """Verify ``wait_for_messages`` rejects invalid numeric parameters."""
    service = MailpitService(container=MagicMock(), host="127.0.0.1", port=41025, http_port=48025)
    with pytest.raises(ValueError, match=match):
        service.wait_for_messages(**kwargs)


@pytest.mark.parametrize(
    (
        "worker_num",
        "isolation_level",
        "extra_env",
        "expected_name",
        "expected_transient",
        "expected_smtp",
        "expected_http",
    ),
    [
        pytest.param(None, "server", None, "mailpit", False, 21025, 28025, id="single-process-server"),
        pytest.param(
            None, "database", {"MP_MAX_MESSAGES": "250"}, "mailpit", False, 21025, 28025, id="single-process-database"
        ),
        pytest.param(0, "server", {"MP_MAX_MESSAGES": "250"}, "mailpit_0", True, None, None, id="xdist-gw0-server"),
        pytest.param(2, "server", None, "mailpit_2", True, None, None, id="xdist-gw2-server"),
        pytest.param(
            1, "database", {"MP_MAX_MESSAGES": "250"}, "mailpit", False, 21025, 28025, id="xdist-gw1-database"
        ),
    ],
)
def test_provide_mailpit_service_xdist_and_ports(
    monkeypatch: pytest.MonkeyPatch,
    worker_num: int | None,
    isolation_level: XdistIsolationLevel,
    extra_env: dict[str, str] | None,
    expected_name: str,
    expected_transient: bool,
    expected_smtp: int | None,
    expected_http: int | None,
) -> None:
    """Verify ``provide_mailpit_service`` wires xdist isolation, port bindings, env defaults, and readiness retry."""
    fake_container = MagicMock()
    fake_service = SimpleNamespace(container=fake_container, host="127.0.0.1", port=41025)
    run_ctx = MagicMock()
    run_ctx.__enter__.return_value = fake_service
    run_ctx.__exit__.return_value = False

    docker_service = MagicMock()
    docker_service.run.return_value = run_ctx
    docker_service.resolve_port.side_effect = [48025, RuntimeError("binding pending"), 48025]

    monkeypatch.setattr(mailpit_mod, "get_xdist_worker_num", lambda: worker_num)
    monkeypatch.setattr(
        mailpit_mod, "is_mailpit_ready", lambda host, smtp, http: (host, smtp, http) == ("127.0.0.1", 41025, 48025)
    )

    with provide_mailpit_service(
        docker_service,
        isolation_level=isolation_level,
        smtp_port=21025,
        http_port=28025,
        env=extra_env,
    ) as svc:
        check = docker_service.run.call_args.kwargs["check"]
        assert check(fake_service) is False
        assert check(fake_service) is True
        assert svc.host == "127.0.0.1"
        assert svc.port == 41025
        assert svc.http_port == 48025

    expected_env = {
        "MP_SMTP_AUTH_ACCEPT_ANY": "1",
        "MP_SMTP_AUTH_ALLOW_INSECURE": "1",
        **(extra_env or {}),
    }
    run_kwargs = docker_service.run.call_args.kwargs
    assert run_kwargs["image"] == DEFAULT_MAILPIT_IMAGE
    assert run_kwargs["container_port"] == MAILPIT_SMTP_PORT
    assert run_kwargs["extra_ports"] == {MAILPIT_HTTP_PORT: expected_http}
    assert run_kwargs["host_port"] == expected_smtp
    assert run_kwargs["name"] == expected_name
    assert run_kwargs["transient"] is expected_transient
    assert run_kwargs["env"] == expected_env


def test_mailpit_fixture_defaults_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Mailpit configuration fixtures read defaults and ``MAILPIT_*`` environment overrides."""
    monkeypatch.delenv("MAILPIT_IMAGE", raising=False)
    monkeypatch.delenv("MAILPIT_SMTP_PORT", raising=False)
    monkeypatch.delenv("MAILPIT_HTTP_PORT", raising=False)

    assert unwrap_fixture(mailpit_mod.xdist_mailpit_isolation_level)() == "server"
    assert unwrap_fixture(mailpit_mod.mailpit_image)() == DEFAULT_MAILPIT_IMAGE
    assert unwrap_fixture(mailpit_mod.mailpit_smtp_port)() is None
    assert unwrap_fixture(mailpit_mod.mailpit_http_port)() is None

    monkeypatch.setenv("MAILPIT_IMAGE", "axllent/mailpit:v1.22")
    monkeypatch.setenv("MAILPIT_SMTP_PORT", "11025")
    monkeypatch.setenv("MAILPIT_HTTP_PORT", "18025")
    assert unwrap_fixture(mailpit_mod.mailpit_image)() == "axllent/mailpit:v1.22"
    assert unwrap_fixture(mailpit_mod.mailpit_smtp_port)() == 11025
    assert unwrap_fixture(mailpit_mod.mailpit_http_port)() == 18025


def test_mailpit_all_fixtures_inprocess(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify the Mailpit fixture graph resolves cleanly in-process and ``mailpit_inbox`` clears before/after."""
    clear_calls: list[str] = []
    fake_service = MailpitService(container=MagicMock(), host="127.0.0.1", port=41025, http_port=48025)

    def _fake_clear(*, timeout: float = 10.0) -> None:
        clear_calls.append(f"clear:{timeout}")

    monkeypatch.setattr(fake_service, "clear", _fake_clear)

    @mailpit_mod.contextlib.contextmanager
    def _fake_provide(*_args: Any, **_kwargs: Any) -> Generator[MailpitService, None, None]:
        yield fake_service

    monkeypatch.setattr(mailpit_mod, "provide_mailpit_service", _fake_provide)

    pytester.makepyfile(
        textwrap.dedent("""
        import pytest
        from pytest_databases.docker.mailpit import MailpitService

        pytest_plugins = ["pytest_databases.docker.mailpit"]

        @pytest.fixture(scope="session")
        def docker_service():
            return object()

        def test_fixtures(mailpit_service: MailpitService, mailpit_inbox: MailpitService) -> None:
            assert mailpit_service is mailpit_inbox
            assert mailpit_service.port == 41025
            assert mailpit_service.http_port == 48025
        """)
    )

    result = pytester.runpytest("-p", "no:sugar", "-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)
    assert clear_calls == ["clear:10.0", "clear:10.0"]


def test_mailpit_live_smtp_and_rest_api(pytester: pytest.Pytester) -> None:
    """Verify live Mailpit container accepts unauthenticated and authenticated SMTP mail and REST API operations."""
    pytester.makepyfile(
        textwrap.dedent("""
        import smtplib
        from email.message import EmailMessage

        from pytest_databases.docker.mailpit import MailpitService

        pytest_plugins = ["pytest_databases.docker.mailpit"]


        def _build_email(subject: str, to_addr: str, body: str, html: str | None = None) -> EmailMessage:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = "sender@example.com"
            msg["To"] = to_addr
            msg["X-Test-Trace"] = "trace-123"
            msg.set_content(body)
            if html is not None:
                msg.add_alternative(html, subtype="html")
            return msg


        def test_mailpit_end_to_end(mailpit_inbox: MailpitService) -> None:
            info = mailpit_inbox.info()
            assert "Version" in info
            assert mailpit_inbox.list_messages() == []

            with smtplib.SMTP(mailpit_inbox.host, mailpit_inbox.port) as smtp:
                smtp.send_message(
                    _build_email(
                        "Welcome Alice",
                        "alice@example.com",
                        "Plain body for Alice.",
                        "<p>HTML body for Alice.</p>",
                    )
                )

            with smtplib.SMTP(mailpit_inbox.host, mailpit_inbox.port) as smtp:
                smtp.login("test-user", "test-pass")
                smtp.send_message(_build_email("Auth Notice", "bob@example.com", "Authenticated send."))

            captured = mailpit_inbox.wait_for_messages(2, timeout=5.0)
            assert len(captured) == 2

            alice_matches = mailpit_inbox.search_messages("to:alice@example.com")
            assert len(alice_matches) == 1
            alice_id = alice_matches[0]["ID"]

            detail = mailpit_inbox.get_message(alice_id)
            assert detail["Subject"] == "Welcome Alice"
            assert "Plain body for Alice." in detail["Text"]
            assert "<p>HTML body for Alice.</p>" in detail["HTML"]

            headers = mailpit_inbox.get_message_headers(alice_id)
            assert headers.get("X-Test-Trace") == ["trace-123"]

            raw = mailpit_inbox.get_message_raw(alice_id)
            assert "Subject: Welcome Alice" in raw
            assert "X-Test-Trace: trace-123" in raw

            mailpit_inbox.delete_messages([])
            assert len(mailpit_inbox.list_messages()) == 2

            mailpit_inbox.delete_messages([alice_id])
            remaining = mailpit_inbox.list_messages()
            assert len(remaining) == 1
            assert remaining[0]["Subject"] == "Auth Notice"

            mailpit_inbox.clear()
            assert mailpit_inbox.list_messages() == []
        """)
    )

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=1)


def test_mailpit_inbox_isolates_consecutive_tests(pytester: pytest.Pytester) -> None:
    """Verify function-scoped ``mailpit_inbox`` resets captured messages between tests on the same session container."""
    pytester.makepyfile(
        textwrap.dedent("""
        import smtplib
        from email.message import EmailMessage

        from pytest_databases.docker.mailpit import MailpitService

        pytest_plugins = ["pytest_databases.docker.mailpit"]


        def _send(service: MailpitService, subject: str) -> None:
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = "noreply@example.com"
            msg["To"] = "user@example.com"
            msg.set_content(subject)
            with smtplib.SMTP(service.host, service.port) as smtp:
                smtp.send_message(msg)


        def test_first(mailpit_inbox: MailpitService) -> None:
            assert mailpit_inbox.list_messages() == []
            _send(mailpit_inbox, "First")
            assert len(mailpit_inbox.wait_for_messages(1)) == 1


        def test_second(mailpit_inbox: MailpitService) -> None:
            assert mailpit_inbox.list_messages() == []
            _send(mailpit_inbox, "Second")
            messages = mailpit_inbox.wait_for_messages(1)
            assert [m["Subject"] for m in messages] == ["Second"]
        """)
    )

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-vv")
    result.assert_outcomes(passed=2)


@pytest.mark.xdist_group("mailpit_xdist_nested")
def test_mailpit_xdist_isolation(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify ``pytest-xdist`` workers receive separate Mailpit containers by default without inbox interference."""
    scrub_xdist_env(monkeypatch)
    pytester.makepyfile(
        textwrap.dedent("""
        import json
        import os
        import smtplib
        import time
        from email.message import EmailMessage
        from pathlib import Path

        from pytest_databases.docker.mailpit import MailpitService

        pytest_plugins = ["pytest_databases.docker.mailpit"]


        def _exercise_worker(mailpit_inbox: MailpitService, slot: str) -> None:
            worker = os.environ["PYTEST_XDIST_WORKER"]
            worker_num = worker.replace("gw", "")
            assert mailpit_inbox.container.name.startswith(f"pytest_databases_mailpit_{worker_num}_")

            Path(f"ready_{slot}.flag").write_text(worker, encoding="utf-8")
            deadline = time.monotonic() + 10.0
            other = "b" if slot == "a" else "a"
            while not Path(f"ready_{other}.flag").exists() and time.monotonic() < deadline:
                time.sleep(0.05)

            msg = EmailMessage()
            msg["Subject"] = f"worker-{worker}-slot-{slot}"
            msg["From"] = "noreply@example.com"
            msg["To"] = f"{worker}@example.com"
            msg.set_content("isolated")
            with smtplib.SMTP(mailpit_inbox.host, mailpit_inbox.port) as smtp:
                smtp.send_message(msg)

            messages = mailpit_inbox.wait_for_messages(1)
            assert [m["Subject"] for m in messages] == [f"worker-{worker}-slot-{slot}"]

            Path(f"worker_{slot}.json").write_text(
                json.dumps(
                    {
                        "worker": worker,
                        "container": mailpit_inbox.container.name,
                        "smtp_port": mailpit_inbox.port,
                        "http_port": mailpit_inbox.http_port,
                    }
                ),
                encoding="utf-8",
            )


        class TestWorkerA:
            def test_send(self, mailpit_inbox: MailpitService) -> None:
                _exercise_worker(mailpit_inbox, "a")


        class TestWorkerB:
            def test_send(self, mailpit_inbox: MailpitService) -> None:
                _exercise_worker(mailpit_inbox, "b")
        """)
    )

    result = pytester.runpytest_subprocess("-p", "pytest_databases", "-n", "2", "--dist=loadscope", "-vv")
    result.assert_outcomes(passed=2)

    records = [json.loads((pytester.path / f"worker_{slot}.json").read_text(encoding="utf-8")) for slot in ("a", "b")]
    assert len({r["worker"] for r in records}) == 2
    assert len({r["container"] for r in records}) == 2
    assert len({r["smtp_port"] for r in records}) == 2
    assert len({r["http_port"] for r in records}) == 2
