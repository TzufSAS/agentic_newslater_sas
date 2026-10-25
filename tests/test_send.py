"""SmtpSender (one-shot and session) against a fake smtplib.SMTP: no network, ever."""
import base64
import email
import logging
import os
import smtplib
from email import policy

import pytest

from digest.send import DRY_RUN_ENV_VAR, SendConfigError, SendError, SmtpSender, admin_email_from_env, sending_disabled

PASSWORD = "s3cret-Pa55word!"
USER = "digest@example.com"
SUBJECT = "SAS digest · Mon 2 Mar · 3 new · ⚠ 1 source issue"


class FakeSMTP:
    """A scripted smtplib.SMTP. `fail_at` names a step that raises `error`; `noop_error` makes
    the NOOP liveness check raise; `noop_reply` is what it returns otherwise."""

    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None, fail_at=None, error=None, refused=None):
        self.calls = [("connect", host, port, timeout)]
        self.fail_at, self.error, self.refused = fail_at, error, refused or {}
        self.noop_error, self.noop_reply = None, (250, b"OK")
        self.sent = None
        FakeSMTP.instances.append(self)

    def _step(self, name, *args):
        self.calls.append((name, *args))
        if self.fail_at == name:
            raise self.error

    def names(self):
        return [c[0] for c in self.calls]

    def ehlo(self):
        self._step("ehlo")

    def starttls(self, context=None):
        assert context is not None
        self._step("starttls")

    def login(self, user, password):
        self._step("login", user, password)

    def noop(self):
        self.calls.append(("noop",))
        if self.noop_error is not None:
            raise self.noop_error
        return self.noop_reply

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self._step("send_message", from_addr, tuple(to_addrs))
        self.sent = msg
        return self.refused

    def quit(self):
        self._step("quit")

    def close(self):
        self.calls.append(("close",))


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
    assert "example.org" not in caplog.text and "a@example.com" not in caplog.text  # counts only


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


def test_default_factory_is_resolved_at_send_time():
    # conftest replaces smtplib.SMTP with a guard; SmtpSender must pick that up, proving
    # a test can never reach a real server through the default factory.
    s = SmtpSender.from_env(ENV)
    with pytest.raises(SendError, match="AssertionError: tests must not open a real SMTP"):
        s.send(SUBJECT, "h", "t", ["a@example.com"])


# -- headers ---------------------------------------------------------------------


def test_auto_headers_on_every_message():
    s = sender()
    msg = s.build_message(SUBJECT, "<p>h</p>", "h", ["a@example.com"])
    assert msg["Auto-Submitted"] == "auto-generated"
    assert msg["X-Auto-Response-Suppress"] == "All"
    s.send(SUBJECT, "<p>h</p>", "h", ["a@example.com"])
    wire = email.message_from_bytes(FakeSMTP.instances[0].sent.as_bytes(), policy=policy.default)
    assert wire["Auto-Submitted"] == "auto-generated" and wire["X-Auto-Response-Suppress"] == "All"


# -- ADMIN_EMAIL -----------------------------------------------------------------


def test_admin_email_from_env():
    assert admin_email_from_env({"ADMIN_EMAIL": "  admin@example.com "}) == "admin@example.com"


@pytest.mark.parametrize("env", [{}, {"ADMIN_EMAIL": "   "}, {"ADMIN_EMAIL": ""}])
def test_admin_email_missing(env):
    with pytest.raises(SendConfigError) as ei:
        admin_email_from_env(env)
    assert str(ei.value) == "ADMIN_EMAIL is not set (environment or .env)"


@pytest.mark.parametrize("bad", ["not-an-address", "a@b", "a@example.com, b@example.org",
                                 "a@example.com\nBcc: evil@example.com", "<a@example.com>"])
def test_admin_email_invalid_does_not_echo_value(bad):
    with pytest.raises(SendConfigError) as ei:
        admin_email_from_env({"ADMIN_EMAIL": bad})
    assert str(ei.value) == "ADMIN_EMAIL contains an invalid email address"
    assert "example" not in str(ei.value) and "evil" not in str(ei.value)


def test_admin_email_reads_the_real_environment_by_default(monkeypatch):
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.com")
    assert admin_email_from_env() == "admin@example.com"
    monkeypatch.delenv("ADMIN_EMAIL")
    with pytest.raises(SendConfigError, match="^ADMIN_EMAIL is not set"):
        admin_email_from_env()


# -- sessions --------------------------------------------------------------------

TO = ["a@example.com"]


def test_session_reuses_one_connection_for_three_messages():
    s = sender()
    with s.session() as sess:
        assert FakeSMTP.instances == []  # lazy: nothing opened before the first message
        ids = [sess.send(f"{SUBJECT} {i}", f"<p>{i}</p>", str(i), [f"u{i}@example.com"]) for i in range(3)]
    assert len(FakeSMTP.instances) == 1
    smtp = FakeSMTP.instances[0]
    assert smtp.names() == ["connect", "ehlo", "starttls", "ehlo", "login",
                            "send_message", "noop", "send_message", "noop", "send_message", "quit"]
    assert smtp.names().count("login") == 1
    assert [c[2] for c in smtp.calls if c[0] == "send_message"] == [
        ("u0@example.com",), ("u1@example.com",), ("u2@example.com",)]
    assert len(set(ids)) == 3 and all(i.startswith("<") for i in ids)


def test_session_without_messages_never_connects():
    s = sender()
    with s.session():
        pass
    assert FakeSMTP.instances == []


def test_session_message_ids_match_the_wire_message():
    with sender().session() as sess:
        mid = sess.send(SUBJECT, "<p>h</p>", "h", TO)
    assert mid == FakeSMTP.instances[0].sent["Message-ID"]


def test_session_reconnects_when_noop_says_disconnected():
    s = sender()
    with s.session() as sess:
        sess.send(SUBJECT, "h", "t", ["a@example.com"])
        FakeSMTP.instances[0].noop_error = smtplib.SMTPServerDisconnected("please run connect() first")
        mid = sess.send(SUBJECT, "h", "t", ["b@example.org"])
        sess.send(SUBJECT, "h", "t", ["c@example.com"])
    first, second = FakeSMTP.instances
    assert len(FakeSMTP.instances) == 2
    assert first.names() == ["connect", "ehlo", "starttls", "ehlo", "login", "send_message", "noop", "close"]
    assert second.names() == ["connect", "ehlo", "starttls", "ehlo", "login",
                              "send_message", "noop", "send_message", "quit"]
    assert second.calls[4] == ("login", USER, PASSWORD)
    assert [c[2] for c in second.calls if c[0] == "send_message"][0] == ("b@example.org",)
    assert mid  # the message went out, once, on the new connection


def test_session_reconnects_when_noop_reports_a_closing_server():
    s = sender()
    with s.session() as sess:
        sess.send(SUBJECT, "h", "t", TO)
        FakeSMTP.instances[0].noop_reply = (421, b"4.4.2 closing")
        sess.send(SUBJECT, "h", "t", TO)
    assert len(FakeSMTP.instances) == 2
    assert FakeSMTP.instances[0].names().count("send_message") == 1
    assert FakeSMTP.instances[1].names().count("send_message") == 1


def test_session_reconnect_is_tried_once_per_message_and_lazily_again_later():
    attempts = []
    good = factory()

    def make(host, port, timeout=None):
        attempts.append(1)
        if len(attempts) == 2:  # the reconnect of message 2 fails
            raise OSError(f"connect to {host} failed")
        return good(host, port, timeout)

    s = SmtpSender("smtp.office365.com", 587, USER, PASSWORD, smtp_factory=make)
    with s.session() as sess:
        sess.send(SUBJECT, "h", "t", TO)
        FakeSMTP.instances[0].noop_error = smtplib.SMTPServerDisconnected("gone")
        with pytest.raises(SendError, match="OSError: connect to smtp.office365.com failed"):
            sess.send(SUBJECT, "h", "t", TO)
        assert len(attempts) == 2  # one reconnect attempt, no retry loop
        sess.send(SUBJECT, "h", "t", TO)  # the next message connects again
    assert len(attempts) == 3
    assert FakeSMTP.instances[0].names().count("send_message") == 1
    assert FakeSMTP.instances[1].names().count("send_message") == 1


@pytest.mark.parametrize("error", [
    smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
    smtplib.SMTPDataError(554, b"transaction failed"),
    TimeoutError("timed out"),
])
def test_session_never_resends_after_send_message_failed(error):
    s = sender()
    with s.session() as sess:
        sess.send(SUBJECT, "h", "t", ["a@example.com"])
        first = FakeSMTP.instances[0]
        first.fail_at, first.error = "send_message", error
        with pytest.raises(SendError, match=type(error).__name__):
            sess.send(SUBJECT, "h", "t", ["b@example.org"])
        # the failed message was attempted exactly once, and nothing was opened to retry it
        assert first.names().count("send_message") == 2
        assert len(FakeSMTP.instances) == 1
        assert first.names()[-1] == "close"  # dropped, not quit
        # the next message reconnects (login again) and goes out normally
        sess.send(SUBJECT, "h", "t", ["c@example.com"])
    assert len(FakeSMTP.instances) == 2
    second = FakeSMTP.instances[1]
    assert second.names() == ["connect", "ehlo", "starttls", "ehlo", "login", "send_message", "quit"]
    assert second.calls[5][2] == ("c@example.com",)
    assert first.names().count("send_message") == 2


def test_session_login_failure_is_a_send_error_and_the_next_message_retries():
    attempts = []
    good = factory()

    def make(host, port, timeout=None):
        attempts.append(1)
        smtp = good(host, port, timeout)
        if len(attempts) == 1:
            smtp.fail_at, smtp.error = "login", smtplib.SMTPAuthenticationError(535, b"bad login")
        return smtp

    s = SmtpSender("smtp.office365.com", 587, USER, PASSWORD, smtp_factory=make)
    with s.session() as sess:
        with pytest.raises(SendError, match="SMTPAuthenticationError"):
            sess.send(SUBJECT, "h", "t", TO)
        assert FakeSMTP.instances[0].names()[-1] == "close"  # half-open connection released
        sess.send(SUBJECT, "h", "t", TO)
    assert len(attempts) == 2


def test_session_rejects_bad_recipients_before_connecting_and_stays_usable():
    s = sender()
    with s.session() as sess:
        with pytest.raises(SendError):
            sess.send(SUBJECT, "h", "t", ["not an address"])
        with pytest.raises(SendError):
            sess.send(SUBJECT, "h", "t", [])
        assert FakeSMTP.instances == []
        sess.send(SUBJECT, "h", "t", TO)
    assert len(FakeSMTP.instances) == 1


def test_session_send_after_exit_is_refused():
    s = sender()
    with s.session() as sess:
        sess.send(SUBJECT, "h", "t", TO)
    with pytest.raises(SendError, match="closed"):
        sess.send(SUBJECT, "h", "t", TO)
    assert len(FakeSMTP.instances) == 1


def test_session_quit_error_is_logged_not_raised(caplog):
    s = sender(fail_at="quit", error=smtplib.SMTPResponseException(451, b"quit " + PASSWORD.encode()))
    with caplog.at_level(logging.WARNING):
        with s.session() as sess:
            mid = sess.send(SUBJECT, "h", "t", TO)
    assert mid
    assert "SMTP quit failed" in caplog.text and PASSWORD not in caplog.text
    assert FakeSMTP.instances[0].names()[-2:] == ["quit", "close"]


def test_session_quit_error_does_not_mask_the_callers_exception():
    s = sender(fail_at="quit", error=smtplib.SMTPServerDisconnected("gone"))
    with pytest.raises(KeyError, match="boom"):
        with s.session() as sess:
            sess.send(SUBJECT, "h", "t", TO)
            raise KeyError("boom")


def test_session_partial_refusal_is_success_and_logs_counts_only(caplog):
    s = sender(refused={"b@example.org": (550, b"no such user b@example.org")})
    with caplog.at_level(logging.INFO):
        with s.session() as sess:
            mid = sess.send(SUBJECT, "h", "t", ["a@example.com", "b@example.org"])
    assert mid and "refused 1 of 2" in caplog.text
    assert "example.org" not in caplog.text and "example.com" not in caplog.text


def test_one_shot_quit_error_after_a_good_send_is_not_a_failure():
    s = sender(fail_at="quit", error=smtplib.SMTPServerDisconnected("gone"))
    assert s.send(SUBJECT, "h", "t", TO)  # the message was delivered; no SendError


def test_one_shot_opens_a_connection_per_call():
    s = sender()
    s.send(SUBJECT, "h", "t", TO)
    first = FakeSMTP.instances[0]
    s.send(SUBJECT, "h", "t", TO)
    assert len(FakeSMTP.instances) == 2 and "noop" not in first.names()


# -- recipient scrubbing ---------------------------------------------------------

SCRUB_TO = ["Alice.Smith@Example.com", "bob@example.org"]


def _scrub_errors():
    refused = smtplib.SMTPRecipientsRefused({
        "Alice.Smith@Example.com": (550, b"5.1.1 <alice.smith@example.com>: user unknown"),
        "bob@example.org": (550, b"5.1.1 mailbox BOB@EXAMPLE.ORG unavailable"),
    })
    generic = RuntimeError(f"relay denied for {SCRUB_TO[0]} and <{SCRUB_TO[1]}> using {PASSWORD}")
    return {"refused": refused, "generic": generic}


@pytest.mark.parametrize("kind", ["refused", "generic"])
@pytest.mark.parametrize("mode", ["session", "one-shot"])
@pytest.mark.parametrize("step", ["send_message", "login"])
def test_send_error_hides_recipients_and_password(kind, mode, step):
    s = sender(fail_at=step, error=_scrub_errors()[kind])
    with pytest.raises(SendError) as ei:
        if mode == "session":
            with s.session() as sess:
                sess.send(SUBJECT, "h", "t", SCRUB_TO)
        else:
            s.send(SUBJECT, "h", "t", SCRUB_TO)
    text = str(ei.value)
    low = text.lower()
    assert "alice" not in low and "bob" not in low and "example.com" not in low and "example.org" not in low
    assert PASSWORD not in text
    assert "<recipient>" in text and "<<recipient>>" not in text
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


def test_send_error_hides_recipients_when_connecting_fails():
    def make(host, port, timeout=None):
        raise OSError(f"cannot reach {host} for bob@example.org")

    s = SmtpSender("smtp.office365.com", 587, USER, PASSWORD, smtp_factory=make)
    with pytest.raises(SendError) as ei:
        s.send(SUBJECT, "h", "t", ["Bob@Example.org"])
    assert "bob@example.org" not in str(ei.value).lower() and "<recipient>" in str(ei.value)
    assert "smtp.office365.com" in str(ei.value)  # only addresses are scrubbed, not the host


def test_send_error_keeps_the_rest_of_the_text():
    s = sender(fail_at="send_message", error=smtplib.SMTPDataError(554, b"rejected by policy for a@example.com"))
    with pytest.raises(SendError) as ei:
        s.send(SUBJECT, "h", "t", ["a@example.com"])
    assert str(ei.value).startswith("SMTPDataError: (554, b'rejected by policy for <recipient>')")


# -- DIGEST_DRY_RUN: the kill switch ------------------------------------------------


@pytest.mark.parametrize("value", ["1", "true", "TRUE", " yes ", "on", "dry"])
def test_from_env_refuses_when_dry_run_is_set(value):
    with pytest.raises(SendConfigError, match="DIGEST_DRY_RUN") as ei:
        SmtpSender.from_env({**ENV, "DIGEST_DRY_RUN": value})
    assert str(ei.value) == "DIGEST_DRY_RUN is set: sending email is disabled"
    assert PASSWORD not in str(ei.value) and USER not in str(ei.value)


def test_from_env_checks_the_switch_before_reading_any_credential():
    # no credentials at all: the refusal is still about the switch, not about a missing variable
    with pytest.raises(SendConfigError, match="^DIGEST_DRY_RUN is set"):
        SmtpSender.from_env({"DIGEST_DRY_RUN": "1"})


@pytest.mark.parametrize("value", ["", "  ", "0", "false", "False", "no", "OFF"])
def test_from_env_does_not_refuse_when_dry_run_is_falsy(value):
    s = SmtpSender.from_env({**ENV, "DIGEST_DRY_RUN": value})
    assert (s.server, s.port, s.username) == ("smtp.office365.com", 587, USER)


def test_sending_disabled_reads_the_real_environment_by_default(monkeypatch):
    assert DRY_RUN_ENV_VAR == "DIGEST_DRY_RUN"
    assert not sending_disabled()
    monkeypatch.setenv("DIGEST_DRY_RUN", "1")
    assert sending_disabled()
    monkeypatch.setenv("DIGEST_DRY_RUN", "off")
    assert not sending_disabled()
    assert sending_disabled({"DIGEST_DRY_RUN": "yes"}) and not sending_disabled({})


def _tripwire_sender():
    calls = []

    def make(host, port, timeout=None):
        calls.append((host, port))
        raise AssertionError("the SMTP factory must not be called while sending is disabled")

    return SmtpSender("smtp.office365.com", 587, USER, PASSWORD, smtp_factory=make), calls


@pytest.mark.parametrize("mode", ["one-shot", "session"])
def test_sender_built_before_the_flag_refuses_to_send_once_it_is_set(monkeypatch, mode):
    s, calls = _tripwire_sender()  # made while the switch was off
    monkeypatch.setenv("DIGEST_DRY_RUN", "1")
    monkeypatch.setattr(s, "build_message", lambda *a, **k: pytest.fail("no message may be built"))
    with pytest.raises(SendError, match="^sending is disabled: DIGEST_DRY_RUN is set$") as ei:
        if mode == "session":
            with s.session() as sess:
                sess.send(SUBJECT, "h", "t", TO)
        else:
            s.send(SUBJECT, "h", "t", TO)
    assert calls == [] and PASSWORD not in str(ei.value)


def test_refusal_applies_even_to_a_bad_recipient_list_and_a_closed_session(monkeypatch):
    s, calls = _tripwire_sender()
    monkeypatch.setenv("DIGEST_DRY_RUN", "true")
    with pytest.raises(SendError, match="sending is disabled"):
        s.send(SUBJECT, "h", "t", [])
    with s.session() as sess:
        pass
    with pytest.raises(SendError, match="sending is disabled"):  # not "SMTP session is closed"
        sess.send(SUBJECT, "h", "t", TO)
    assert calls == []


def test_session_sends_again_once_the_flag_is_cleared(monkeypatch):
    s = sender()
    with s.session() as sess:
        monkeypatch.setenv("DIGEST_DRY_RUN", "1")
        with pytest.raises(SendError, match="sending is disabled"):
            sess.send(SUBJECT, "h", "t", TO)
        assert FakeSMTP.instances == []
        monkeypatch.setenv("DIGEST_DRY_RUN", "0")
        assert sess.send(SUBJECT, "h", "t", TO)
    assert len(FakeSMTP.instances) == 1


def test_missing_credentials_still_refuse_when_the_switch_is_off():
    env = {k: v for k, v in ENV.items() if k != "EMAIL_PASSWORD"}
    with pytest.raises(SendConfigError, match="^EMAIL_PASSWORD is not set"):
        SmtpSender.from_env({**env, "DIGEST_DRY_RUN": "0"})


def test_conftest_resets_dry_run_between_tests_first_sets_it():
    assert "DIGEST_DRY_RUN" not in os.environ
    os.environ["DIGEST_DRY_RUN"] = "1"  # as the CLI does in-process; deliberately not via monkeypatch
    assert sending_disabled()


def test_conftest_resets_dry_run_between_tests_second_sees_it_unset():
    # runs after the test above (file order): conftest must have undone its direct assignment
    assert "DIGEST_DRY_RUN" not in os.environ
    assert not sending_disabled()
