"""Run modes (dry-run / preview / send), the CLI and its --if-due gate, db_kind, schema v4."""
import json
import logging
import sqlite3
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from fake_claude import FakeClient, request_topics, topic_scored

from digest import schedule
from digest.pipeline import PREVIEW_PREFIX, EnrichOptions, run_digest
from digest.sources.base import FETCHERS, FetchResult, RawItem, SourceConfig
from digest.store import _V3, SCHEMA_VERSION, SendRecord, Store
from digest.subscribers import LoadResult, Subscriber
from digest.topics import load_taxonomy

T0 = datetime(2026, 3, 1, 6, 0, tzinfo=UTC)
REPO = Path(__file__).parent.parent
TAXONOMY = load_taxonomy(REPO / "topics.yaml")
FIXTURE_SUBSCRIBERS = REPO / "tests" / "fixtures" / "subscribers.yaml"
ADMIN = "admin@ops.test"
FETCH_CALLS: list[str] = []

SUN = date(2026, 10, 18)  # summer time (UTC+3)
MON = date(2026, 10, 19)
FRI = date(2026, 10, 23)


def at(d: date, hh: int = 7, mm: int = 10) -> datetime:
    """The UTC instant of local (Asia/Jerusalem) time hh:mm on d."""
    return datetime.combine(d, time(hh, mm), tzinfo=schedule.TZ).astimezone(UTC)


class TwoItems:
    type = "test-modes-two"

    def fetch(self, source, since):
        FETCH_CALLS.append(source.id)
        items = [RawItem(f"https://news.test/{source.id}/{n}", f"Item {n}", source.id, T0) for n in (1, 2)]
        return FetchResult(source_id=source.id, items=items, ok=True)


# Item 1: sas-ram 3 + cloud 2; Item 2: cloud 2 + fraud-risk-compliance 2.
SCORES = {"Item 1": {"sas-ram": 3, "cloud": 2}, "Item 2": {"cloud": 2, "fraud-risk-compliance": 2}}


def scorer():
    return topic_scored(lambda it: SCORES[it["title"]],
                        group=lambda it: "ai-agents" if it["title"] == "Item 1" else "viya-integrations")


class FakeSender:
    """A plain Sender (no session()): run_digest uses it directly."""

    def __init__(self, fail: Exception | None = None):
        self.fail = fail
        self.sent: list[dict] = []

    def send(self, subject, html, text, recipients):
        if self.fail is not None:
            raise self.fail
        self.sent.append(dict(subject=subject, html=html, text=text, recipients=list(recipients)))
        return f"<msg-{len(self.sent)}@mail.fake>"

    def to(self) -> list[list[str]]:
        return [m["recipients"] for m in self.sent]


@pytest.fixture(autouse=True)
def fetcher():
    FETCHERS[TwoItems.type] = TwoItems()
    FETCH_CALLS.clear()
    yield
    FETCHERS.pop(TwoItems.type, None)


SRC = SourceConfig(id="s", name="Source S", type=TwoItems.type)


def reader(pid="d1", cadence="daily", topics=("cloud",), email=None) -> Subscriber:
    resolved, _ = TAXONOMY.resolve(topics)
    return Subscriber(profile_id=pid, uid=f"uid-{pid}", email=email or f"{pid}@example.com", topics=resolved,
                      choices=tuple(topics), cadence=cadence, created_at=datetime(2026, 9, 1, tzinfo=UTC))


def go(tmp_path, store, now=None, **kw):
    kw.setdefault("log_path", tmp_path / "logs" / "runs.jsonl")
    kw.setdefault("enrichment", EnrichOptions(TAXONOMY, FakeClient(scorer()), "claude-haiku-5-5", None))
    kw.setdefault("sleep", lambda s: None)
    return run_digest([SRC], store, now or at(SUN), tmp_path / "out", **kw)


def delivered(store, profile="d1") -> set[str]:
    rows = store._conn.execute("SELECT item_url FROM deliveries WHERE profile_id = ?", (profile,))
    return {r[0].rsplit("/", 1)[-1] for r in rows}


@pytest.fixture
def live(tmp_path):
    with Store(tmp_path / "digest.db", kind="live") as s:
        yield s


# ---------------------------------------------------------------- pipeline modes


def test_send_mode_records_issue_send_and_deliveries(tmp_path, live):
    snd = FakeSender()
    r = go(tmp_path, live, mode="send", sender=snd, admin_email=ADMIN, subscribers=LoadResult((reader(),)))
    assert r.status == "ok" and r.error is None and r.mode == "send"
    (mail,) = snd.sent
    assert mail["recipients"] == ["d1@example.com"] and not mail["subject"].startswith(PREVIEW_PREFIX)
    (issue,) = r.issues
    assert mail["subject"] == issue.subject and mail["html"] == issue.html_path.read_text()
    assert delivered(live) == {"1", "2"}
    (rec,) = live.sends("d1")
    assert (rec.kind, rec.message_id, rec.recipients_count, rec.run_id) == ("send", "<msg-1@mail.fake>", 1, r.run_id)
    row = live._conn.execute("SELECT mode, dry_run FROM runs WHERE id = ?", (r.run_id,)).fetchone()
    assert tuple(row) == ("send", 0)
    line = json.loads((tmp_path / "logs" / "runs.jsonl").read_text().splitlines()[-1])
    assert line["mode"] == "send" and line["delivery"]["issues"][0] == {
        "profile_id": "d1", "kind": "welcome", "period_key": "d:2026-10-18", "status": "sent", "n_shown": 2,
        "message_id": "<msg-1@mail.fake>", "error": None}


def test_dry_run_on_live_db_caches_enrichment_for_the_real_send(tmp_path, live):
    urls = [f"https://news.test/s/{n}" for n in (1, 2)]
    r = go(tmp_path, live, mode="dry-run", subscribers=LoadResult((reader(),)))
    assert r.status == "ok" and [i.status for i in r.issues] == ["dry-run"]
    assert delivered(live) == set() and live.issues() == []
    cached = live.get_shared(urls, min_taxonomy_version=TAXONOMY.version)
    assert set(cached) == set(urls)
    # the real send later reuses the cached enrichment: no second Claude call
    client2 = FakeClient(scorer())
    r2 = go(tmp_path, live, at(SUN, 8, 0), mode="send", sender=FakeSender(), admin_email=ADMIN,
            subscribers=LoadResult((reader(),)),
            enrichment=EnrichOptions(TAXONOMY, client2, "claude-haiku-5-5", None))
    assert client2.calls == [] and [i.status for i in r2.issues] == ["sent"] and delivered(live) == {"1", "2"}


def test_real_modes_need_sender_admin_and_target(tmp_path, live):
    subs = LoadResult((reader(),))
    with pytest.raises(ValueError, match="needs a sender"):
        go(tmp_path, live, mode="send", subscribers=subs)
    with pytest.raises(ValueError, match="needs a sender"):
        go(tmp_path, live, mode="send", sender=FakeSender(), subscribers=subs)
    with pytest.raises(ValueError, match="preview_as"):
        go(tmp_path, live, mode="preview", sender=FakeSender(), admin_email=ADMIN, subscribers=subs)
    with pytest.raises(ValueError, match="mode must be"):
        go(tmp_path, live, mode="nope")
    assert live._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


# ---------------------------------------------------------------- db_kind


def test_db_kind_set_on_creation_and_kept(tmp_path):
    with Store(tmp_path / "a.db", kind="dry-run") as s:
        assert s.db_kind == "dry-run"
    with Store(tmp_path / "a.db", kind="live") as s:  # kind only applies to a new DB
        assert s.db_kind == "dry-run"
    with Store(tmp_path / "b.db") as s:
        assert s.db_kind == "live"
    with Store(tmp_path / "x" / "dry-run.db") as s:
        assert s.db_kind == "dry-run"
    with pytest.raises(ValueError):
        Store(tmp_path / "c.db", kind="prod")


@pytest.mark.parametrize("name, kind", [("dry-run.db", "dry-run"), ("digest.db", "live"), ("other.db", "live")])
def test_db_kind_inferred_for_existing_db_without_it(tmp_path, name, kind):
    path = tmp_path / name
    with Store(path, kind="live" if kind == "dry-run" else "dry-run"):
        pass
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM meta WHERE key = 'db_kind'")
    conn.commit()
    conn.close()
    with Store(path, kind="dry-run" if kind == "live" else "live") as s:  # ignored: DB exists
        assert s.db_kind == kind
    with Store(path) as s:
        assert s._conn.execute("SELECT value FROM meta WHERE key = 'db_kind'").fetchone()[0] == kind


# ---------------------------------------------------------------- schema v4 migration

V3_DB = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT,
    status TEXT CHECK (status IS NULL OR status IN ('ok', 'partial', 'failed')),
    dry_run INTEGER NOT NULL DEFAULT 0, stats_json TEXT);
CREATE TABLE items (url TEXT PRIMARY KEY, source_id TEXT NOT NULL, title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '', published_at TEXT, snippet TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]', first_seen_at TEXT NOT NULL,
    first_seen_run_id INTEGER NOT NULL REFERENCES runs(id));
CREATE TABLE source_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES runs(id),
    source_id TEXT NOT NULL, fetched_at TEXT NOT NULL, ok INTEGER NOT NULL, error TEXT,
    item_count INTEGER NOT NULL DEFAULT 0, new_count INTEGER NOT NULL DEFAULT 0, duration_s REAL NOT NULL DEFAULT 0);
CREATE TABLE deliveries (profile_id TEXT NOT NULL, item_url TEXT NOT NULL REFERENCES items(url),
    run_id INTEGER NOT NULL REFERENCES runs(id), delivered_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, item_url));
INSERT INTO meta VALUES ('schema_version', '2');
INSERT INTO meta VALUES ('canon_version', '1');
INSERT INTO runs(started_at, dry_run) VALUES ('2026-03-01T06:00:00.000000+00:00', 1);
INSERT INTO runs(started_at, dry_run) VALUES ('2026-03-02T06:00:00.000000+00:00', 0);
INSERT INTO items(url, source_id, title, first_seen_at, first_seen_run_id)
    VALUES ('https://example.com/old', 's1', 'Old', '2026-03-01T06:00:00.000000+00:00', 1);
"""


@pytest.mark.parametrize("name, kind", [("dry-run.db", "dry-run"), ("digest.db", "live")])
def test_migrates_v3_db_to_current(tmp_path, caplog, name, kind):
    import logging

    path = tmp_path / name
    conn = sqlite3.connect(path)
    conn.executescript(V3_DB + _V3 + "UPDATE meta SET value = '3' WHERE key = 'schema_version';")
    conn.close()

    with caplog.at_level(logging.INFO):
        s = Store(path)
    with s:
        assert "from v3 to v4" in caplog.text
        assert s._conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == str(SCHEMA_VERSION)
        assert s.db_kind == kind
        modes = [r[0] for r in s._conn.execute("SELECT mode FROM runs ORDER BY id")]
        assert modes == ["dry-run", "send"]
        assert s.sends() == [] and s.last_sent_at("me") is None
        r = s.start_run(T0 + timedelta(days=2), dry_run=False, mode="preview")
        s.record_send(SendRecord(r, "me", "preview", T0 + timedelta(days=2), "<m@x>", 1, "S"))
        with pytest.raises(sqlite3.IntegrityError):
            s._conn.execute("UPDATE runs SET mode = 'bogus' WHERE id = 1")
        assert [i.url for i in s.undelivered_items("me", T0 - timedelta(days=1))] == ["https://example.com/old"]
    with Store(path) as s:  # reopening is a no-op
        assert [x.kind for x in s.sends()] == ["preview"]


def test_start_run_mode_validation(live):
    with pytest.raises(ValueError):
        live.start_run(T0, dry_run=True, mode="send")
    with pytest.raises(ValueError):
        live.start_run(T0, dry_run=False, mode="weird")
    assert live.start_run(T0, dry_run=False) and live.start_run(T0, dry_run=True)


def test_record_send_and_deliver_is_atomic(live):
    r = live.start_run(T0, dry_run=False, mode="send")
    rec = SendRecord(r, "me", "send", T0, "<m@x>", 1, "S")
    with pytest.raises(sqlite3.IntegrityError):  # unknown item url -> FK violation
        live.record_send_and_deliver(rec, ["https://example.com/nope"], T0)
    assert live.sends() == []
    with pytest.raises(ValueError):
        live.record_send_and_deliver(SendRecord(r, "me", "preview", T0, "<m@x>", 1, "S"), [], T0)


# ---------------------------------------------------------------- CLI and --if-due

ONE_DAILY = """subscribers:
  uid-d1:
    email: d1@example.com
    profile_id: d1
    topics: [cloud]
    cadence: daily
    created_at: 2026-09-01T00:00:00Z
    active: true
"""


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    import digest.cli as cli

    sources = tmp_path / "sources.yaml"
    sources.write_text(f"sources:\n  - {{id: s, name: Source S, type: {TwoItems.type}}}\n")
    subs = tmp_path / "subscribers.yaml"
    subs.write_text(ONE_DAILY)
    monkeypatch.setenv("ADMIN_EMAIL", ADMIN)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    clients: list[FakeClient] = []

    def make_client():
        clients.append(FakeClient(scorer()))
        return clients[-1]

    monkeypatch.setattr(cli, "make_client", make_client)
    snd = FakeSender()
    monkeypatch.setattr(cli, "make_sender", lambda: snd)
    clock = {"now": at(SUN)}
    monkeypatch.setattr(cli, "utcnow", lambda: clock["now"])

    def run(*flags, at=None, db="digest.db", subscribers=f"file:{subs}", topics=REPO / "topics.yaml"):
        """``topics=None`` leaves --topics out (the default, topics.yaml in the cwd);
        ``subscribers=None`` leaves --subscribers out."""
        if at is not None:
            clock["now"] = at
        args = ["run", *flags, "--sources", str(sources),
                "--db", str(tmp_path / db), "--out", str(tmp_path / "out"),
                "--log", str(tmp_path / "logs" / "runs.jsonl")]
        if topics is not None:
            args += ["--topics", str(topics)]
        if subscribers is not None:
            args += ["--subscribers", subscribers]
        return cli.main(args)

    run.sender = snd
    run.clients = clients
    run.subs = subs
    return run


def runs(tmp_path, db="digest.db") -> list[tuple]:
    with Store(tmp_path / db) as s:
        return [tuple(r) for r in s._conn.execute("SELECT mode, status FROM runs ORDER BY id")]


def test_cli_send_then_if_due_skips_once_nobody_is_due(cli_env, tmp_path, capsys):
    assert cli_env(at=at(SUN, 5, 0)) == 0  # plain send ignores the clock
    assert cli_env.sender.to() == [["d1@example.com"]]
    out = capsys.readouterr().out
    assert "Mode:     send" in out and "Status:   ok" in out
    assert "Delivery: 1 subscriber(s), 1 due: 1 sent, 0 empty, 0 failed, 0 waiting, 0 deferred" in out
    assert "  - d1: welcome sent, 2 item(s), " in out and "@example." not in out
    FETCH_CALLS.clear()
    assert cli_env("--if-due", at=at(SUN, 9, 0)) == 0
    assert "Skipped:  nobody is due and today's data is already collected" in capsys.readouterr().out
    assert FETCH_CALLS == [] and len(cli_env.sender.sent) == 1
    # next send day it is due again: nothing new (the same two items), so an empty daily, not sent
    assert cli_env("--if-due", at=at(MON)) == 0
    assert FETCH_CALLS == ["s"] and len(cli_env.sender.sent) == 1
    assert "  - d1: daily empty, 0 item(s)" in capsys.readouterr().out


def test_if_due_before_0645_skips_without_fetching_or_claude(cli_env, tmp_path, capsys):
    assert cli_env("--if-due", at=at(SUN, 6, 44)) == 0
    assert "too early: 06:44 Asia/Jerusalem" in capsys.readouterr().out
    assert FETCH_CALLS == [] and cli_env.sender.sent == [] and cli_env.clients == []
    assert runs(tmp_path) == []


def test_if_due_at_0645_sends(cli_env):
    assert cli_env("--if-due", at=at(SUN, 6, 45)) == 0
    assert cli_env.sender.to() == [["d1@example.com"]] and FETCH_CALLS == ["s"]


def test_if_due_friday_collects_once_and_sends_nothing(cli_env, tmp_path, capsys):
    assert cli_env("--if-due", at=at(FRI)) == 0
    assert FETCH_CALLS == ["s"] and cli_env.sender.sent == []
    assert "Delivery: none (not a send day)" in capsys.readouterr().out
    assert runs(tmp_path) == [("send", "ok")]
    assert cli_env("--if-due", at=at(FRI, 9, 0)) == 0
    assert "no issues go out on Fridays, and today's data is already collected" in capsys.readouterr().out
    assert FETCH_CALLS == ["s"] and len(runs(tmp_path)) == 1
    # a manual send on a Friday collects only too, and says why
    assert cli_env(at=at(FRI, 10, 0)) == 0
    assert "no issues go out on Fridays; collecting only" in capsys.readouterr().out
    assert cli_env.sender.sent == []


def test_if_due_from_noon_collects_only_but_a_manual_send_delivers(cli_env, tmp_path, capsys):
    assert cli_env("--if-due", at=at(SUN, 12, 0)) == 0  # d1 is due, but it is too late to email
    assert FETCH_CALLS == ["s"] and cli_env.sender.sent == []
    assert cli_env("--if-due", at=at(SUN, 13, 0)) == 0
    assert "no issues are sent from 12:00 Asia/Jerusalem on, and today's data is already collected" in \
        capsys.readouterr().out
    assert cli_env(at=at(SUN, 15, 0)) == 0  # manual: the time window does not apply
    assert cli_env.sender.to() == [["d1@example.com"]]


def test_if_due_nobody_due_collects_once_then_skips(cli_env, tmp_path, capsys):
    cli_env.subs.write_text(ONE_DAILY.replace("cadence: daily", "cadence: weekly"))
    assert cli_env("--if-due", at=at(SUN)) == 0
    assert len(cli_env.sender.sent) == 1  # the welcome
    FETCH_CALLS.clear()
    assert cli_env("--if-due", at=at(MON)) == 0  # weekly: nothing due on Monday, but collect
    assert FETCH_CALLS == ["s"] and len(cli_env.sender.sent) == 1
    assert cli_env("--if-due", at=at(MON, 8, 0)) == 0
    assert "Skipped:  nobody is due and today's data is already collected" in capsys.readouterr().out
    assert FETCH_CALLS == ["s"]


def test_if_due_subscriber_load_error_runs_and_tells_the_admin(cli_env, tmp_path, capsys):
    assert cli_env("--if-due", at=at(SUN), subscribers=f"file:{tmp_path / 'missing.yaml'}") == 1
    assert FETCH_CALLS == ["s"]
    assert cli_env.sender.to() == [[ADMIN]]
    assert "Could not read the subscribers" in cli_env.sender.sent[0]["text"]
    out = capsys.readouterr().out
    assert "Status:   failed" in out and "Subscribers: could not be read" in out
    assert runs(tmp_path) == [("send", "failed")]


def test_a_subscriber_source_that_raises_is_a_load_error(cli_env, monkeypatch, capsys):
    import digest.cli as cli

    class Broken:
        def load(self, taxonomy):
            raise RuntimeError("bad record for dana@example.com")

    monkeypatch.setattr(cli, "make_subscriber_source", lambda spec: Broken())
    assert cli_env(at=at(SUN)) == 1
    assert cli_env.sender.to() == [[ADMIN]]
    assert "loading the subscribers failed (RuntimeError)" in " ".join(cli_env.sender.sent[0]["text"].split())
    captured = capsys.readouterr()
    assert "dana@" not in captured.out + captured.err + cli_env.sender.sent[0]["text"]


def test_if_due_retries_after_failed_send(cli_env):
    cli_env.sender.fail = ConnectionError("smtp down")
    assert cli_env("--if-due", at=at(SUN, 7, 10)) == 1  # every send failed (the admin email too)
    cli_env.sender.fail = None
    assert cli_env("--if-due", at=at(SUN, 8, 15)) == 0  # the backup trigger retries
    assert cli_env.sender.to() == [["d1@example.com"]]


def test_if_due_local_date_not_utc_date(cli_env):
    # Sat 24 Oct 21:30 UTC is already Sun 25 Oct 00:30 local (still summer time until 02:00)
    assert cli_env(at=datetime(2026, 10, 24, 21, 30, tzinfo=UTC)) == 0
    assert len(cli_env.sender.sent) == 1
    # 07:15 local on 25 Oct, now winter time (UTC+2): the day's issue went out, data collected
    assert cli_env("--if-due", at=datetime(2026, 10, 25, 5, 15, tzinfo=UTC)) == 0
    assert len(cli_env.sender.sent) == 1 and FETCH_CALLS == ["s"]


@pytest.mark.parametrize("day, early, sends", [
    (date(2026, 1, 15), datetime(2026, 1, 15, 4, 15, tzinfo=UTC), datetime(2026, 1, 15, 5, 15, tzinfo=UTC)),  # IST
    (date(2026, 7, 15), datetime(2026, 7, 15, 3, 15, tzinfo=UTC), datetime(2026, 7, 15, 4, 15, tzinfo=UTC)),  # IDT
])
def test_if_due_crons_in_winter_and_summer(cli_env, day, early, sends):
    # signed up well before ``day`` (else they are a new subscriber for the admin email too)
    cli_env.subs.write_text(ONE_DAILY.replace("2026-09-01", "2025-09-01"))
    assert cli_env("--if-due", at=early) == 0  # 06:15 local: too early
    assert cli_env.sender.sent == []
    assert cli_env("--if-due", at=sends) == 0  # 07:15 local
    assert len(cli_env.sender.sent) == 1


def test_preview_and_dry_run_do_not_count_as_sent(cli_env, tmp_path):
    assert cli_env("--preview", "--as", "d1", at=at(SUN, 6, 50)) == 0
    assert cli_env("--dry-run", db="digest.db", at=at(SUN, 6, 55)) == 0  # a dry run on the live DB
    assert cli_env("--if-due", at=at(SUN)) == 0
    real = [m for m in cli_env.sender.sent if not m["subject"].startswith(PREVIEW_PREFIX)]
    assert [m["recipients"] for m in real] == [["d1@example.com"]]
    assert cli_env.sender.to()[0] == [ADMIN]


def test_cli_preview_as(cli_env, tmp_path, capsys):
    assert cli_env("--preview", "--as", "D1@Example.com", at=at(FRI)) == 0  # any day
    assert cli_env.sender.to() == [[ADMIN]]
    assert cli_env.sender.sent[0]["subject"].startswith(PREVIEW_PREFIX + "Welcome to the SAS digest")
    out = capsys.readouterr().out
    assert "Preview:  d1: welcome preview, 2 item(s), Message-ID <msg-1@mail.fake>" in out
    with Store(tmp_path / "digest.db") as s:
        assert [(x.profile_id, x.kind) for x in s.sends()] == [("d1", "preview")] and s.issues() == []
    FETCH_CALLS.clear()
    assert cli_env("--preview", "--as", "someone@example.org") == 1
    err = capsys.readouterr().err
    assert "no subscriber matches --as" in err and "someone" not in err
    assert FETCH_CALLS == [] and len(cli_env.sender.sent) == 1


def test_cli_deadline_env_defers_sends(cli_env, monkeypatch, capsys):
    monkeypatch.setenv("DIGEST_DEADLINE_S", "1e-9")  # passed before the first send
    assert cli_env(at=at(SUN)) == 0
    assert cli_env.sender.to() == [[ADMIN]]  # only the admin email, which reports the deferral
    assert "1 deferred" in cli_env.sender.sent[0]["text"]
    assert "Status:   partial" in capsys.readouterr().out
    monkeypatch.delenv("DIGEST_DEADLINE_S")
    assert cli_env("--if-due", at=at(SUN, 8, 0)) == 0  # still due
    assert cli_env.sender.to()[1:] == [["d1@example.com"]]


@pytest.mark.parametrize("flags, env, message", [
    (("--if-due", "--preview", "--as", "d1"), {}, "--if-due only works in send mode"),
    (("--if-due", "--dry-run"), {}, "--if-due only works in send mode"),
    (("--as", "d1"), {}, "--as only works with --preview"),
    (("--dry-run", "--as", "d1"), {}, "--as only works with --preview"),
    (("--preview",), {}, "--preview needs --as"),
    (("--no-enrich",), {}, "--no-enrich only works with --dry-run"),
    (("--preview", "--as", "d1", "--no-enrich"), {}, "--no-enrich only works with --dry-run"),
    (("--subscribers", "firestore"), {"FIREBASE_SERVICE_ACCOUNT": "{not json"},
     "error: FIREBASE_SERVICE_ACCOUNT is not valid JSON"),
    (("--subscribers", "firestore"), {"FIREBASE_SERVICE_ACCOUNT": '{"type": "service_account"}'},
     "error: FIREBASE_SERVICE_ACCOUNT is not a valid service account key"),
    (("--subscribers", "firestore"), {"FIREBASE_PROJECT_ID": "not/a/project"},
     "error: the Firebase project id is not a valid project id"),
    (("--subscribers", "mongo:x"), {}, "--subscribers must be file:<path> or firestore"),
    (("--subscribers", "file:"), {}, "needs a path"),
    ((), {"DIGEST_DEADLINE_S": "soon"}, "DIGEST_DEADLINE_S must be a positive number"),
    ((), {"DIGEST_DEADLINE_S": "-5"}, "DIGEST_DEADLINE_S must be a positive number"),
    ((), {"ADMIN_EMAIL": ""}, "ADMIN_EMAIL is not set"),
    (("--preview", "--as", "d1"), {"ADMIN_EMAIL": "not an address"}, "ADMIN_EMAIL contains an invalid"),
])
def test_cli_config_errors_exit_2(cli_env, tmp_path, monkeypatch, capsys, flags, env, message):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    if flags[:1] == ("--subscribers",):
        assert cli_env(*flags[2:], subscribers=flags[1]) == 2
    else:
        assert cli_env(*flags) == 2
    assert message in capsys.readouterr().err
    assert FETCH_CALLS == [] and cli_env.sender.sent == [] and not (tmp_path / "digest.db").exists()


def _firestore_doc(uid, email, *, topics=("cloud",), cadence="daily", profile_id=None):
    fields = {
        "email": {"stringValue": email},
        "topics": {"arrayValue": {"values": [{"stringValue": t} for t in topics]}},
        "cadence": {"stringValue": cadence},
        "created_at": {"timestampValue": "2026-09-01T00:00:00.123456789Z"},
        "active": {"booleanValue": True},
    }
    if profile_id:
        fields["profile_id"] = {"stringValue": profile_id}
    return {"name": f"projects/p/databases/(default)/documents/subscribers/{uid}", "fields": fields}


class _Reply:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class _FirestoreSession:
    def __init__(self, *bodies):
        self.bodies = list(bodies)
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        return _Reply(self.bodies.pop(0))


class _Creds:
    token, valid = "ya29.test-token", True


@pytest.fixture
def firestore_env(cli_env, monkeypatch):
    """`--subscribers firestore` against a canned Firestore REST reply: no credentials, no network."""
    from digest.firestore_source import FirestoreSubscribers

    session = _FirestoreSession({"documents": [_firestore_doc("uid-d1", "d1@example.com", profile_id="d1")]})
    monkeypatch.setattr(
        FirestoreSubscribers, "from_env",
        classmethod(lambda cls, env=None: cls("demo-project-123", credentials=_Creds(), session=session)),
    )
    cli_env.firestore_session = session
    return cli_env


def test_cli_dry_run_with_the_firestore_source(firestore_env, tmp_path, capsys):
    assert firestore_env("--dry-run", subscribers="firestore", at=at(SUN)) == 0
    out = capsys.readouterr().out
    assert "Delivery: 1 subscriber(s), 1 due:" in out and "1 dry-run" in out
    assert "  - d1: welcome dry-run, 2 item(s), " in out and "@example." not in out
    assert firestore_env.sender.sent == []  # a dry run emails nobody
    ((url, params),) = firestore_env.firestore_session.calls
    assert url.endswith("/projects/demo-project-123/databases/(default)/documents/subscribers")
    assert params == {"pageSize": 300}
    assert [f.name for f in (tmp_path / "out").rglob("*.html")] == ["d1-welcome.html"]


def test_cli_send_with_the_firestore_source_delivers(firestore_env, capsys):
    assert firestore_env(subscribers="firestore", at=at(SUN)) == 0
    assert firestore_env.sender.to() == [["d1@example.com"]]
    assert "Delivery: 1 subscriber(s), 1 due: 1 sent" in capsys.readouterr().out


def test_cli_preview_with_the_firestore_source(firestore_env):
    assert firestore_env("--preview", "--as", "uid-d1", subscribers="firestore") == 0
    assert firestore_env.sender.to() == [[ADMIN]]


def test_cli_reads_the_firestore_source_from_the_environment_default(firestore_env, monkeypatch):
    monkeypatch.setenv("DIGEST_SUBSCRIBERS", "firestore")
    assert firestore_env("--dry-run", subscribers=None, at=at(SUN)) == 0
    assert len(firestore_env.firestore_session.calls) == 1


def test_cli_firestore_config_errors_never_echo_the_secret(cli_env, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", '{"type": "service_account", "private_key": "TOP-SECRET-KEY"}')
    assert cli_env(subscribers="firestore") == 2
    captured = capsys.readouterr()
    assert "error: FIREBASE_SERVICE_ACCOUNT is not a valid service account key" in captured.err
    assert "TOP-SECRET-KEY" not in captured.out + captured.err
    assert FETCH_CALLS == [] and cli_env.sender.sent == [] and not (tmp_path / "digest.db").exists()


def test_cli_firestore_without_any_credentials_is_a_load_error_reported_to_the_admin(cli_env, monkeypatch, capsys):
    import google.auth
    from google.auth.exceptions import DefaultCredentialsError

    def no_credentials(**kwargs):
        raise DefaultCredentialsError("not found")

    monkeypatch.setattr(google.auth, "default", no_credentials)
    assert cli_env(subscribers="firestore", at=at(SUN)) == 1  # nothing can be delivered
    assert cli_env.sender.to() == [[ADMIN]]
    assert "no Google credentials (set FIREBASE_SERVICE_ACCOUNT or use Workload Identity)" in " ".join(
        cli_env.sender.sent[0]["text"].split())
    assert "Subscribers: could not be read" in capsys.readouterr().out
    assert cli_env("--preview", "--as", "d1", subscribers="firestore") == 1
    assert "could not read the subscribers: no Google credentials" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [(), ("--preview", "--as", "d1")])
def test_cli_send_and_preview_need_subscribers(cli_env, tmp_path, monkeypatch, capsys, flags):
    assert cli_env(*flags, subscribers=None) == 2
    assert "needs --subscribers (or $DIGEST_SUBSCRIBERS)" in capsys.readouterr().err
    # the environment variable is the default
    monkeypatch.setenv("DIGEST_SUBSCRIBERS", f"file:{cli_env.subs}")
    assert cli_env(*flags, subscribers=None) == 0 and len(cli_env.sender.sent) == 1


def test_cli_rejects_mutually_exclusive_modes(cli_env):
    with pytest.raises(SystemExit) as ei:  # argparse
        cli_env("--preview", "--dry-run")
    assert ei.value.code == 2
    with pytest.raises(SystemExit):
        cli_env("--profile", "profile.yaml")  # gone in M7.2
    assert cli_env.sender.sent == [] and FETCH_CALLS == []


def test_require_db(cli_env, tmp_path, capsys):
    assert cli_env("--require-db") == 2
    assert "does not exist" in capsys.readouterr().err
    assert not (tmp_path / "digest.db").exists()
    assert cli_env() == 0  # creates it (bootstrap)
    assert cli_env("--require-db", at=at(MON)) == 0


def test_cli_db_kinds(cli_env, tmp_path, capsys):
    assert cli_env("--dry-run", db="custom.db") == 0
    with Store(tmp_path / "custom.db") as s:
        assert s.db_kind == "dry-run" and delivered(s) == {"1", "2"} and [i.status for i in s.issues()] == ["dry-run"]
    # refusing to email from a dry-run database
    assert cli_env("--preview", "--as", "d1", db="custom.db") == 2
    assert cli_env(db="custom.db") == 2
    assert "dry-run database" in capsys.readouterr().err
    assert cli_env.sender.sent == []
    # a DB first created by a dry run is a dry-run DB, whatever its name
    assert cli_env("--dry-run", db="new.db") == 0
    with Store(tmp_path / "new.db") as s:
        assert s.db_kind == "dry-run"
    # a dry run against a live DB (created by a preview) records nothing
    assert cli_env("--preview", "--as", "d1", db="live.db") == 0
    assert cli_env("--dry-run", db="live.db") == 0
    with Store(tmp_path / "live.db") as s:
        assert s.db_kind == "live" and delivered(s) == set() and s.issues() == []
    assert "(live DB: dry runs record nothing)" in capsys.readouterr().out


def test_cli_missing_smtp_env_names_variable(cli_env, monkeypatch, capsys):
    import digest.cli as cli
    from digest.send import SmtpSender

    monkeypatch.setattr(cli, "make_sender", SmtpSender.from_env)
    monkeypatch.setenv("SMTP_SERVER", "smtp.office365.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("EMAIL_PASSWORD", "hunter2-not-real")
    assert cli_env("--preview", "--as", "d1") == 2
    err = capsys.readouterr().err
    assert "EMAIL_USERNAME is not set" in err and "hunter2" not in err
    assert FETCH_CALLS == []


def test_cli_dry_run_end_to_end_with_the_fixture_subscribers(cli_env, tmp_path, capsys):
    """cli.main with tests/fixtures/subscribers.yaml, a fake fetcher and FakeClient (via the seams)."""
    from digest.subscribers import profile_id_for

    assert cli_env("--dry-run", db="dry-run.db", subscribers=f"file:{FIXTURE_SUBSCRIBERS}", at=at(SUN)) == 0
    out = capsys.readouterr().out
    daily, weekly, monthly = (profile_id_for(u) for u in ("uid-daily-1", "uid-weekly-1", "uid-monthly-1"))
    assert "Status:   partial" in out  # the malformed record is a problem for the admin
    assert "Delivery: 4 subscriber(s), 4 due: 0 sent, 0 empty, 0 failed, 0 waiting, 0 deferred, 4 dry-run" in out
    for pid, n in ((daily, 2), (weekly, 0), (monthly, 1), ("tzuf", 1)):
        assert f"  - {pid}: welcome dry-run, {n} item(s), " in out
    assert "Subscribers: 1 record problem(s)" in out and "Admin:    written" in out
    assert "@example." not in out.lower()
    run_dir = next((tmp_path / "out").iterdir())
    assert run_dir.name == "2026-10-18-r1"
    assert sorted(p.name for p in run_dir.iterdir()) == sorted(
        [f"{p}-welcome.{ext}" for p in (daily, weekly, monthly, "tzuf") for ext in ("html", "txt")]
        + ["admin.html", "admin.txt"])
    admin_text = (run_dir / "admin.txt").read_text()
    assert "subscriber uid-malformed-1" in admin_text
    # the changes of the last 7 days (no admin email in a dry-run DB), addresses replaced
    assert "Updated settings: SUBSCRIBER_EMAIL" in admin_text and "Cancelled: SUBSCRIBER_EMAIL" in admin_text
    with Store(tmp_path / "dry-run.db") as s:
        assert {(i.profile_id, i.kind, i.status) for i in s.issues()} == {
            (p, "welcome", "dry-run") for p in (daily, weekly, monthly, "tzuf")}
        assert s.sends() == []


def test_cli_dry_run_without_subscribers_collects_and_scores_with_the_repo_topics_yaml(
        cli_env, tmp_path, monkeypatch, capsys):
    """The default --topics (topics.yaml in the cwd, here the repo's) reaches the shared Claude call."""
    monkeypatch.chdir(REPO)
    assert cli_env("--dry-run", db="dry-run.db", topics=None, subscribers=None) == 0
    out = capsys.readouterr().out
    assert "Mode:     dry-run" in out and "Status:   ok" in out
    assert "no --subscribers (or $DIGEST_SUBSCRIBERS); collecting only" in out
    assert f"Scored:   2 of 2 item(s) needing it (topics v{TAXONOMY.version})" in out
    (client,) = cli_env.clients
    (call,) = client.calls
    sent = request_topics(call)
    assert [t["id"] for t in sent["sub_topics"]] == list(TAXONOMY.topic_ids)
    assert [g["id"] for g in sent["groups"]] == [g.id for g in TAXONOMY.scored_groups]
    assert "github" in TAXONOMY.group_ids and "github" not in [g["id"] for g in sent["groups"]]  # a source filter
    with Store(tmp_path / "dry-run.db") as s:
        urls = [f"https://news.test/s/{n}" for n in (1, 2)]
        shared = s.get_shared(urls, min_taxonomy_version=TAXONOMY.version)
        assert {u: (e.group_id, e.group_label, dict(e.scores)) for u, e in shared.items()} == {
            urls[0]: ("ai-agents", "AI agents", SCORES["Item 1"]),
            urls[1]: ("viya-integrations", "Viya integrations", SCORES["Item 2"]),
        }
        assert s.issues() == []
        rows = s._conn.execute("SELECT call_type, profile_id FROM claude_calls").fetchall()
        assert [tuple(r) for r in rows] == [("describe_score", None)]
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("text, message", [
    (None, "Cannot read taxonomy"),
    ("version: 1\nguidance: g\ngroups: []\n", "invalid taxonomy"),
    ("version: 1\nguidance: g\ngroups:\n  - {id: a, label: A, label_he: A, topics: [{id: b, label: B, "
     + "label_he: B, description: d}]}\n", "missing the catch-all group 'other'"),
])
def test_cli_bad_topics_yaml_is_a_config_error(cli_env, tmp_path, capsys, text, message):
    path = tmp_path / "topics.yaml"
    if text is not None:
        path.write_text(text)
    assert cli_env(topics=path) == 2
    err = capsys.readouterr().err
    assert err.startswith("error: ") and str(path) in err and message in err
    assert FETCH_CALLS == [] and cli_env.sender.sent == [] and not (tmp_path / "digest.db").exists()


# ---------------------------------------------------------------- no addresses anywhere


def test_no_email_address_is_ever_stored_logged_or_written(cli_env, tmp_path, capsys, caplog):
    """A full send run, a failing re-run, a preview and a dry run with the fixture subscribers
    (example.com / example.org addresses): no address in SQLite, runs.jsonl, run stats, out/
    files, the console or the logs. The addresses only ever reach the sender (To:)."""
    import yaml

    caplog.set_level(logging.DEBUG)
    spec = f"file:{FIXTURE_SUBSCRIBERS}"
    assert cli_env(subscribers=spec, at=at(SUN)) == 0
    cli_env.sender.fail = ConnectionError("550 5.1.1 <dana@example.com>: Recipient address rejected")
    assert cli_env("--preview", "--as", "dana@example.com", subscribers=spec, at=at(SUN, 8, 0)) == 1
    cli_env.sender.fail = None
    assert cli_env("--preview", "--as", "Noam.Levi@Example.org", subscribers=spec, at=at(SUN, 8, 5)) == 0
    assert cli_env("--dry-run", db="dry-run.db", subscribers=spec, at=at(SUN, 8, 10)) == 0
    assert cli_env("--dry-run", db="digest.db", subscribers=spec, at=at(MON)) == 0

    addresses = {str(r["email"]).strip().lower()
                 for r in yaml.safe_load(FIXTURE_SUBSCRIBERS.read_text())["subscribers"].values()}
    addresses |= {ADMIN}
    # the addresses really were used, as To: only
    to = {r.lower() for m in cli_env.sender.sent for r in m["recipients"]}
    assert {"dana@example.com", "noam.levi@example.org", "ron@example.com", "admin-owner@example.com", ADMIN} <= to
    # the one exception: the admin email names the subscription changes by address (the fixture's
    # weekly reader changed settings and the inactive one cancelled within the last 7 days)
    admin = [m for m in cli_env.sender.sent if m["subject"].startswith("SAS digest health")]
    assert [m["recipients"] for m in admin] == [[ADMIN]] and "subscription changes" in admin[0]["subject"]
    assert "Noam.Levi@Example.org" in admin[0]["html"] and "gone@example.org" in admin[0]["html"]
    assert all("gone@example.org" not in m["html"] + m["text"] for m in cli_env.sender.sent if m not in admin)

    def leaks(blob: str) -> list[str]:
        low = blob.lower()
        return [a for a in addresses if a in low] + (["@example."] if "@example." in low else [])

    for db in ("digest.db", "dry-run.db"):
        assert leaks((tmp_path / db).read_bytes().decode("latin-1")) == [], db
        with Store(tmp_path / db) as s:
            for (stats,) in s._conn.execute("SELECT stats_json FROM runs"):
                assert leaks(stats or "") == []
    assert leaks((tmp_path / "logs" / "runs.jsonl").read_text()) == []
    files = [p for p in (tmp_path / "out").rglob("*") if p.is_file()]
    assert len(files) > 10
    for f in files:
        assert leaks(f.read_text()) == [], f
    captured = capsys.readouterr()
    assert leaks(captured.out) == [] and leaks(captured.err) == []
    assert leaks(caplog.text) == []
    assert leaks(json.dumps([r.getMessage() for r in caplog.records])) == []


