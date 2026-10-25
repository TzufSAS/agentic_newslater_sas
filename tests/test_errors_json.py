"""Error records of a run (RunReport.errors) and ``run --errors-json``: one record per "failed"
or "degraded" alert, none for "silent" or "enrichment", with the alerts, the admin email, the
stats and the run log as before. Fake fetchers make their requests through FakeHttp (answered at
the recorder's seam), so nothing touches the network."""
import dataclasses
import json
import os
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
import requests
from test_diagnostics import ATTEMPT_KEYS, EVENT_KEYS, FakeHttp

from digest import diagnostics, pipeline, schedule
from digest.diagnostics import ErrorRecord, error_source_ids, read_errors_json
from digest.pipeline import EnrichOptions, run_digest
from digest.registry import load_registry
from digest.sources.base import FETCHERS, FetchResult, RawItem, SourceConfig
from digest.store import Store
from digest.topics import load_taxonomy

REPO = Path(__file__).parent.parent
SAMPLE = REPO / "tests" / "fixtures" / "errors" / "sample_errors.json"
BROKEN_REGISTRY = REPO / "tests" / "fixtures" / "sources_broken.yaml"
TAXONOMY = load_taxonomy(REPO / "topics.yaml")
T0 = datetime(2026, 3, 1, 6, 0, tzinfo=UTC)  # a Sunday
SUN = date(2026, 10, 18)
RECORD_KEYS = {f.name for f in dataclasses.fields(ErrorRecord)}
SOURCE_STAT_KEYS = {"ok", "error", "warnings", "found", "new", "duration_s", "since"}
NOT_FOUND = "HTTPError: 404 Client Error: Not Found for url: https://broken.test/feed"


@pytest.fixture
def fake_http(monkeypatch):
    fake = FakeHttp()
    monkeypatch.setattr(diagnostics, "_original_send", fake.send)
    fake.route("https://broken.test/feed", 404, b"<html>missing</html>")
    fake.route("https://good.test/feed", 200, b"<rss/>", "application/rss+xml")
    fake.route("https://partial.test/a", 200, b"<html>a</html>")
    fake.route("https://partial.test/b", 503, b"<html>busy</html>")
    return fake


class Broken:
    type = "test-errors-broken"

    def fetch(self, source, since):
        requests.get("https://broken.test/feed", timeout=5).raise_for_status()


class Good:
    type = "test-errors-good"

    def fetch(self, source, since):
        requests.get("https://good.test/feed", timeout=5)
        return FetchResult(source.id, [RawItem(f"https://good.test/{source.id}/1", "One", source.id, T0)], True)


class Partial:
    type = "test-errors-partial"

    def fetch(self, source, since):
        for page in ("a", "b"):
            requests.get(f"https://partial.test/{page}", timeout=5)
        return FetchResult(source.id, [RawItem(f"https://partial.test/{source.id}/1", "P", source.id, T0)], True,
                           warnings=["1 of 2 requests failed: https://partial.test/b"])


class FailingPrimary:
    type = "test-errors-primary"

    def fetch(self, source, since):
        requests.get("https://broken.test/feed", timeout=5).raise_for_status()


@pytest.fixture(autouse=True)
def fetchers():
    for f in (Broken, Good, Partial, FailingPrimary):
        FETCHERS[f.type] = f()
    yield
    for f in (Broken, Good, Partial, FailingPrimary):
        FETCHERS.pop(f.type, None)


def src(id_, fetcher, **kw) -> SourceConfig:
    return SourceConfig(id=id_, name=f"Name {id_}", type=fetcher.type, **kw)


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "t.db", kind="dry-run") as s:
        yield s


def go(tmp_path, store, sources, now=T0, **kw):
    kw.setdefault("log_path", tmp_path / "logs" / "runs.jsonl")
    return run_digest(sources, store, now, tmp_path / "out", **kw)


def admin_text(r) -> str:
    return " ".join(Path(r.admin["text_path"]).read_text().split())


# ---------------------------------------------------------------- records in a run


def test_failed_and_degraded_sources_get_records_and_the_alerts_are_unchanged(tmp_path, store, fake_http):
    r = go(tmp_path, store, [src("bad", Broken), src("half", Partial), src("good", Good)])
    assert r.status == "partial"
    assert [(a.source_id, a.kind, a.detail) for a in r.alerts] == [
        ("bad", "failed", NOT_FOUND),
        ("half", "degraded", "1 of 2 requests failed: https://partial.test/b"),
    ]
    text = admin_text(r)
    assert f"Could not fetch Name bad: {NOT_FOUND}" in text
    assert "Name half partly failed: 1 of 2 requests failed: https://partial.test/b" in text
    assert "traceback" not in text.lower() and "busy" not in text

    bad, half = r.errors
    assert set(bad.as_dict()) == RECORD_KEYS
    assert (bad.source_id, bad.source_name, bad.kind, bad.fetcher) == ("bad", "Name bad", "failed", Broken.type)
    assert (bad.endpoint, bad.status_code) == ("GET https://broken.test/feed", 404)
    assert (bad.response_sample, bad.response_content_type) == ("<html>missing</html>", "text/html; charset=utf-8")
    assert bad.error == NOT_FOUND and bad.alert == r.alerts[0].detail
    assert bad.traceback.startswith("Traceback") and "raise_for_status" in bad.traceback
    assert T0 <= datetime.fromisoformat(bad.timestamp) < T0 + timedelta(minutes=1)
    (att,) = bad.attempts
    assert set(att) == ATTEMPT_KEYS and [set(e) for e in att["http"]] == [EVENT_KEYS]

    assert (half.kind, half.fetcher, half.alert) == ("degraded", Partial.type, r.alerts[1].detail)
    assert (half.endpoint, half.status_code, half.response_sample) == ("GET https://partial.test/b", 503,
                                                                       "<html>busy</html>")
    assert half.error == "1 of 2 requests failed: https://partial.test/b" and half.traceback is None

    # the stats and the run log carry nothing new
    assert "errors" not in r.stats
    for sid in ("bad", "half", "good"):
        assert set(r.stats["sources"][sid]) == SOURCE_STAT_KEYS
    line = (tmp_path / "logs" / "runs.jsonl").read_text()
    for word in ("attempts", "traceback", "response_sample", "missing</html>", "http_total"):
        assert word not in line


def test_silent_and_enrichment_alerts_get_no_record(tmp_path, store, fake_http):
    s = src("good", Good, silent_after_days=14)
    go(tmp_path, store, [s])
    r = go(tmp_path, store, [s], T0 + timedelta(days=15),
           enrichment=EnrichOptions(TAXONOMY, None, unavailable_reason="ANTHROPIC_API_KEY is not set"))
    assert [(a.kind, a.detail) for a in r.alerts] == [
        ("silent", "no new items for 15 days"),
        ("enrichment", "Summaries unavailable for 1 item: ANTHROPIC_API_KEY is not set"),
    ]
    assert r.errors == []


def test_store_errors_get_records_with_their_traceback(tmp_path, store, fake_http, monkeypatch):
    real_record, real_silent = Store.record_fetch, Store.silent_days

    def record_fetch(self, run_id, result, seen_at):
        if result.source_id == "db1":
            raise RuntimeError("disk full")
        return real_record(self, run_id, result, seen_at)

    def silent_days(self, source_id, now, include_dry_runs=True):
        if source_id == "db2":
            raise RuntimeError("db locked")
        return real_silent(self, source_id, now, include_dry_runs)

    monkeypatch.setattr(Store, "record_fetch", record_fetch)
    monkeypatch.setattr(Store, "silent_days", silent_days)
    r = go(tmp_path, store, [src("db1", Good), src("db2", Good), src("good", Good)])
    assert [(a.source_id, a.kind, a.detail) for a in r.alerts] == [
        ("db1", "failed", "StoreError: RuntimeError: disk full"),
        ("db2", "failed", "StoreError: RuntimeError: db locked"),
    ]
    db1, db2 = r.errors
    assert (db1.kind, db1.error, db1.alert) == ("failed", "StoreError: RuntimeError: disk full",
                                                "StoreError: RuntimeError: disk full")
    assert "record_fetch" in db1.traceback and db1.traceback.rstrip().endswith("RuntimeError: disk full")
    assert db1.attempts[0]["ok"] is True  # the fetch itself worked
    assert (db1.endpoint, db1.status_code) == ("GET https://good.test/feed", 200)
    assert (db2.error, db2.alert) == ("StoreError: RuntimeError: db locked", "StoreError: RuntimeError: db locked")
    assert "silent_days" in db2.traceback


def test_a_degraded_fallback_record_names_the_failing_primary(tmp_path, store, fake_http):
    s = SourceConfig(id="yt", name="YT channel", type=FailingPrimary.type, fallback={"type": Good.type},
                     fallback_alert_after_days=2)
    day1 = go(tmp_path, store, [s], datetime(2026, 10, 15, 4, 10, tzinfo=UTC))
    assert day1.alerts == [] and day1.errors == []  # a working fallback is quiet ...
    r = go(tmp_path, store, [s], datetime(2026, 10, 16, 4, 10, tzinfo=UTC))
    (alert,) = r.alerts  # ... until the threshold
    assert alert.detail == ("Test-errors-primary unavailable for 2 days; using the test-errors-good fallback "
                            f"(last error: {NOT_FOUND})")
    (rec,) = r.errors
    assert (rec.kind, rec.alert, rec.fetcher) == ("degraded", alert.detail, FailingPrimary.type)
    assert rec.error == f"primary ({FailingPrimary.type}) failed: {NOT_FOUND}"
    assert (rec.endpoint, rec.status_code) == ("GET https://broken.test/feed", 404)
    assert [(a["fetcher"], a["ok"]) for a in rec.attempts] == [(FailingPrimary.type, False), (Good.type, True)]


def test_a_record_that_cannot_be_built_changes_nothing_else(tmp_path, fake_http, monkeypatch):
    sources = [src("bad", Broken), src("half", Partial), src("good", Good)]
    with Store(tmp_path / "a.db", kind="dry-run") as s:
        normal = run_digest(sources, s, T0, tmp_path / "out-a", log_path=None)

    def boom(*a, **k):
        raise RuntimeError("bug in the record builder")

    monkeypatch.setattr(pipeline, "build_error_record", boom)
    with Store(tmp_path / "b.db", kind="dry-run") as s:
        broken = run_digest(sources, s, T0, tmp_path / "out-b", log_path=None)
    assert broken.errors == [] and len(normal.errors) == 2
    assert broken.status == normal.status == "partial" and broken.alerts == normal.alerts
    for name in ("admin.txt", "admin.html"):
        assert (Path(broken.admin["text_path"]).parent / name).read_bytes() == (
            Path(normal.admin["text_path"]).parent / name).read_bytes()


# ---------------------------------------------------------------- run --errors-json


ONE_DAILY = """subscribers:
  uid-d1:
    email: d1@example.com
    profile_id: d1
    topics: [cloud]
    cadence: daily
    created_at: 2026-09-01T00:00:00Z
    active: true
"""


class NullSender:
    def send(self, subject, html, text, recipients):
        raise AssertionError("no email in these tests")


@pytest.fixture
def cli_run(tmp_path, monkeypatch, fake_http):
    import digest.cli as cli

    reg = tmp_path / "sources.yaml"
    reg.write_text(f"sources:\n  - {{id: bad, name: Bad, type: {Broken.type}}}\n"
                   f"  - {{id: good, name: Good, type: {Good.type}}}\n")
    subs = tmp_path / "subscribers.yaml"
    subs.write_text(ONE_DAILY)
    monkeypatch.setenv("ADMIN_EMAIL", "admin@ops.test")
    monkeypatch.setattr(cli, "make_sender", lambda: NullSender())
    clock = {"now": datetime.combine(SUN, time(7, 10), tzinfo=schedule.TZ).astimezone(UTC)}
    monkeypatch.setattr(cli, "utcnow", lambda: clock["now"])

    def run(*flags, sources=reg, at=None):
        if at is not None:
            clock["now"] = at
        return cli.main(["run", *flags, "--sources", str(sources), "--db", str(tmp_path / "digest.db"),
                         "--out", str(tmp_path / "out"), "--log", str(tmp_path / "logs" / "runs.jsonl"),
                         "--topics", str(REPO / "topics.yaml")])

    run.subs = subs
    return run


def test_cli_dry_run_writes_the_errors_file(cli_run, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_SHA", "0123abc")
    out = tmp_path / "ci" / "errors.json"
    assert cli_run("--dry-run", "--no-enrich", "--errors-json", str(out)) == 0  # partial
    stdout = capsys.readouterr().out
    assert "Status:   partial" in stdout and f"Errors:   1 source error record(s) in {out}" in stdout
    doc = read_errors_json(out)
    assert {k: doc[k] for k in ("schema_version", "run_id", "mode", "git_sha")} == {
        "schema_version": 1, "run_id": 1, "mode": "dry-run", "git_sha": "0123abc"}
    assert doc["generated_at"].endswith("Z")
    (rec,) = doc["errors"]
    assert set(rec) == RECORD_KEYS and (rec["source_id"], rec["kind"], rec["status_code"]) == ("bad", "failed", 404)
    assert rec["alert"] == NOT_FOUND
    assert os.environ["DIGEST_DRY_RUN"] == "1"  # the in-process fail-safe of --dry-run


def test_cli_if_due_skip_writes_an_empty_errors_file(cli_run, tmp_path, capsys):
    out = tmp_path / "errors.json"
    too_early = datetime.combine(SUN, time(6, 44), tzinfo=schedule.TZ).astimezone(UTC)
    assert cli_run("--if-due", "--subscribers", f"file:{cli_run.subs}", "--errors-json", str(out),
                   at=too_early) == 0
    assert "Skipped:  too early" in capsys.readouterr().out
    doc = read_errors_json(out)
    assert (doc["run_id"], doc["mode"], doc["errors"]) == (None, "send", [])
    assert "DIGEST_DRY_RUN" not in os.environ  # only --dry-run (and fetch) set it


def test_cli_preview_that_stops_early_writes_an_empty_errors_file(cli_run, tmp_path):
    out = tmp_path / "errors.json"
    assert cli_run("--preview", "--as", "nobody", "--subscribers", f"file:{cli_run.subs}",
                   "--errors-json", str(out)) == 1
    assert read_errors_json(out)["errors"] == []


def test_cli_config_errors_write_no_errors_file(cli_run, tmp_path):
    out = tmp_path / "errors.json"
    assert cli_run("--dry-run", "--if-due", "--errors-json", str(out)) == 2
    assert not out.exists()


def test_cli_an_unwritable_errors_file_does_not_change_the_exit_code(cli_run, tmp_path, capsys):
    assert cli_run("--dry-run", "--no-enrich", "--errors-json", str(tmp_path)) == 0  # a directory
    assert "warning: could not write --errors-json" in capsys.readouterr().err


def test_cli_dry_run_with_the_broken_fixture_registry(cli_run, tmp_path, fake_http, monkeypatch, capsys):
    """tests/fixtures/sources_broken.yaml through the real rss and youtube_page fetchers: broken-feed
    is not a feed (an HTML page), yt-davidweik works, so the run is partial with one record."""
    from scrapers import youtube_scraper

    monkeypatch.setattr(youtube_scraper, "REQUEST_DELAY", 0)
    html = (REPO / "tests" / "fixtures" / "rss" / "not_a_feed.html").read_bytes()
    channel = (REPO / "tests" / "fixtures" / "legacy" / "youtube_channel_lockup.html").read_bytes()
    fake_http.route("https://www.youtube.com/@SASSoftware/about", 200, html, "text/html; charset=UTF-8")
    fake_http.route("https://www.youtube.com/@DavidWeik/videos", 200, channel)
    fake_http.default = (404, b"<html>no such video</html>", "text/html", {})  # video pages: listing titles
    out = tmp_path / "errors.json"
    assert cli_run("--dry-run", "--no-enrich", "--errors-json", str(out), sources=BROKEN_REGISTRY) == 0
    assert "Status:   partial" in capsys.readouterr().out
    (rec,) = read_errors_json(out)["errors"]
    assert (rec["source_id"], rec["kind"], rec["fetcher"]) == ("broken-feed", "failed", "rss")
    assert rec["error"] == "ValueError: not a feed: https://www.youtube.com/@SASSoftware/about (content-type text/html; charset=utf-8)"
    assert (rec["endpoint"], rec["status_code"]) == ("GET https://www.youtube.com/@SASSoftware/about", 200)
    assert rec["response_sample"] == html.decode() and rec["response_content_type"] == "text/html; charset=UTF-8"
    assert "not a feed" in rec["traceback"]


# ---------------------------------------------------------------- the fixtures


def test_the_broken_registry_is_valid_and_mirrors_sources_yaml():
    broken = {s.id: s for s in load_registry(BROKEN_REGISTRY)}
    assert list(broken) == ["broken-feed", "yt-davidweik"]
    assert (broken["broken-feed"].type, broken["broken-feed"].url) == ("rss", "https://www.youtube.com/@SASSoftware/about")
    live = {s.id: s for s in load_registry(REPO / "sources.yaml")}
    assert broken["yt-davidweik"].model_dump() == live["yt-davidweik"].model_dump()


def test_the_sample_errors_file_has_the_shape_the_code_writes():
    doc = read_errors_json(SAMPLE)  # the reader fetch --from-errors uses
    assert set(doc) == {"schema_version", "run_id", "mode", "git_sha", "generated_at", "errors"}
    assert error_source_ids(doc) == ["yt-sassoftware", "sas-communities"]
    live = {s.id for s in load_registry(REPO / "sources.yaml")}
    for rec in doc["errors"]:
        assert set(rec) == RECORD_KEYS and rec["source_id"] in live and rec["timestamp"].endswith("Z")
        for a in rec["attempts"]:
            assert set(a) == ATTEMPT_KEYS and all(set(e) == EVENT_KEYS for e in a["http"])
        chosen, event = diagnostics.main_event(rec["attempts"])  # the record is what the code derives
        assert rec["fetcher"] == chosen["fetcher"]
        assert (rec["endpoint"], rec["status_code"]) == (f"{event['method']} {event['url']}", event["status"])
        assert rec["response_sample"] == event["sample"]
    yt, sc = doc["errors"]
    assert (yt["kind"], yt["fetcher"], yt["status_code"]) == ("failed", "scraper/youtube_page", 404)
    assert [(a["fetcher"], a["ok"]) for a in yt["attempts"]] == [("scraper/youtube_page", False), ("rss", False)]
    assert (sc["kind"], sc["fetcher"], sc["status_code"]) == ("degraded", "sitemap", 403)
    assert [(a["fetcher"], a["ok"]) for a in sc["attempts"]] == [("sitemap", False), ("scraper/sas_communities", True)]
