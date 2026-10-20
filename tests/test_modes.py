"""Milestone 4: run modes (dry-run / preview / send), --if-due gating, db_kind, schema v4."""
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from digest.pipeline import PREVIEW_PREFIX, run_pipeline
from digest.sources.base import FETCHERS, FetchResult, RawItem, SourceConfig
from digest.store import _V3, SCHEMA_VERSION, SendRecord, Store

T0 = datetime(2026, 3, 1, 6, 0, tzinfo=UTC)
REPO = Path(__file__).parent.parent
FETCH_CALLS: list[str] = []


class TwoItems:
    type = "test-modes-two"

    def fetch(self, source, since):
        FETCH_CALLS.append(source.id)
        items = [RawItem(f"https://example.com/{source.id}/{n}", f"Item {n}", source.id, T0) for n in (1, 2)]
        return FetchResult(source_id=source.id, items=items, ok=True)


class FakeSender:
    def __init__(self, fail: Exception | None = None):
        self.fail = fail
        self.sent: list[dict] = []

    def send(self, subject, html, text, recipients):
        if self.fail is not None:
            raise self.fail
        self.sent.append(dict(subject=subject, html=html, text=text, recipients=list(recipients)))
        return f"<msg-{len(self.sent)}@example.com>"


@pytest.fixture(autouse=True)
def fetcher():
    FETCHERS[TwoItems.type] = TwoItems()
    FETCH_CALLS.clear()
    yield
    FETCHERS.pop(TwoItems.type, None)


SRC = SourceConfig(id="s", name="Source S", type=TwoItems.type)
RCPT = ["me@example.com", "you@example.org"]


def go(tmp_path, store, now=T0, **kw):
    kw.setdefault("log_path", tmp_path / "logs" / "runs.jsonl")
    return run_pipeline([SRC], store, now, tmp_path / "out", profile_id="me", **kw)


def delivered(store, profile="me") -> set[str]:
    rows = store._conn.execute("SELECT item_url FROM deliveries WHERE profile_id = ?", (profile,))
    return {r[0].rsplit("/", 1)[-1] for r in rows}


@pytest.fixture
def live(tmp_path):
    with Store(tmp_path / "digest.db", kind="live") as s:
        yield s


# ---------------------------------------------------------------- pipeline modes


def test_send_success_marks_delivered_and_records_send(tmp_path, live):
    snd = FakeSender()
    r = go(tmp_path, live, mode="send", sender=snd, recipients=RCPT)
    assert r.status == "ok" and r.error is None
    assert len(snd.sent) == 1
    mail = snd.sent[0]
    assert mail["subject"] == r.subject and not mail["subject"].startswith(PREVIEW_PREFIX)
    assert mail["html"] == r.html_path.read_text() and mail["text"] == r.text_path.read_text()
    assert mail["recipients"] == RCPT
    assert delivered(live) == {"1", "2"} and r.marked_delivered == 2
    assert r.send["message_id"] == "<msg-1@example.com>" and r.send["recipients"] == 2
    assert r.stats["send"] == r.send and r.stats["mode"] == "send"
    (rec,) = live.sends("me")
    assert (rec.kind, rec.message_id, rec.recipients_count, rec.run_id) == ("send", "<msg-1@example.com>", 2, r.run_id)
    assert live.last_sent_at("me") == rec.sent_at
    row = live._conn.execute("SELECT mode, dry_run FROM runs WHERE id = ?", (r.run_id,)).fetchone()
    assert tuple(row) == ("send", 0)
    line = json.loads((tmp_path / "logs" / "runs.jsonl").read_text().splitlines()[-1])
    assert line["mode"] == "send" and line["send"]["message_id"] == "<msg-1@example.com>"
    # next day: nothing new, and it is sent again (a quiet-day email)
    r2 = go(tmp_path, live, T0 + timedelta(days=1), mode="send", sender=snd, recipients=RCPT)
    assert r2.items_new == 0 and "nothing new" in snd.sent[1]["subject"]


def test_send_failure_is_failed_and_marks_nothing(tmp_path, live):
    r = go(tmp_path, live, mode="send", sender=FakeSender(fail=ConnectionError("smtp down")), recipients=RCPT)
    assert r.status == "failed"
    assert r.error == "sending failed: ConnectionError: smtp down"
    assert r.stats["error"] == r.error and r.send is None and r.marked_delivered == 0
    assert delivered(live) == set() and live.sends() == [] and live.last_sent_at("me") is None
    assert r.html_path.exists()  # the files were still written, for debugging
    # tomorrow the same items come back
    snd = FakeSender()
    r2 = go(tmp_path, live, T0 + timedelta(days=1), mode="send", sender=snd, recipients=RCPT)
    assert r2.status == "ok" and r2.items_new == 2 and delivered(live) == {"1", "2"}


def test_failure_recording_the_send_is_failed(tmp_path, live, monkeypatch):
    def boom(*a, **k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Store, "record_send_and_deliver", boom)
    r = go(tmp_path, live, mode="send", sender=FakeSender(), recipients=RCPT)
    assert r.status == "failed"
    assert r.error.startswith("email <msg-1@example.com> was sent but recording it failed")


def test_preview_sends_with_prefix_and_marks_nothing(tmp_path, live):
    snd = FakeSender()
    r = go(tmp_path, live, mode="preview", sender=snd, recipients=RCPT)
    assert r.status == "ok"
    assert snd.sent[0]["subject"] == PREVIEW_PREFIX + r.subject
    assert r.send["kind"] == "preview" and r.marked_delivered == 0
    assert delivered(live) == set()
    assert [s.kind for s in live.sends()] == ["preview"]
    assert live.last_sent_at("me") is None  # a preview is not "sent today"
    # previews fetch for real, so the items are stored and still pending for the real send
    assert len(live.undelivered_items("me", T0 - timedelta(days=1))) == 2


def test_dry_run_on_live_db_marks_nothing_but_caches_enrichment(tmp_path, live):
    from fake_claude import FakeClient, topic_scored

    from digest.pipeline import EnrichOptions
    from digest.topics import load_taxonomy

    taxonomy = load_taxonomy(REPO / "topics.yaml")
    urls = [f"https://example.com/s/{n}" for n in (1, 2)]
    client = FakeClient(topic_scored(lambda it: {"sas-ram": 2}))
    r = go(tmp_path, live, mode="dry-run", enrichment=EnrichOptions(taxonomy, client, "claude-haiku-5-5", None))
    assert r.status == "ok" and r.items_new == 2 and r.marked_delivered == 0
    assert delivered(live) == set()
    cached = live.get_shared(urls, min_taxonomy_version=taxonomy.version)
    assert set(cached) == set(urls) and all(e.scores == {"sas-ram": 2} for e in cached.values())
    # the real send later reuses the cached enrichment: no second Claude call
    client2 = FakeClient(topic_scored(lambda it: {"sas-ram": 3}))
    r2 = go(tmp_path, live, T0 + timedelta(hours=1), mode="send", sender=FakeSender(), recipients=RCPT,
            enrichment=EnrichOptions(taxonomy, client2, "claude-haiku-5-5", None))
    assert client2.calls == [] and r2.items_new == 2 and delivered(live) == {"1", "2"}
    assert r2.stats["enrichment"]["n_cached"] == 2


def test_dry_run_on_dry_run_db_still_marks(tmp_path):
    with Store(tmp_path / "dry-run.db") as s:
        assert s.db_kind == "dry-run"
        r = go(tmp_path, s, mode="dry-run")
        assert r.marked_delivered == 2 and delivered(s) == {"1", "2"}
        assert go(tmp_path, s, T0 + timedelta(days=1), mode="dry-run").items_new == 0


def test_real_modes_need_sender_and_recipients(tmp_path, live):
    with pytest.raises(ValueError, match="needs a sender"):
        go(tmp_path, live, mode="send")
    with pytest.raises(ValueError, match="needs a sender"):
        go(tmp_path, live, mode="preview", sender=FakeSender(), recipients=[])
    with pytest.raises(ValueError, match="mode must be"):
        go(tmp_path, live, mode="nope")
    assert live._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_compose_failure_sends_nothing(tmp_path, live, monkeypatch):
    import digest.pipeline as pipeline

    snd = FakeSender()
    monkeypatch.setattr(pipeline, "render", lambda d: 1 / 0)
    r = go(tmp_path, live, mode="send", sender=snd, recipients=RCPT)
    assert r.status == "failed" and snd.sent == [] and delivered(live) == set()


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


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    import digest.cli as cli

    sources = tmp_path / "sources.yaml"
    sources.write_text(f"sources:\n  - {{id: s, name: Source S, type: {TwoItems.type}}}\n")
    monkeypatch.setenv("EMAIL_RECIPIENTS", ",".join(RCPT))
    snd = FakeSender()
    monkeypatch.setattr(cli, "make_sender", lambda: snd)
    clock = {"now": T0}
    monkeypatch.setattr(cli, "utcnow", lambda: clock["now"])

    def run(*flags, at=None, db="digest.db", enrich=False, topics=REPO / "topics.yaml"):
        """``topics=None`` leaves --topics out (the default, topics.yaml in the cwd)."""
        if at is not None:
            clock["now"] = at
        args = ["run", *flags, "--sources", str(sources), "--profile", str(REPO / "profile.yaml"),
                "--db", str(tmp_path / db), "--out", str(tmp_path / "out"),
                "--log", str(tmp_path / "logs" / "runs.jsonl")]
        if topics is not None:
            args += ["--topics", str(topics)]
        if not enrich:
            args.append("--no-enrich")
        return cli.main(args)

    run.sender = snd
    return run


def utc(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=UTC)


def test_cli_send_then_if_due_skips_same_day(cli_env, tmp_path, capsys):
    assert cli_env(at=utc(2026, 3, 1, 5, 15)) == 0  # plain send ignores the clock
    assert len(cli_env.sender.sent) == 1
    out = capsys.readouterr().out
    assert "Mode:     send" in out and "Message-ID <msg-1@example.com>" in out
    FETCH_CALLS.clear()
    assert cli_env("--if-due", at=utc(2026, 3, 1, 9, 0)) == 0
    assert "already sent" in capsys.readouterr().out
    assert FETCH_CALLS == [] and len(cli_env.sender.sent) == 1
    # next local day it is due again
    assert cli_env("--if-due", at=utc(2026, 3, 2, 5, 15)) == 0
    assert len(cli_env.sender.sent) == 2 and FETCH_CALLS == ["s"]


def test_cli_send_failure_exits_1(cli_env, tmp_path, capsys):
    cli_env.sender.fail = ConnectionError("smtp down")
    assert cli_env() == 1
    out = capsys.readouterr().out
    assert "Status:   failed" in out and "sending failed: ConnectionError: smtp down" in out
    with Store(tmp_path / "digest.db") as s:
        assert delivered(s, "tzuf") == set() and s.sends() == []


def test_if_due_before_0645_skips_without_fetching_or_claude(cli_env, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")  # make_client would raise if reached
    # 03:44 UTC on 14 Oct = 06:44 IDT
    assert cli_env("--if-due", at=utc(2026, 10, 14, 3, 44)) == 0
    assert "too early: 06:44 Asia/Jerusalem" in capsys.readouterr().out
    assert FETCH_CALLS == [] and cli_env.sender.sent == []
    with Store(tmp_path / "digest.db") as s:
        assert s._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_if_due_at_0645_sends(cli_env):
    assert cli_env("--if-due", at=utc(2026, 10, 14, 3, 45)) == 0  # 06:45 IDT
    assert len(cli_env.sender.sent) == 1 and FETCH_CALLS == ["s"]


@pytest.mark.parametrize("flag", ["--preview", "--dry-run"])
def test_preview_and_dry_run_do_not_count_as_sent_today(cli_env, tmp_path, flag):
    Store(tmp_path / "digest.db", kind="live").close()
    assert cli_env(flag, at=utc(2026, 10, 14, 3, 50)) == 0
    assert cli_env("--if-due", at=utc(2026, 10, 14, 4, 15)) == 0
    real = [m for m in cli_env.sender.sent if not m["subject"].startswith(PREVIEW_PREFIX)]
    assert len(real) == 1


def test_if_due_winter_ist(cli_env):
    # 15 Jan: Israel Standard Time, UTC+2
    assert cli_env("--if-due", at=utc(2026, 1, 15, 4, 15)) == 0  # 06:15 local: too early
    assert cli_env.sender.sent == []
    assert cli_env("--if-due", at=utc(2026, 1, 15, 5, 15)) == 0  # 07:15 local: sends
    assert len(cli_env.sender.sent) == 1


def test_if_due_summer_idt(cli_env):
    # 15 Jul: Israel Daylight Time, UTC+3
    assert cli_env("--if-due", at=utc(2026, 7, 15, 4, 15)) == 0  # 07:15 local: sends
    assert len(cli_env.sender.sent) == 1
    assert cli_env("--if-due", at=utc(2026, 7, 15, 5, 15)) == 0  # 08:15 local: already sent
    assert len(cli_env.sender.sent) == 1


def test_if_due_retries_after_failed_send(cli_env):
    cli_env.sender.fail = ConnectionError("smtp down")
    assert cli_env("--if-due", at=utc(2026, 7, 15, 4, 15)) == 1
    cli_env.sender.fail = None
    assert cli_env("--if-due", at=utc(2026, 7, 15, 5, 15)) == 0  # second cron retries
    assert len(cli_env.sender.sent) == 1


def test_if_due_local_date_not_utc_date(cli_env):
    # sent 22:30 UTC on 1 Mar = 00:30 on 2 Mar local; at 05:15 UTC 2 Mar it is already sent
    assert cli_env(at=utc(2026, 3, 1, 22, 30)) == 0
    assert cli_env("--if-due", at=utc(2026, 3, 2, 5, 15)) == 0
    assert len(cli_env.sender.sent) == 1


def test_bad_flag_combinations(cli_env, capsys):
    assert cli_env("--if-due", "--preview") == 2
    assert cli_env("--if-due", "--dry-run") == 2
    assert "--if-due only works in send mode" in capsys.readouterr().err
    with pytest.raises(SystemExit) as ei:  # argparse: mutually exclusive
        cli_env("--preview", "--dry-run")
    assert ei.value.code == 2
    assert cli_env.sender.sent == [] and FETCH_CALLS == []


def test_require_db(cli_env, tmp_path, capsys):
    assert cli_env("--require-db") == 2
    assert "does not exist" in capsys.readouterr().err
    assert not (tmp_path / "digest.db").exists()
    assert cli_env() == 0  # creates it (bootstrap)
    assert cli_env("--require-db", at=T0 + timedelta(days=1)) == 0


def test_cli_db_kinds(cli_env, tmp_path, capsys):
    assert cli_env("--dry-run", db="custom.db") == 0
    with Store(tmp_path / "custom.db") as s:
        assert s.db_kind == "dry-run" and len(delivered(s, "tzuf")) == 2
    # refusing to email from a dry-run database
    assert cli_env("--preview", db="custom.db") == 2
    assert cli_env(db="custom.db") == 2
    assert "dry-run database" in capsys.readouterr().err
    assert cli_env.sender.sent == []
    # a DB first created by a dry run is a dry-run DB, whatever its name
    assert cli_env("--dry-run", db="new.db") == 0
    with Store(tmp_path / "new.db") as s:
        assert s.db_kind == "dry-run"
    # a dry run against a live DB (created by a preview) marks nothing
    assert cli_env("--preview", db="live.db") == 0
    assert cli_env("--dry-run", db="live.db") == 0
    with Store(tmp_path / "live.db") as s:
        assert s.db_kind == "live" and delivered(s, "tzuf") == set()
    assert "live DB is never marked by dry runs" in capsys.readouterr().out


def test_cli_missing_smtp_env_names_variable(cli_env, monkeypatch, capsys):
    import digest.cli as cli
    from digest.send import SmtpSender

    monkeypatch.setattr(cli, "make_sender", SmtpSender.from_env)
    monkeypatch.setenv("SMTP_SERVER", "smtp.office365.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("EMAIL_PASSWORD", "hunter2-not-real")
    assert cli_env("--preview") == 2
    err = capsys.readouterr().err
    assert "EMAIL_USERNAME is not set" in err and "hunter2" not in err
    monkeypatch.delenv("EMAIL_RECIPIENTS")
    assert cli_env() == 2
    assert "EMAIL_RECIPIENTS is not set" in capsys.readouterr().err
    assert FETCH_CALLS == []


# ---------------------------------------------------------------- CLI: topics.yaml and shared scoring


def test_cli_dry_run_scores_with_the_repo_topics_yaml(cli_env, tmp_path, monkeypatch, capsys):
    """End to end through the CLI: the default --topics (topics.yaml in the cwd, here the repo's)
    reaches the shared Claude call; no network, the client is a FakeClient."""
    from fake_claude import FakeClient, request_topics, topic_scored

    import digest.cli as cli
    from digest.topics import load_taxonomy

    def first(it: dict) -> bool:
        return it["title"] == "Item 1"

    taxonomy = load_taxonomy(REPO / "topics.yaml")
    client = FakeClient(topic_scored(lambda it: {"sas-ram": 3} if first(it) else {"cloud": 1},
                                     group=lambda it: "ai-agents" if first(it) else "viya-integrations"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.setattr(cli, "make_client", lambda: client)
    monkeypatch.chdir(REPO)
    assert cli_env("--dry-run", db="dry-run.db", enrich=True, topics=None) == 0
    out = capsys.readouterr().out
    assert "Mode:     dry-run" in out and "Status:   ok" in out
    assert f"Scored:   2 of 2 item(s) needing it (topics v{taxonomy.version})" in out
    assert "Digest:   0 scored earlier; shown 2, score 0: 0, beyond cap: 0, unenriched: 0" in out
    (call,) = client.calls
    sent = request_topics(call)
    assert [t["id"] for t in sent["sub_topics"]] == list(taxonomy.topic_ids)
    assert [g["id"] for g in sent["groups"]] == list(taxonomy.group_ids)
    with Store(tmp_path / "dry-run.db") as s:
        urls = [f"https://example.com/s/{n}" for n in (1, 2)]
        shared = s.get_shared(urls, min_taxonomy_version=taxonomy.version)
        assert {u: (e.group_id, e.group_label, dict(e.scores)) for u, e in shared.items()} == {
            urls[0]: ("ai-agents", "AI agents", {"sas-ram": 3}),
            urls[1]: ("viya-integrations", "Viya integrations", {"cloud": 1}),
        }
        assert delivered(s, "tzuf") == {"1", "2"}  # a dry-run DB is marked
        rows = s._conn.execute("SELECT call_type, profile_id FROM claude_calls").fetchall()
        assert [tuple(r) for r in rows] == [("describe_score", None)]
    html = next((tmp_path / "out").glob("*.html")).read_text()
    assert "Top picks" in html and "Viya integrations" in html and "Why Item 2" in html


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
