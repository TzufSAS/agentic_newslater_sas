"""Test-wide guards: no .env loading, no real Anthropic client, no real SMTP, ever."""
import pytest

_SEND_ENV = ("SMTP_SERVER", "SMTP_PORT", "EMAIL_USERNAME", "EMAIL_PASSWORD", "EMAIL_RECIPIENTS",
             "ADMIN_EMAIL", "DIGEST_SUBSCRIBERS", "DIGEST_DEADLINE_S",
             "FIREBASE_SERVICE_ACCOUNT", "FIREBASE_PROJECT_ID", "GOOGLE_APPLICATION_CREDENTIALS")


@pytest.fixture(autouse=True)
def _no_network_claude(monkeypatch):
    import digest.cli as cli

    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **k: False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("DIGEST_MODEL", raising=False)
    monkeypatch.delenv("DIGEST_FALLBACK_MODEL", raising=False)

    def no_client():
        raise AssertionError("tests must not create a real Anthropic client")

    monkeypatch.setattr(cli, "make_client", no_client)


@pytest.fixture(autouse=True)
def _no_real_smtp(monkeypatch):
    import smtplib

    import digest.cli as cli

    for name in _SEND_ENV:
        monkeypatch.delenv(name, raising=False)

    # setenv-then-delenv registers an undo even though the variable is absent; a bare
    # delenv(raising=False) would not, so code under test setting it would leak into later tests.
    monkeypatch.setenv("DIGEST_DRY_RUN", "")
    monkeypatch.delenv("DIGEST_DRY_RUN")

    def no_smtp(*a, **k):
        raise AssertionError("tests must not open a real SMTP connection")

    monkeypatch.setattr(smtplib, "SMTP", no_smtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", no_smtp)

    def no_sender():
        raise AssertionError("tests must not create the real sender; patch digest.cli.make_sender")

    monkeypatch.setattr(cli, "make_sender", no_sender)


@pytest.fixture(autouse=True)
def _instant_retries(monkeypatch):
    """The rss fetcher's retry backoff and the CLI's pause between emails never really sleep in tests."""
    import digest.cli as cli
    from digest.sources import rss

    monkeypatch.setattr(rss, "_sleep", lambda s: None)
    monkeypatch.setattr(cli, "throttle_sleep", lambda s: None)


@pytest.fixture(autouse=True)
def _no_debug_capture(monkeypatch):
    monkeypatch.delenv("DIGEST_DEBUG_DIR", raising=False)
