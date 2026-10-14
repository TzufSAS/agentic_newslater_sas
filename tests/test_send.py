"""SmtpSender against a fake smtplib.SMTP: no network, ever."""
import base64
import email
import logging
import smtplib
from email import policy

import pytest

from digest.send import SendConfigError, SendError, SmtpSender, recipients_from_env

PASSWORD = "s3cret-Pa55word!"
USER = "digest@example.com"
SUBJECT = "SAS digest · Mon 2 Mar · 3 new · ⚠ 1 source issue"


class FakeSMTP:
    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, fail_at=None, error=None, refused=None):
        self.calls = [("connect", host, port, timeout)]
        self.fail_at, self.error, self.refused = fail_at, error, refused or {}
        self.sent = None
        FakeSMTP.instances.append(self)

    def _step(self, name, *args):
        self.calls.append((name, *args))
        if self.fail_at == name:
            raise self.error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append(("quit",))

    def ehlo(self):
        self._step("ehlo")

    def starttls(self, context=None):
        assert context is not None
        self._step("starttls")

    def login(self, user, password):
        self._step("login", user, password)

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self._step("send_message", from_addr, tuple(to_addrs))
        self.sent = msg
        return self.refused


def factory(**kw):
    FakeSMTP.instances.clear()

    def make(host, port, timeout=None):
        return FakeSMTP(host, port, timeout, **kw)

    return make


def sender(**kw) -> SmtpSender:
    return SmtpSender("smtp.office365.com", 587, USER, PASSWORD, smtp_factory=factory(**kw))


def test_starttls_login_send_order_and_return_value():
    s = sender()
    mid = s.send(SUBJECT, "<p>héllo</p>", "héllo", ["a@example.com", "b@example.org"])
    smtp = FakeSMTP.instances[0]
    assert [c[0] for c in smtp.calls] == ["connect", "ehlo", "starttls", "ehlo", "login", "send_message", "quit"]
    assert smtp.calls[0] == ("connect", "smtp.office365.com", 587, 60)
    assert smtp.calls[4] == ("login", USER, PASSWORD)
    assert smtp.calls[5] == ("send_message", USER, ("a@example.com", "b@example.org"))
    assert mid == smtp.sent["Message-ID"] and mid.startswith("<") and mid.endswith("@example.com>")


def test_mime_is_multipart_alternative_with_utf8_subject():
    s = sender()
    s.send(SUBJECT, "<p>Top picks · ✓</p>", "Top picks · ✓", ["a@example.com"])
    raw = FakeSMTP.instances[0].sent.as_bytes()
    assert b"=?utf-8?" in raw  # the non-ASCII subject is RFC 2047-encoded on the wire
    msg = email.message_from_bytes(raw, policy=policy.default)
    assert msg.get_content_type() == "multipart/alternative"
    parts = list(msg.iter_parts())
    assert [p.get_content_type() for p in parts] == ["text/plain", "text/html"]
    assert parts[0].get_content().strip() == "Top picks · ✓"
    assert parts[1].get_content().strip() == "<p>Top picks · ✓</p>"
    assert all(p.get_content_charset() == "utf-8" for p in parts)
    assert str(msg["Subject"]) == SUBJECT
    assert msg["From"] == USER and msg["To"] == "a@example.com"
    assert msg["Date"] and msg["Message-ID"]


def test_subject_newlines_are_collapsed():
    msg = sender().build_message("a\r\nBcc: x@evil.com", "h", "t", ["a@example.com"])
    assert msg["Subject"] == "a Bcc: x@evil.com" and msg["Bcc"] is None


@pytest.mark.parametrize("step", ["connect", "starttls", "login", "send_message"])
def test_password_never_in_error(step):
    leak = f"auth failed for {USER}:{PASSWORD} / {base64.b64encode(PASSWORD.encode()).decode()}"
    err = smtplib.SMTPAuthenticationError(535, leak.encode())
    if step == "connect":
        def make(host, port, timeout=None):
            raise OSError(leak)
        s = SmtpSender("smtp.office365.com", 587, USER, PASSWORD, smtp_factory=make)
    else:
        s = sender(fail_at=step, error=err)
    with pytest.raises(SendError) as ei:
        s.send(SUBJECT, "h", "t", ["a@example.com"])
    text = str(ei.value)
    assert PASSWORD not in text and base64.b64encode(PASSWORD.encode()).decode() not in text
    assert "***" in text
    assert ei.value.__cause__ is None and ei.value.__suppress_context__  # original not chained
    assert PASSWORD not in repr(s)


def test_partial_refusal_is_success_and_logged(caplog):
    with caplog.at_level(logging.WARNING):
        mid = sender(refused={"b@example.org": (550, b"no")}).send(SUBJECT, "h", "t", ["a@example.com", "b@example.org"])
    assert mid
    assert "refused 1 of 2" in caplog.text


def test_invalid_recipient_rejected_before_connecting():
    s = sender()
    with pytest.raises(SendError):
        s.send(SUBJECT, "h", "t", ["not an address"])
    with pytest.raises(SendError):
        s.send(SUBJECT, "h", "t", [])
    assert FakeSMTP.instances == []


ENV = {
    "SMTP_SERVER": "smtp.office365.com",
    "SMTP_PORT": "587",
    "EMAIL_USERNAME": USER,
    "EMAIL_PASSWORD": PASSWORD,
    "EMAIL_RECIPIENTS": "a@example.com",
}


def test_from_env():
    s = SmtpSender.from_env(ENV)
    assert (s.server, s.port, s.username, s.timeout) == ("smtp.office365.com", 587, USER, 60)


@pytest.mark.parametrize("name", ["SMTP_SERVER", "SMTP_PORT", "EMAIL_USERNAME", "EMAIL_PASSWORD"])
def test_from_env_missing_variable_named(name):
    env = {k: v for k, v in ENV.items() if k != name}
    with pytest.raises(SendConfigError, match=f"^{name} is not set"):
        SmtpSender.from_env(env)
    with pytest.raises(SendConfigError, match=f"^{name} is not set"):
        SmtpSender.from_env({**env, name: "   "})


@pytest.mark.parametrize("port", ["abc", "0", "70000"])
def test_from_env_bad_port_does_not_echo_value(port):
    with pytest.raises(SendConfigError, match="SMTP_PORT") as ei:
        SmtpSender.from_env({**ENV, "SMTP_PORT": port})
    assert port not in str(ei.value)


def test_recipients_from_env():
    assert recipients_from_env({"EMAIL_RECIPIENTS": " a@example.com, b@example.org ,,A@example.com"}) == [
        "a@example.com", "b@example.org"]
    with pytest.raises(SendConfigError, match="^EMAIL_RECIPIENTS is not set"):
        recipients_from_env({})
    with pytest.raises(SendConfigError, match="EMAIL_RECIPIENTS has no addresses"):
        recipients_from_env({"EMAIL_RECIPIENTS": " , "})
    bad = "a@example.com\nBcc: evil@example.com"
    with pytest.raises(SendConfigError, match="invalid email address") as ei:
        recipients_from_env({"EMAIL_RECIPIENTS": bad})
    assert "evil" not in str(ei.value)


def test_default_factory_is_resolved_at_send_time():
    # conftest replaces smtplib.SMTP with a guard; SmtpSender must pick that up, proving
    # a test can never reach a real server through the default factory.
    s = SmtpSender.from_env(ENV)
    with pytest.raises(SendError, match="AssertionError: tests must not open a real SMTP"):
        s.send(SUBJECT, "h", "t", ["a@example.com"])
