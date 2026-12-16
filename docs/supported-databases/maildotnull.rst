MailDotNull
===========

Fixtures for `MailDotNull <https://github.com/maildotnull/maildotnull>`_, an HTTP email mock and SMTP test server.
They run the pinned ``maildotnull/maildotnull:0.1.18`` image and default ``HOSTNAME="0.0.0.0"`` so Docker and Podman
can reach every port.

Four container ports map to dynamic host ports:

* ``8025``: HTTP web UI, REST API, and provider send endpoints.
* ``1025``: plain SMTP.
* ``1587``: STARTTLS SMTP.
* ``1465``: implicit-TLS SMTPS.

Startup checks probe the plain SMTP port with ``tcp_port_open`` and send a direct ``GET /api/messages`` request.
Built-in helpers use Python's standard library for inbox inspection, fault injection, and message cleanup. They also
emulate Resend, SendGrid, Mailgun, Postmark, Brevo, Mailjet, and Amazon SES v2, so no extra HTTP or email client is
required.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

Enable the plugin in ``conftest.py``. Inject ``maildotnull_inbox`` for a function-scoped inbox that resets fault settings
and clears messages before and after each test, or inject ``maildotnull_service`` for session scope:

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

Use ``error_testing`` to simulate provider failures. To point an SDK at MailDotNull, pass ``provider_base_url`` or
``provider_send_url`` for Resend, SendGrid, Mailgun, Postmark, Brevo, Mailjet, or Amazon SES v2:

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

* ``maildotnull_image``: Container image (default: ``"maildotnull/maildotnull:0.1.18"``, env ``MAILDOTNULL_IMAGE``).
* ``maildotnull_http_port``: Optional pinned host TCP port for HTTP UI, REST API, and provider endpoints (env
  ``MAILDOTNULL_HTTP_PORT``). Ignored under xdist ``"server"`` isolation.
* ``maildotnull_smtp_port``: Optional pinned host TCP port for plain SMTP (env ``MAILDOTNULL_SMTP_PORT``). Ignored
  under xdist ``"server"`` isolation.
* ``maildotnull_starttls_port``: Optional pinned host TCP port for STARTTLS SMTP (env ``MAILDOTNULL_STARTTLS_PORT``).
  Ignored under xdist ``"server"`` isolation.
* ``maildotnull_smtps_port``: Optional pinned host TCP port for implicit-TLS SMTPS (env ``MAILDOTNULL_SMTPS_PORT``).
  Ignored under xdist ``"server"`` isolation.
* ``maildotnull_service``: Session-scoped :class:`~pytest_databases.docker.maildotnull.MailDotNullService` with
  connection fields, URLs, and helpers:

  * Connection fields: ``host``, ``port`` (aliased as ``http_port``), ``smtp_port``, ``starttls_port``, ``smtps_port``,
    ``container``, and ``connection_config``.
  * URLs: ``web_url``, ``endpoint_url``, ``api_url``, ``smtp_url``, and ``smtps_url``.
  * Provider helpers: ``provider_base_url``, ``provider_send_url``, and ``send_provider_email``.
  * REST helpers: ``list_messages``, ``get_message``, ``get_attachment``, ``mark_read``, ``delete_message``,
    ``delete_messages``, ``clear``, and ``wait_for_messages``.
  * Fault-injection helpers: ``get_error_testing``, ``set_error_testing``, ``reset_error_testing``, and
    ``error_testing``.

* ``maildotnull_inbox``: Function-scoped handle to ``maildotnull_service`` that resets ``/api/error-testing`` and
  clears ``/api/messages`` before and after each test.
* ``xdist_maildotnull_isolation_level``: Defaults to ``"server"`` so each ``pytest-xdist`` worker gets its own
  transient ``maildotnull_<worker>`` container. Use ``"database"`` to share one container across workers.

Parallel Testing (xdist)
------------------------

MailDotNull stores emails and fault-injection state globally in each container, so
``xdist_maildotnull_isolation_level`` defaults to ``"server"``. Under ``pytest -n auto``, each worker gets its own
``maildotnull_<worker>`` container with dynamic host ports. Clearing the inbox or toggling faults never affects another
worker. Override the fixture to ``"database"`` to share one container:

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
