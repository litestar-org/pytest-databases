MailDotNull
===========

Clientless `MailDotNull <https://github.com/maildotnull/maildotnull>`_ HTTP email provider mock and SMTP testing
container fixtures using the pinned ``maildotnull/maildotnull:0.1.18`` image. The HTTP web UI / REST API / provider
send port (``8025``), plain SMTP port (``1025``), STARTTLS SMTP port (``1587``), and implicit-TLS SMTPS port
(``1465``) are exposed on dynamic host ports, and the container defaults ``HOSTNAME="0.0.0.0"`` so it binds all
interfaces under both Docker and Podman.

Readiness is verified with a standard-library TCP probe (``tcp_port_open``) on the plain SMTP port paired with a
proxy-free HTTP check against ``GET /api/messages``. Built-in helpers for HTTP provider mocking (Resend, SendGrid,
Mailgun, Postmark, Brevo, Mailjet, and Amazon SES v2), inbox inspection, fault injection, and clearing captured
messages use Python's standard library, so no third-party HTTP or email client is required in the base package.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

Enable the plugin in ``conftest.py`` and inject ``maildotnull_inbox`` (function-scoped, resets fault injection and
clears captured messages before and after each test) or ``maildotnull_service`` (session-scoped):

.. code-block:: python

   import smtplib
   from email.message import EmailMessage

   from pytest_databases.docker.maildotnull import MailDotNullService

   pytest_plugins = ["pytest_databases.docker.maildotnull"]


   def test_http_and_smtp_email(maildotnull_inbox: MailDotNullService) -> None:
       status, _, _ = maildotnull_inbox.send_provider_email(
           "resend",
           {
               "from": "noreply@example.com",
               "to": ["alice@example.com"],
               "subject": "Welcome",
               "text": "Hello via Resend API.",
           },
           headers={"Authorization": "Bearer test-token-placeholder"},
       )
       assert 200 <= status < 300

       smtp_message = EmailMessage()
       smtp_message["Subject"] = "SMTP Hello"
       smtp_message["From"] = "noreply@example.com"
       smtp_message["To"] = "bob@example.com"
       smtp_message.set_content("Hello via plain SMTP.")
       with smtplib.SMTP(maildotnull_inbox.host, maildotnull_inbox.smtp_port) as smtp:
           smtp.send_message(smtp_message)

       messages = maildotnull_inbox.wait_for_messages(2, timeout=5.0)
       assert {message["subject"] for message in messages} == {"Welcome", "SMTP Hello"}

       detail = maildotnull_inbox.get_message(messages[0]["id"])
       assert detail["id"] == messages[0]["id"]

You can also simulate transient provider errors with ``error_testing`` and point third-party SDKs (Resend, SendGrid,
Mailgun, Postmark, Brevo, Mailjet, or Amazon SES v2) at ``provider_base_url`` or ``provider_send_url``:

.. code-block:: python

   from pytest_databases.docker.maildotnull import MailDotNullService

   pytest_plugins = ["pytest_databases.docker.maildotnull"]


   def test_rate_limit_fault_injection(maildotnull_inbox: MailDotNullService) -> None:
       with maildotnull_inbox.error_testing(http="rate-limit"):
           status, _, _ = maildotnull_inbox.send_provider_email(
               "sendgrid",
               {
                   "personalizations": [{"to": [{"email": "user@example.com"}]}],
                   "from": {"email": "noreply@example.com"},
                   "subject": "Rate limit check",
                   "content": [{"type": "text/plain", "value": "Should fail with 429."}],
               },
               headers={"Authorization": "Bearer test-token-placeholder"},
           )
           assert status == 429

Available Fixtures
------------------

* ``maildotnull_image``: Container image (default ``maildotnull/maildotnull:0.1.18``, env ``MAILDOTNULL_IMAGE``).
* ``maildotnull_http_port``: Optional pinned host TCP port for the HTTP UI, REST API, and provider endpoints (env
  ``MAILDOTNULL_HTTP_PORT``).
* ``maildotnull_smtp_port``: Optional pinned host TCP port for plain SMTP (env ``MAILDOTNULL_SMTP_PORT``).
* ``maildotnull_starttls_port``: Optional pinned host TCP port for STARTTLS SMTP (env ``MAILDOTNULL_STARTTLS_PORT``).
* ``maildotnull_smtps_port``: Optional pinned host TCP port for implicit-TLS SMTPS (env ``MAILDOTNULL_SMTPS_PORT``).
* ``maildotnull_service``: Session-scoped :class:`~pytest_databases.docker.maildotnull.MailDotNullService` exposing
  ``host``, ``port`` / ``http_port``, ``smtp_port``, ``starttls_port``, ``smtps_port``, ``web_url``,
  ``endpoint_url``, ``api_url``, ``smtp_url``, ``smtps_url``, ``connection_config``, provider helpers
  (``provider_base_url``, ``provider_send_url``, ``send_provider_email``), REST API helpers (``list_messages``,
  ``get_message``, ``get_attachment``, ``mark_read``, ``delete_message``, ``delete_messages``, ``clear``,
  ``wait_for_messages``), and fault-injection helpers (``get_error_testing``, ``set_error_testing``,
  ``reset_error_testing``, ``error_testing``).
* ``maildotnull_inbox``: Function-scoped handle to ``maildotnull_service`` that resets ``/api/error-testing`` and
  clears ``/api/messages`` before and after each test.
* ``xdist_maildotnull_isolation_level``: ``"server"`` (default) gives each ``pytest-xdist`` worker its own transient
  container (``maildotnull_<worker>``) so inbox clears and fault-injection changes stay isolated; ``"database"`` shares
  a single container across workers.

Parallel Testing (xdist)
------------------------

MailDotNull stores captured emails and ``/api/error-testing`` fault-injection state globally per container, so
``xdist_maildotnull_isolation_level`` defaults to ``"server"``. Under ``pytest -n auto``, every worker receives an
isolated ``maildotnull_<worker>`` container with dynamic host ports so ``maildotnull_inbox`` and
``maildotnull_service.clear()`` are safe across parallel workers. Override the fixture to ``"database"`` to share one
container across workers:

.. code-block:: python

   import pytest
   from pytest_databases.types import XdistIsolationLevel


   @pytest.fixture(scope="session")
   def xdist_maildotnull_isolation_level() -> XdistIsolationLevel:
       return "database"

Service API
-----------

.. automodule:: pytest_databases.docker.maildotnull
   :members:
   :show-inheritance:
