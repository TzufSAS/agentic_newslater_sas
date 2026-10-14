"""Test-wide guards: no .env loading and no real Anthropic client, ever."""
import pytest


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
