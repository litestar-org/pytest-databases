Mailpit
=======

Clientless `Mailpit <https://mailpit.axllent.org/>`_ SMTP and email testing container fixtures using the official
``axllent/mailpit:latest`` image. Both the SMTP catcher port (``1025``) and the HTTP web UI / REST API port (``8025``)
are exposed on dynamic host ports.

Readiness is verified with a standard-library TCP probe on the SMTP port paired with a proxy-free HTTP check against
``/readyz`` (falling back to ``/api/v1/info``). Built-in helpers for listing, searching, inspecting, waiting on, and
clearing captured messages use Python's standard library, so no third-party SMTP or HTTP client is required in the base
package.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

Enable the plugin in ``conftest.py`` and inject ``mailpit_inbox`` (function-scoped, cleared before and after each test)
or ``mailpit_service`` (session-scoped):

.. code-block:: python

   import smtplib
   from email.message import EmailMessage

   from pytest_databases.docker.mailpit import MailpitService

   pytest_plugins = ["pytest_databases.docker.mailpit"]


   def test_send_email(mailpit_inbox: MailpitService) -> None:
       message = EmailMessage()
       message["Subject"] = "Welcome"
       message["From"] = "noreply@example.com"
       message["To"] = "user@example.com"
       message.set_content("Hello from Mailpit.")

       with smtplib.SMTP(mailpit_inbox.host, mailpit_inbox.port) as smtp:
           smtp.send_message(message)

       messages = mailpit_inbox.list_messages()
       assert len(messages) == 1
       detail = mailpit_inbox.get_message(messages[0]["ID"])
       assert detail["Subject"] == "Welcome"
       assert "Hello from Mailpit." in detail["Text"]

With ``litestar-email``:

.. code-block:: python

   from litestar_email import EmailConfig, EmailMessage, SMTPConfig
   from pytest_databases.docker.mailpit import MailpitService

   pytest_plugins = ["pytest_databases.docker.mailpit"]


   async def test_litestar_email_smtp(mailpit_inbox: MailpitService) -> None:
       config = EmailConfig(
           backend=SMTPConfig(**mailpit_inbox.connection_config),
           from_email="noreply@example.com",
       )
       async with config.provide_service() as mailer:
           sent = await mailer.send_message(
               EmailMessage(
                   subject="Password reset",
                   body="Reset your password.",
                   to=["user@example.com"],
               ),
           )
       assert sent == 1
       captured = mailpit_inbox.search_messages("to:user@example.com")
       assert len(captured) == 1

Available Fixtures
------------------

* ``mailpit_image``: Container image (default ``axllent/mailpit:latest``, env ``MAILPIT_IMAGE``).
* ``mailpit_smtp_port``: Optional pinned host TCP port for SMTP (env ``MAILPIT_SMTP_PORT``).
* ``mailpit_http_port``: Optional pinned host TCP port for HTTP UI/API (env ``MAILPIT_HTTP_PORT``).
* ``mailpit_service``: Session-scoped :class:`~pytest_databases.docker.mailpit.MailpitService` exposing ``host``,
  ``port`` / ``smtp_port``, ``http_port``, ``smtp_url``, ``web_url``, ``api_url``, ``connection_config``, and REST API
  helpers (``info``, ``list_messages``, ``search_messages``, ``get_message``, ``get_message_headers``,
  ``get_message_raw``, ``delete_messages``, ``clear``, ``wait_for_messages``).
* ``mailpit_inbox``: Function-scoped handle to ``mailpit_service`` that clears all captured messages before and after
  each test.
* ``xdist_mailpit_isolation_level``: ``"server"`` (default) gives each ``pytest-xdist`` worker its own transient
  container (``mailpit_<worker>``) so inbox clearing never removes another worker's emails; ``"database"`` shares a
  single container across workers.

Parallel Testing (xdist)
------------------------

Mailpit stores captured emails in a single global inbox, so ``xdist_mailpit_isolation_level`` defaults to ``"server"``.
Under ``pytest -n auto``, every worker receives an isolated ``mailpit_<worker>`` container with dynamic host ports so
``mailpit_inbox`` and ``mailpit_service.clear()`` are safe across parallel workers. Override the fixture to
``"database"`` to share one container across workers:

.. code-block:: python

   import pytest
   from pytest_databases.types import XdistIsolationLevel


   @pytest.fixture(scope="session")
   def xdist_mailpit_isolation_level() -> XdistIsolationLevel:
       return "database"

Service API
-----------

.. automodule:: pytest_databases.docker.mailpit
   :members:
   :show-inheritance:
