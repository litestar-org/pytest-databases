Mailpit
=======

Fixtures for `Mailpit <https://mailpit.axllent.org/>`_, a local SMTP catcher and email testing server. They run the
official ``axllent/mailpit:latest`` image and map the SMTP port (``1025``) and HTTP port (``8025``) to dynamic host
ports.

Startup checks open a TCP connection to the SMTP port and send a direct HTTP request to ``/readyz``, falling back to
``/api/v1/info`` on older images. Built-in helpers list, search, inspect, wait for, and clear messages using Python's
standard library. You do not need an extra SMTP or HTTP client package.

Installation
------------

.. code-block:: bash

   pip install pytest-databases

Usage Example
-------------

Enable the plugin in ``conftest.py``. Inject ``mailpit_inbox`` for a function-scoped inbox that clears before and after
each test, or inject ``mailpit_service`` for session scope:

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

* ``mailpit_image``: Container image (default: ``"axllent/mailpit:latest"``, env ``MAILPIT_IMAGE``).
* ``mailpit_smtp_port``: Optional pinned host TCP port for SMTP (env ``MAILPIT_SMTP_PORT``). Ignored under xdist
  ``"server"`` isolation.
* ``mailpit_http_port``: Optional pinned host TCP port for HTTP UI and API (env ``MAILPIT_HTTP_PORT``). Ignored under
  xdist ``"server"`` isolation.
* ``mailpit_service``: Session-scoped :class:`~pytest_databases.docker.mailpit.MailpitService` with connection fields,
  URLs, and REST helpers:

  * Connection fields: ``host``, ``port`` (aliased as ``smtp_port``), ``http_port``, ``container``, and
    ``connection_config``.
  * URLs: ``smtp_url``, ``web_url``, and ``api_url``.
  * REST helpers: ``info``, ``list_messages``, ``search_messages``, ``get_message``, ``get_message_headers``,
    ``get_message_raw``, ``delete_messages``, ``clear``, and ``wait_for_messages``.

* ``mailpit_inbox``: Function-scoped handle to ``mailpit_service`` that clears captured messages before and after each
  test.
* ``xdist_mailpit_isolation_level``: Defaults to ``"server"`` so each ``pytest-xdist`` worker gets its own transient
  ``mailpit_<worker>`` container. Use ``"database"`` to share one container across workers.

Parallel Testing (xdist)
------------------------

Mailpit keeps captured emails in one global inbox, so ``xdist_mailpit_isolation_level`` defaults to ``"server"``. Under
``pytest -n auto``, each worker gets its own ``mailpit_<worker>`` container with dynamic host ports. Clearing messages
with ``mailpit_inbox`` or ``mailpit_service.clear()`` never removes another worker's mail. Override the fixture to
``"database"`` to share one container:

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
