"""Sending the digest emails.

``Sender`` is the seam: the pipeline only calls ``send(...)`` and gets a message id back, so
Microsoft Graph (or anything else) can replace SMTP later. ``SmtpSender`` talks to Office365
SMTP (STARTTLS + login). Configuration comes only from the environment:

    SMTP_SERVER, SMTP_PORT, EMAIL_USERNAME, EMAIL_PASSWORD
    ADMIN_EMAIL        the maintainer: receives the admin/health email, and is the address
                       subscribers are told to write to (see ``admin_email_from_env``)
    DIGEST_DRY_RUN     the kill switch: any truthy value (anything but empty, 0, false, no, off)
                       disables all sending in this process. ``SmtpSender.from_env`` refuses
                       before it reads a credential, and ``send`` refuses before it builds a
                       message or opens a connection, checking the live environment each time,
                       so a sender created earlier is stopped too. Set by ``run --dry-run`` and
                       ``fetch``, and in the investigator CI job; see ``sending_disabled``.

Subscriber addresses are not configuration: they come from the subscriber source.

``SmtpSender.send`` is a one-shot (connect, login, send one message, quit). For many messages
(one per subscriber) use ``with sender.session() as s: s.send(...)``: it logs in once, on the
first message, and reuses that connection. A connection that dropped is re-established (and
logged in again) only *before* a message is started; once ``send_message`` has been called, any
failure is raised as ``SendError`` and the connection is dropped, so a message is never
sent twice. Every message carries ``Auto-Submitted: auto-generated`` and
``X-Auto-Response-Suppress: All`` so out-of-office replies are not triggered.

Error messages name missing or invalid variables, never their values. Every ``SendError`` raised
by ``send`` is scrubbed of the password and of the addresses the message was going to
(``<recipient>``), so a subscriber's address cannot reach a log through an SMTP error text.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import smtplib
import ssl
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import Protocol

logger = logging.getLogger(__name__)

SMTP_TIMEOUT_S = 60
SMTP_ENV_VARS = ("SMTP_SERVER", "SMTP_PORT", "EMAIL_USERNAME", "EMAIL_PASSWORD")
ADMIN_ENV_VAR = "ADMIN_EMAIL"
DRY_RUN_ENV_VAR = "DIGEST_DRY_RUN"
_FALSE_WORDS = frozenset({"0", "false", "no", "off"})

# A deliberately strict address check: one @, no whitespace, no header/structure characters.
_ADDRESS = re.compile(r"^[^@\s,;<>\"'()\[\]\\]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$")


class SendConfigError(ValueError):
    """Sending is not configured correctly (missing/invalid environment variable)."""


class SendError(RuntimeError):
    """The send failed. The message never contains the password."""


class Sender(Protocol):
    def send(self, subject: str, html: str, text: str, recipients: Sequence[str]) -> str:
        """Deliver one message to ``recipients``; return its Message-ID. Raises on failure."""
        ...


class SenderSession(Protocol):
    """What ``SmtpSender.session()`` yields: the same ``send`` as ``Sender``, over one connection."""

    def send(self, subject: str, html: str, text: str, recipients: Sequence[str]) -> str:
        ...


def _require(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise SendConfigError(f"{name} is not set (environment or .env)")
    return value


def sending_disabled(env: Mapping[str, str] | None = None) -> bool:
    """True when DIGEST_DRY_RUN is set to anything but empty, 0, false, no or off (any case)."""
    env = os.environ if env is None else env
    value = (env.get(DRY_RUN_ENV_VAR) or "").strip().lower()
    return bool(value) and value not in _FALSE_WORDS


def _check_address(addr: str, name: str) -> str:
    if not _ADDRESS.match(addr):
        raise SendConfigError(f"{name} contains an invalid email address")
    return addr


def admin_email_from_env(env: Mapping[str, str] | None = None) -> str:
    """ADMIN_EMAIL, validated. The error names the variable, never its value."""
    env = os.environ if env is None else env
    return _check_address(_require(env, ADMIN_ENV_VAR), ADMIN_ENV_VAR)


def _one_line(s: str) -> str:
    return " ".join((s or "").split())


class SmtpSender:
    """Office365-style SMTP: connect, STARTTLS, login, send multipart/alternative messages."""

    def __init__(
        self,
        server: str,
        port: int,
        username: str,
        password: str,
        *,
        timeout: float = SMTP_TIMEOUT_S,
        smtp_factory=None,
    ):
        self.server = server
        self.port = port
        self.username = username
        self._password = password
        self.timeout = timeout
        # Resolved at send time (not bound at import) so tests can guard smtplib.SMTP.
        self._smtp_factory = smtp_factory

    def __repr__(self) -> str:  # never show the password
        return f"SmtpSender(server={self.server!r}, port={self.port}, username={self.username!r})"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, **kw) -> SmtpSender:
        env = os.environ if env is None else env
        if sending_disabled(env):  # first: before any credential is read
            raise SendConfigError(f"{DRY_RUN_ENV_VAR} is set: sending email is disabled")
        server, port_s, username, password = (_require(env, n) for n in SMTP_ENV_VARS)
        try:
            port = int(port_s)
        except ValueError:
            raise SendConfigError("SMTP_PORT must be a number") from None
        if not 0 < port < 65536:
            raise SendConfigError("SMTP_PORT must be between 1 and 65535")
        _check_address(username, "EMAIL_USERNAME")
        return cls(server, port, username, password, **kw)

    # -- helpers ---------------------------------------------------------

    def _scrub(self, text: str, recipients: Sequence[str] = ()) -> str:
        """Remove the password (and the base64 forms AUTH PLAIN/LOGIN would use) and the given
        recipient addresses (case-insensitive, as ``<recipient>``) from text."""
        pw = self._password
        if pw:
            secrets = {
                pw,
                base64.b64encode(pw.encode()).decode(),
                base64.b64encode(f"\0{self.username}\0{pw}".encode()).decode(),
            }
            for sec in sorted(secrets, key=len, reverse=True):
                text = text.replace(sec, "***")
        for addr in sorted({r for r in recipients if r}, key=len, reverse=True):
            text = re.sub(f"<{re.escape(addr)}>", "<recipient>", text, flags=re.IGNORECASE)
            text = re.sub(re.escape(addr), "<recipient>", text, flags=re.IGNORECASE)
        return text

    def _error(self, e: BaseException, recipients: Sequence[str]) -> SendError:
        return SendError(self._scrub(f"{type(e).__name__}: {e}", recipients))

    def build_message(self, subject: str, html: str, text: str, recipients: Sequence[str]) -> EmailMessage:
        if not recipients:
            raise SendError("no recipients")
        for r in recipients:
            if not _ADDRESS.match(r):
                raise SendError("invalid recipient address")
        domain = self.username.rsplit("@", 1)[-1]
        msg = EmailMessage()  # default policy: UTF-8 headers are RFC 2047-encoded as needed
        msg["Subject"] = _one_line(subject)
        msg["From"] = self.username
        msg["To"] = ", ".join(recipients)
        msg["Date"] = format_datetime(datetime.now(UTC))
        msg["Message-ID"] = make_msgid(domain=domain)
        msg["Auto-Submitted"] = "auto-generated"
        msg["X-Auto-Response-Suppress"] = "All"
        msg.set_content(text, subtype="plain", charset="utf-8")
        msg.add_alternative(html, subtype="html", charset="utf-8")
        return msg

    def _connect(self):
        """Open a connection: connect, EHLO, STARTTLS, EHLO, login. Closed again if any step fails."""
        factory = self._smtp_factory or smtplib.SMTP
        smtp = factory(self.server, self.port, timeout=self.timeout)
        try:
            smtp.ehlo()
            smtp.starttls(context=ssl.create_default_context())
            smtp.ehlo()
            smtp.login(self.username, self._password)
        except BaseException:
            _close_quietly(smtp)
            raise
        return smtp

    # -- Sender ------------------------------------------------------------

    @contextmanager
    def session(self) -> Iterator[SmtpSession]:
        """One lazily opened, logged-in connection for many ``send`` calls; quit on exit."""
        sess = SmtpSession(self)
        try:
            yield sess
        finally:
            sess.close()

    def send(self, subject: str, html: str, text: str, recipients: Sequence[str]) -> str:
        """One-shot: a session of one message."""
        with self.session() as sess:
            return sess.send(subject, html, text, recipients)


def _close_quietly(smtp) -> None:
    """Drop a connection without talking to the server (it may be broken); never raises."""
    try:
        smtp.close()
    except Exception as e:  # noqa: BLE001
        logger.debug("closing the SMTP connection failed (%s)", type(e).__name__)


class SmtpSession:
    """Reuses one SMTP connection for many messages. Made by ``SmtpSender.session()``.

    The connection is opened on the first ``send``. Before each later message it is checked with
    NOOP; if that fails the connection is dropped and re-opened once, before the message starts.
    Once ``send_message`` has been called, any exception is raised as ``SendError`` and the
    connection is dropped (the next ``send`` reconnects); the message is never sent again here.
    """

    def __init__(self, sender: SmtpSender):
        self._sender = sender
        self._smtp = None
        self._closed = False

    def __repr__(self) -> str:
        return f"SmtpSession({self._sender!r}, connected={self._smtp is not None})"

    def send(self, subject: str, html: str, text: str, recipients: Sequence[str]) -> str:
        # The live environment, not the one from_env saw: a sender made before the flag was set
        # must still refuse. Nothing below (message, SMTP factory, connection) runs.
        if sending_disabled():
            raise SendError(f"sending is disabled: {DRY_RUN_ENV_VAR} is set")
        if self._closed:
            raise SendError("SMTP session is closed")
        sender = self._sender
        recipients = list(recipients)
        msg = sender.build_message(subject, html, text, recipients)
        try:
            smtp = self._ready()
        except Exception as e:  # noqa: BLE001
            # `from None`: nothing unscrubbed is chained, so nothing unscrubbed reaches a log.
            raise sender._error(e, recipients) from None
        try:
            refused = smtp.send_message(msg, from_addr=sender.username, to_addrs=recipients)
        except Exception as e:  # noqa: BLE001
            self._drop()  # the state of the connection is unknown; the message is not retried
            raise sender._error(e, recipients) from None
        if refused:
            logger.warning("SMTP server refused %d of %d recipient(s)", len(refused), len(recipients))
        logger.info("sent message to %d recipient(s) via %s:%d", len(recipients) - len(refused or {}),
                    sender.server, sender.port)
        return str(msg["Message-ID"])

    def close(self) -> None:
        """QUIT and release the connection. A failing QUIT is logged, never raised. Idempotent."""
        self._closed = True
        smtp, self._smtp = self._smtp, None
        if smtp is None:
            return
        try:
            smtp.quit()
        except Exception as e:  # noqa: BLE001
            logger.warning("SMTP quit failed (%s)", type(e).__name__)
            _close_quietly(smtp)

    def __enter__(self) -> SmtpSession:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- connection management -------------------------------------------------

    def _ready(self):
        """The live connection for the next message: reuse it, or (re)connect once."""
        smtp = self._smtp
        if smtp is not None and not self._alive(smtp):
            logger.info("SMTP connection lost; reconnecting")
            self._drop()
            smtp = None
        if smtp is None:
            smtp = self._smtp = self._sender._connect()
        return smtp

    @staticmethod
    def _alive(smtp) -> bool:
        try:
            resp = smtp.noop()
        except Exception:  # noqa: BLE001  (SMTPServerDisconnected, closed socket, timeout, ...)
            return False
        code = resp[0] if isinstance(resp, tuple) and resp else None
        return not (isinstance(code, int) and code >= 400)  # e.g. 421: the server is closing

    def _drop(self) -> None:
        smtp, self._smtp = self._smtp, None
        if smtp is not None:
            _close_quietly(smtp)
