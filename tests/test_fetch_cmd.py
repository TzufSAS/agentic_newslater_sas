"""``python -m digest fetch``: selecting sources, exit codes, the console lines, --json, --dump,
and that it stays read-only (DIGEST_DRY_RUN set, no database, no topics, no sender, no Claude,
no out/ files). Fake fetchers make their requests through FakeHttp: no network."""
import dataclasses
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import requests
from test_diagnostics import EVENT_KEYS, FakeHttp

import digest.cli as cli
from digest import diagnostics
from digest.diagnostics import ErrorRecord
from digest.sources.base import FETCHERS, FetchResult, RawItem
from scrapers import DEBUG_DIR_ENV, save_debug

REPO = Path(__file__).parent.parent
SAMPLE = REPO / "tests" / "fixtures" / "errors" / "sample_errors.json"
NOW = datetime(2026, 10, 25, 4, 10, tzinfo=UTC)
RECORD_KEYS = {f.name for f in dataclasses.fields(ErrorRecord)}
SOURCE_KEYS = {"source_id", "ok", "degraded", "fallback_used", "found", "warnings", "error", "duration_s", "since"}
SINCE: dict[str, list[datetime]] = {}
TOKEN = "ghp_fetchtestsecret0123"


class OkFetcher:
    type = "test-fetch-ok"

    def fetch(self, source, since):
        SINCE.setdefault(source.id, []).append(since)
        requests.get("https://ok.test/feed", timeout=5)
        return FetchResult(source.id, [RawItem(f"https://ok.test/{source.id}/{n}", f"T{n}", source.id, NOW)
                                       for n in (1, 2)], True)


class FailFetcher:
    type = "test-fetch-fail"

    def fetch(self, source, since):
        SINCE.setdefault(source.id, []).append(since)
        requests.get("https://fail.test/missing", timeout=5).raise_for_status()


class WarnFetcher:
    type = "test-fetch-warn"

    def fetch(self, source, since):
        SINCE.setdefault(source.id, []).append(since)
        requests.get("https://warn.test/page", timeout=5)
        save_debug("page.html", "<html>debug copy</html>")  # a scraper's own debug capture
        return FetchResult(source.id, [RawItem("https://warn.test/1", "W", source.id, NOW)], True,
                           warnings=["0 articles parsed on page 1 of topic(s): cloud"])


class DownFetcher:
    type = "test-fetch-down"

    def fetch(self, source, since):
        raise RuntimeError("primary down")


class LeakyFetcher:
    type = "test-fetch-leaky"

    def fetch(self, source, since):
        raise RuntimeError(f"denied for token {os.environ['GITHUB_TOKEN']} (contact ops@example.test)")


ALL = (OkFetcher, FailFetcher, WarnFetcher, DownFetcher, LeakyFetcher)

REGISTRY = """defaults: {lookback_days: 2}
sources:
  - {id: ok-src, name: OK, type: test-fetch-ok}
  - {id: fail-src, name: Fail, type: test-fetch-fail}
  - {id: warn-src, name: Warn, type: test-fetch-warn, lookback_days: 5}
  - {id: fb-src, name: Fallback, type: test-fetch-down, fallback: {type: test-fetch-ok}}
  - {id: off-src, name: Disabled, type: test-fetch-ok, enabled: false}
  - {id: yt-sassoftware, name: SAS Software (YouTube), type: test-fetch-fail}
  - {id: sas-communities, name: SAS Communities Library, type: test-fetch-warn}
"""


@pytest.fixture
def fake_http(monkeypatch):
    fake = FakeHttp()
    monkeypatch.setattr(diagnostics, "_original_send", fake.send)
    fake.route("https://ok.test/feed", 200, b"<rss>ok</rss>", "application/rss+xml")
    fake.route("https://fail.test/missing", 404, b"<html>missing</html>")
    fake.route("https://warn.test/page", 200, b"<html>page</html>")
    return fake


@pytest.fixture
def fetch(tmp_path, monkeypatch, fake_http):
    """``fetch(*args)`` = ``python -m digest fetch *args --sources <the registry above>``, run in an
    empty cwd, with no database possible (Store raises) and no topics."""
    import digest.store
    import digest.topics

    for f in ALL:
        FETCHERS[f.type] = f()
    SINCE.clear()
    reg = tmp_path / "sources.yaml"
    reg.write_text(REGISTRY)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "utcnow", lambda: NOW)

    def forbidden(*a, **k):
        raise AssertionError("fetch must not open a database or load the topics")

    monkeypatch.setattr(digest.store.Store, "__init__", forbidden)
    monkeypatch.setattr(digest.topics, "load_taxonomy", forbidden)

    def run(*args, sources=reg):
        return cli.main(["fetch", *args, "--sources", str(sources)])

    yield run
    for f in ALL:
        FETCHERS.pop(f.type, None)


def lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("  - ")]


# ---------------------------------------------------------------- exit codes and lines


def test_an_ok_source_exits_0(fetch, capsys):
    assert fetch("ok-src") == 0
    out = capsys.readouterr().out
    assert out.startswith("Fetch:    1 source(s), read-only (no email, no database)\n")
    assert lines(out) == ["  - ok-src: ok found=2 0.0s"]
    assert "Result:   1 ok, 0 degraded, 0 failed" in out


def test_a_failed_source_exits_1_and_names_the_request(fetch, capsys):
    assert fetch("fail-src", "ok-src") == 1
    out = capsys.readouterr().out
    assert lines(out) == [
        "  - fail-src: FAILED found=0 0.0s  GET https://fail.test/missing -> 404 "
        "(HTTPError: 404 Client Error: Not Found for url: https://fail.test/missing)",
        "  - ok-src: ok found=2 0.0s",
    ]
    assert "Result:   1 ok, 0 degraded, 1 failed" in out


def test_warnings_and_a_used_fallback_count_as_degraded(fetch, capsys):
    assert fetch("warn-src") == 1
    assert fetch("fb-src") == 1  # the run would stay quiet about this for fallback_alert_after_days
    out = capsys.readouterr().out
    assert lines(out) == [
        "  - warn-src: degraded found=1 0.0s  GET https://warn.test/page -> 200 "
        "(0 articles parsed on page 1 of topic(s): cloud)",
        # the primary made no request, so the endpoint is the fallback's last one
        "  - fb-src: degraded found=2 0.0s (fallback used)  GET https://ok.test/feed -> 200 "
        "(primary (test-fetch-down) failed: RuntimeError: primary down)",
    ]


def test_the_window_is_a_first_runs_unless_since_days_is_given(fetch):
    assert fetch("ok-src", "warn-src") == 1
    assert SINCE == {"ok-src": [NOW - timedelta(days=3)], "warn-src": [NOW - timedelta(days=6)]}
    SINCE.clear()
    fetch("ok-src", "--since-days", "10")
    assert SINCE == {"ok-src": [NOW - timedelta(days=10)]}


def test_all_runs_every_enabled_source(fetch, capsys):
    assert fetch("--all") == 1
    assert [line.split(":")[0][4:] for line in lines(capsys.readouterr().out)] == [
        "ok-src", "fail-src", "warn-src", "fb-src", "yt-sassoftware", "sas-communities"]


def test_from_errors_runs_the_sources_of_the_sample_errors_file(fetch, capsys):
    assert fetch("--from-errors", str(SAMPLE)) == 1
    out = capsys.readouterr().out
    assert [line.split(":")[0][4:] for line in lines(out)] == ["yt-sassoftware", "sas-communities"]


@pytest.mark.parametrize("args, message", [
    ((), "give source ids, --all or --from-errors FILE (exactly one of them)"),
    (("ok-src", "--all"), "exactly one of them"),
    (("--all", "--from-errors", "x.json"), "exactly one of them"),
    (("nope", "ok-src", "also-nope"), "unknown or disabled source id(s): nope, also-nope"),
    (("off-src",), "unknown or disabled source id(s): off-src"),
    (("ok-src", "--since-days", "0"), "--since-days must be at least 1"),
    (("--from-errors", "missing.json"), "cannot read missing.json"),
])
def test_usage_errors_exit_2_and_fetch_nothing(fetch, capsys, args, message):
    assert fetch(*args) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: ") and message in err
    assert SINCE == {}
    assert os.environ["DIGEST_DRY_RUN"] == "1"  # set before anything else


def test_usage_errors_about_files(fetch, tmp_path, capsys):
    empty = tmp_path / "empty.json"
    empty.write_text('{"schema_version": 1, "run_id": null, "mode": "send", "errors": []}')
    assert fetch("--from-errors", str(empty)) == 2
    assert "lists no source errors; nothing to fetch" in capsys.readouterr().err
    bad = tmp_path / "bad.yaml"
    bad.write_text("sources: [{id: Bad_Id, name: x, type: rss}]")
    assert fetch("--all", sources=bad) == 2
    assert "invalid source" in capsys.readouterr().err
    with pytest.raises(SystemExit) as ei:  # argparse's own usage errors exit 2 as well
        fetch("ok-src", "--since-days", "soon")
    assert ei.value.code == 2


# ---------------------------------------------------------------- --json


def test_json_has_every_source_and_a_record_per_failed_or_degraded_one(fetch, tmp_path, capsys):
    out = tmp_path / "reports" / "fetch.json"
    assert fetch("ok-src", "fail-src", "warn-src", "fb-src", "--json", str(out)) == 1
    assert f"JSON:     {out}" in capsys.readouterr().out
    doc = json.loads(out.read_text())
    assert set(doc) == {"schema_version", "mode", "generated_at", "since", "sources", "errors"}
    assert (doc["schema_version"], doc["mode"]) == (1, "fetch")
    assert doc["generated_at"].startswith("2026-10-25T04:10:") and doc["generated_at"].endswith("Z")
    assert doc["since"] == "2026-10-19T04:10:00Z"  # the earliest window (warn-src: 5 + 1 days)
    by_id = {s["source_id"]: s for s in doc["sources"]}
    assert all(set(s) == SOURCE_KEYS for s in doc["sources"]) and list(by_id) == ["ok-src", "fail-src", "warn-src", "fb-src"]
    assert {k: by_id["ok-src"][k] for k in ("ok", "degraded", "fallback_used", "found", "warnings", "error", "since")} == {
        "ok": True, "degraded": False, "fallback_used": False, "found": 2, "warnings": [], "error": None,
        "since": "2026-10-22T04:10:00Z"}
    assert (by_id["fail-src"]["ok"], by_id["fail-src"]["degraded"]) == (False, False)
    assert by_id["fail-src"]["error"] == "HTTPError: 404 Client Error: Not Found for url: https://fail.test/missing"
    assert (by_id["warn-src"]["ok"], by_id["warn-src"]["degraded"]) == (True, True)
    assert (by_id["fb-src"]["ok"], by_id["fb-src"]["degraded"], by_id["fb-src"]["fallback_used"]) == (True, True, True)

    fail, warn, fb = doc["errors"]
    assert all(set(r) == RECORD_KEYS for r in doc["errors"])
    assert (fail["source_id"], fail["kind"], fail["fetcher"], fail["endpoint"], fail["status_code"]) == (
        "fail-src", "failed", "test-fetch-fail", "GET https://fail.test/missing", 404)
    assert fail["response_sample"] == "<html>missing</html>" and "raise_for_status" in fail["traceback"]
    assert fail["alert"] == "fetch: failed: HTTPError: 404 Client Error: Not Found for url: https://fail.test/missing"
    assert (warn["kind"], warn["alert"]) == ("degraded", "fetch: degraded: 0 articles parsed on page 1 of topic(s): cloud")
    assert (fb["kind"], fb["fetcher"], fb["endpoint"]) == ("degraded", "test-fetch-down", "GET https://ok.test/feed")
    assert fb["alert"] == ("fetch: degraded: primary (test-fetch-down) failed, the test-fetch-ok fallback worked "
                           "(primary error: RuntimeError: primary down)")
    assert fb["error"] == "primary (test-fetch-down) failed: RuntimeError: primary down"
    assert [(a["fetcher"], a["ok"]) for a in fb["attempts"]] == [("test-fetch-down", False), ("test-fetch-ok", True)]


def test_json_of_an_all_ok_fetch_has_no_errors(fetch, tmp_path):
    out = tmp_path / "fetch.json"
    assert fetch("ok-src", "--json", str(out)) == 0
    assert json.loads(out.read_text())["errors"] == []


def test_the_real_rss_fetcher_on_the_broken_fixture_registry(fetch, tmp_path, fake_http, capsys):
    html = (REPO / "tests" / "fixtures" / "rss" / "not_a_feed.html").read_bytes()
    fake_http.route("https://www.youtube.com/@SASSoftware/about", 200, html, "text/html; charset=UTF-8")
    out = tmp_path / "fetch.json"
    assert fetch("broken-feed", "--json", str(out), sources=REPO / "tests" / "fixtures" / "sources_broken.yaml") == 1
    assert lines(capsys.readouterr().out)[0].startswith(
        "  - broken-feed: FAILED found=0 0.0s  GET https://www.youtube.com/@SASSoftware/about -> 200 (ValueError: not a feed: ")
    (rec,) = json.loads(out.read_text())["errors"]
    assert rec["error"] == "ValueError: not a feed: https://www.youtube.com/@SASSoftware/about (content-type text/html; charset=utf-8)"
    assert (rec["endpoint"], rec["status_code"], rec["response_sample"]) == (
        "GET https://www.youtube.com/@SASSoftware/about", 200, html.decode())


# ---------------------------------------------------------------- --dump


def test_dump_keeps_bodies_index_and_the_scrapers_debug_pages(fetch, tmp_path, fake_http, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    fake_http.route("https://fail.test/missing", 404, f"<html>no {TOKEN} here</html>".encode())
    dump = tmp_path / "dump"
    assert fetch("fail-src", "warn-src", "fb-src", "--dump", str(dump)) == 1

    assert sorted(p.name for p in (dump / "fail-src").iterdir()) == ["http-1-1-404.html", "index.json"]
    assert (dump / "fail-src" / "http-1-1-404.html").read_text() == "<html>no [REDACTED:GITHUB_TOKEN] here</html>"
    index = json.loads((dump / "fail-src" / "index.json").read_text())
    assert (index["source_id"], index["since"]) == ("fail-src", "2026-10-22T04:10:00Z")
    (req,) = index["requests"]
    assert set(req) == EVENT_KEYS | {"attempt", "fetcher", "n", "file"}
    assert (req["attempt"], req["fetcher"], req["n"], req["status"], req["file"]) == (
        1, "test-fetch-fail", 1, 404, "http-1-1-404.html")
    assert TOKEN not in json.dumps(index)

    assert sorted(p.name for p in (dump / "warn-src").iterdir()) == ["http-1-1-200.html", "index.json", "page.html"]
    assert (dump / "warn-src" / "page.html").read_text() == "<html>debug copy</html>"
    # fb-src: the primary made no request; the fallback (attempt 2) fetched the feed
    assert sorted(p.name for p in (dump / "fb-src").iterdir()) == ["http-2-1-200.xml", "index.json"]
    (req,) = json.loads((dump / "fb-src" / "index.json").read_text())["requests"]
    assert (req["attempt"], req["fetcher"], req["file"]) == (2, "test-fetch-ok", "http-2-1-200.xml")
    assert (dump / "fb-src" / "http-2-1-200.xml").read_bytes() == b"<rss>ok</rss>"
    assert DEBUG_DIR_ENV not in os.environ  # restored after each source


# ---------------------------------------------------------------- read-only and no leaks


def test_fetch_is_read_only(fetch, tmp_path, capsys):
    assert "DIGEST_DRY_RUN" not in os.environ
    assert fetch("ok-src", "fail-src", "warn-src") == 1
    assert os.environ["DIGEST_DRY_RUN"] == "1"
    # no database, no out/ or logs/, no debug pages without --dump: the cwd only has the registry
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sources.yaml"]
    # (the conftest guards: cli.make_sender and cli.make_client raise if called; Store and
    # load_taxonomy raise here)


def test_secrets_and_email_addresses_never_reach_the_console(fetch, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    FETCHERS[LeakyFetcher.type] = LeakyFetcher()
    reg = tmp_path / "leaky.yaml"
    reg.write_text("sources:\n  - {id: leaky, name: Leaky, type: test-fetch-leaky}\n")
    out = tmp_path / "fetch.json"
    assert fetch("leaky", "--json", str(out), sources=reg) == 1
    captured = capsys.readouterr()
    assert lines(captured.out) == [
        "  - leaky: FAILED found=0 0.0s (RuntimeError: denied for token [REDACTED:GITHUB_TOKEN] (contact <email>))"]
    assert TOKEN not in captured.out + captured.err and "ops@example.test" not in captured.out + captured.err
    assert TOKEN not in out.read_text()
