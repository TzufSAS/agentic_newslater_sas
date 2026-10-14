"""Sending the digest by email.

``Sender`` is the seam: the pipeline only calls ``send(...)`` and gets a message id back, so
Microsoft Graph (or anything else) can replace SMTP later. ``SmtpSender`` talks to Office365
SMTP (STARTTLS + login). Configuration comes only from the environment:

    SMTP_SERVER, SMTP_PORT, EMAIL_USERNAME, EMAIL_PASSWORD, EMAIL_RECIPIENTS (comma-separated)

Error messages name missing or invalid variables, never their values, and the password is
scrubbed from every error raised by ``send``.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import smtplib
import ssl
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import Protocol

logger = logging.getLogger(__name__)

SMTP_TIMEOUT_S = 60
SMTP_ENV_VARS = ("SMTP_SERVER", "SMTP_PORT", "EMAIL_USERNAME", "EMAIL_PASSWORD")
RECIPIENTS_ENV_VAR = "EMAIL_RECIPIENTS"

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


def _require(env: Mapping[str, str], name: str) -> str:
    value = (env.get(name) or "").strip()
    if not value:
        raise SendConfigError(f"{name} is not set (environment or .env)")
    return value


def _check_address(addr: str, name: str) -> str:
    if not _ADDRESS.match(addr):
        raise SendConfigError(f"{name} contains an invalid email address")
    return addr


def recipients_from_env(env: Mapping[str, str] | None = None) -> list[str]:
    """EMAIL_RECIPIENTS split on commas, stripped, de-duplicated (order kept)."""
    env = os.environ if env is None else env
    raw = _require(env, RECIPIENTS_ENV_VAR)
    out: list[str] = []
    for part in raw.split(","):
        addr = part.strip()
        if addr and addr.lower() not in {a.lower() for a in out}:
            out.append(_check_address(addr, RECIPIENTS_ENV_VAR))
    if not out:
        raise SendConfigError(f"{RECIPIENTS_ENV_VAR} has no addresses")
    return out


def _one_line(s: str) -> str:
    return " ".join((s or "").split())


class SmtpSender:
    """Office365-style SMTP: connect, STARTTLS, login, send one multipart/alternative message."""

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

    def _scrub(self, text: str) -> str:
        """Remove the password (and the base64 forms AUTH PLAIN/LOGIN would use) from text."""
        pw = self._password
        if not pw:
            return text
        secrets = {
            pw,
            base64.b64encode(pw.encode()).decode(),
            base64.b64encode(f"\0{self.username}\0{pw}".encode()).decode(),
        }
        for s in sorted(secrets, key=len, reverse=True):
            text = text.replace(s, "***")
        return text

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
        msg.set_content(text, subtype="plain", charset="utf-8")
        msg.add_alternative(html, subtype="html", charset="utf-8")
        return msg

    # -- Sender ------------------------------------------------------------

    def send(self, subject: str, html: str, text: str, recipients: Sequence[str]) -> str:
        msg = self.build_message(subject, html, text, recipients)
        factory = self._smtp_factory or smtplib.SMTP
        try:
            with factory(self.server, self.port, timeout=self.timeout) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                smtp.login(self.username, self._password)
                refused = smtp.send_message(msg, from_addr=self.username, to_addrs=list(recipients))
        except Exception as e:  # noqa: BLE001
            # `from None`: the original exception (and its traceback) is not chained, so
            # nothing unscrubbed reaches a log.
            raise SendError(self._scrub(f"{type(e).__name__}: {e}")) from None
        if refused:
            logger.warning("SMTP server refused %d of %d recipient(s)", len(refused), len(recipients))
        logger.info("sent message to %d recipient(s) via %s:%d", len(recipients) - len(refused or {}),
                    self.server, self.port)
        return str(msg["Message-ID"])
