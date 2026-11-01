"""``python -m digest subscribers``: the admin's subscriber list (digest.admin_cmd). No network."""
import csv
import io
import logging
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

import digest.cli as cli
from digest.admin_cmd import COLUMNS, WELCOME_NEXT, read_history
from digest.store import SCHEMA_VERSION, IssueRecord, SendRecord, Store
from digest.subscribers import LoadResult, profile_id_for

REPO = Path(__file__).parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "subscribers.yaml"
TOPICS = REPO / "topics.yaml"
SPEC = f"file:{FIXTURE}"
NOW = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)  # Wednesday 21 Oct 2026, 11:00 in Israel
T0 = datetime(2026, 10, 18, 4, 10, tzinfo=UTC)

DANA = profile_id_for("uid-daily-1")  # daily, no history except a preview
NOAM = profile_id_for("uid-weekly-1")  # weekly
RON = profile_id_for("uid-monthly-1")  # monthly, no history at all
TZUF = "tzuf"  # daily, profile_id override
ADDRESSES = ("dana@example.com", "Noam.Levi@Example.org", "ron@example.com", "admin-owner@example.com")
ORDER = [TZUF, DANA, NOAM, RON]  # by created_at: 2026-07-01, 09-01, 09-03, 09-10


def at(day: int, hour: int = 4, minute: int = 10) -> datetime:
    return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


def make_db(path: Path, issues=(), sends=()) -> Path:
    """A live DB. ``issues``: (profile_id, kind, period_key, status, decided_at); a 'sent' one
    gets its email. ``sends``: (profile_id, kind) emails without an issue (e.g. a preview)."""
    with Store(path, kind="live") as s:
        run = s.start_run(T0, dry_run=False)
        for pid, kind, period, status, decided in issues:
            send = (SendRecord(run, pid, "send", decided, f"<{pid}-{period}@m.test>", 1, "SAS digest")
                    if status == "sent" else None)
            n_shown = 0 if status == "empty" else 2
            s.record_issue(IssueRecord(run, pid, kind, period, status, n_shown, decided), send=send,
                           deliver=[], shown=[], delivered_at=decided)
        for pid, kind in sends:
            s.record_send(SendRecord(run, pid, kind, T0, "<m@m.test>", 1, "SAS digest"))
    return path


@pytest.fixture
def db(tmp_path) -> Path:
    return make_db(
        tmp_path / "digest.db",
        issues=[
            (TZUF, "welcome", "d:2026-10-18", "sent", at(18)),
            (TZUF, "daily", "d:2026-10-19", "sent", at(19)),
            (TZUF, "daily", "d:2026-10-20", "sent", at(20)),
            (NOAM, "weekly", "w:2026-10-18", "sent", at(18)),
        ],
        sends=[(DANA, "preview")],  # a preview does not make someone "seen"
    )


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(cli, "utcnow", lambda: NOW)


PID = COLUMNS.index("profile_id")


def main(*args: str) -> int:
    return cli.main(["subscribers", *args])


def split_row(line: str) -> list[str]:
    return re.split(r"\s{2,}", line.strip())


def table(out: str) -> tuple[list[str], list[dict[str, str]], list[str]]:
    """(header, rows as dicts, footer lines) of the table output."""
    lines = out.splitlines()
    header = split_row(lines[0])
    assert set(lines[1]) <= {"-", " "}
    rows, i = [], 2
    while i < len(lines) and lines[i].strip():
        rows.append(dict(zip(header, split_row(lines[i]), strict=True)))
        i += 1
    return header, rows, lines[i + 1:]


def by_profile(rows: list[dict[str, str]]) -> dict[str, dict[str, str]]:
    return {r["profile_id"]: r for r in rows}


class FakeSource:
    def __init__(self, result: LoadResult | Exception):
        self.result = result

    def load(self, taxonomy):
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def fake_source(monkeypatch, result: LoadResult | Exception) -> list[str]:
    """Replace cli.make_subscriber_source; returns the specs it was asked for."""
    specs: list[str] = []

    def make(spec):
        specs.append(spec)
        return FakeSource(result)

    monkeypatch.setattr(cli, "make_subscriber_source", make)
    return specs


def fixture_result() -> LoadResult:
    from digest.subscribers import FileSubscribers
    from digest.topics import load_taxonomy

    return FileSubscribers(FIXTURE).load(load_taxonomy(TOPICS))


# ------------------------------------------------------------------ the table


def test_table_columns_and_order(db, capsys):
    assert main("--subscribers", SPEC, "--db", str(db), "--topics", str(TOPICS)) == 0
    out, err = capsys.readouterr()
    header, rows, _ = table(out)
    assert header == list(COLUMNS)
    assert [r["profile_id"] for r in rows] == ORDER  # oldest sign-up first
    got = by_profile(rows)
    assert [got[p]["email"] for p in ORDER] == [ADDRESSES[3], ADDRESSES[0], ADDRESSES[1], ADDRESSES[2]]
    assert [got[p]["cadence"] for p in ORDER] == ["daily", "daily", "weekly", "monthly"]
    assert [got[p]["lang"] for p in ORDER] == ["en", "en", "en", "he"]  # no lang in the record = en
    assert [got[p]["since"] for p in ORDER] == ["2026-07-01", "2026-09-01", "2026-09-03", "2026-09-10"]
    assert got[DANA]["topics"] == "AI agents, Cloud providers"
    assert got[NOAM]["topics"] == "Viya releases & features, SAS language & coding"
    assert got[RON]["topics"] == "Fraud, risk & compliance"
    assert err == ""


def test_the_github_source_filter_is_named_in_the_topics(tmp_path, capsys):
    path = tmp_path / "subs.yaml"
    path.write_text(
        "subscribers:\n"
        "  uid-dev:\n    email: dev@example.com\n    topics: [github, cloud]\n    cadence: weekly\n"
        "    created_at: 2026-09-01T08:00:00Z\n    active: true\n"
        "  uid-only-gh:\n    email: gh@example.com\n    topics: [github]\n    cadence: weekly\n"
        "    created_at: 2026-09-02T08:00:00Z\n    active: true\n",
        encoding="utf-8",
    )
    assert main("--subscribers", f"file:{path}", "--topics", str(TOPICS)) == 0
    out, err = capsys.readouterr()
    _, rows, footer = table(out)
    assert [r["topics"] for r in rows] == ["Cloud providers, GitHub code updates"]
    assert "subscriber uid-only-gh: no subject topics chosen (only source filters: 'github')" in "\n".join(footer)
    assert "gh@example.com" not in out + err


def test_long_topics_are_shortened_in_the_table_only(db, capsys):
    main("--subscribers", SPEC, "--topics", str(TOPICS))
    _, rows, _ = table(capsys.readouterr().out)
    topics = by_profile(rows)[TZUF]["topics"]
    assert topics.endswith("...") and len(topics) <= 50
    assert topics.startswith("SAS Retrieval Agent Manager (RAM)")
    main("--subscribers", SPEC, "--topics", str(TOPICS), "--format", "csv")
    got = {r[PID]: r for r in csv.reader(io.StringIO(capsys.readouterr().out))}
    assert got[TZUF][COLUMNS.index("topics")] == "SAS Retrieval Agent Manager (RAM), Agent frameworks & MCP"


def test_history_last_issue_sent_count_and_next(db, capsys):
    assert main("--subscribers", SPEC, "--db", str(db)) == 0
    _, rows, _ = table(capsys.readouterr().out)
    got = by_profile(rows)
    assert got[TZUF]["last issue"] == "daily 2026-10-20 sent"
    assert got[TZUF]["sent"] == "3"  # the welcome counts
    assert got[TZUF]["next"] == "Thu 22 Oct"  # daily: the next send day after Wed 21 Oct
    assert got[NOAM]["last issue"] == "weekly 2026-10-18 sent"
    assert got[NOAM]["sent"] == "1"
    assert got[NOAM]["next"] == "Sun 25 Oct"
    assert got[NOAM]["next"] != WELCOME_NEXT


def test_profile_without_history_shows_a_dash_and_the_welcome_hint(db, capsys):
    main("--subscribers", SPEC, "--db", str(db))
    _, rows, _ = table(capsys.readouterr().out)
    got = by_profile(rows)
    for pid in (RON, DANA):  # Dana has only a preview email
        assert got[pid]["last issue"] == "—"
        assert got[pid]["sent"] == "0"
        assert got[pid]["next"] == WELCOME_NEXT == "welcome next work-day"


def test_an_issue_of_any_status_makes_a_profile_not_new(tmp_path, capsys):
    path = make_db(tmp_path / "digest.db", issues=[
        (RON, "monthly", "m:2026-10-04", "empty", at(4)),
        (DANA, "daily", "d:2026-10-20", "dry-run", at(20)),
    ])
    main("--subscribers", SPEC, "--db", str(path))
    got = by_profile(table(capsys.readouterr().out)[1])
    assert got[RON]["last issue"] == "monthly 2026-10-04 empty" and got[RON]["sent"] == "0"
    assert got[RON]["next"] == "Sun 1 Nov"  # monthly: the first Sunday of November
    assert got[DANA]["last issue"] == "daily 2026-10-20 dry-run" and got[DANA]["next"] == "Thu 22 Oct"


def test_a_real_email_without_an_issue_row_makes_a_profile_not_new(tmp_path, capsys):
    path = make_db(tmp_path / "digest.db", sends=[(RON, "send")])
    main("--subscribers", SPEC, "--db", str(path))
    got = by_profile(table(capsys.readouterr().out)[1])
    assert got[RON]["next"] == "Sun 1 Nov" and got[RON]["last issue"] == "—"


def test_the_last_issue_is_the_newest_decision_and_a_catch_up_shows_its_day(tmp_path, capsys):
    path = make_db(tmp_path / "digest.db", issues=[
        (NOAM, "weekly", "w:2026-10-11", "sent", at(11)),
        (NOAM, "weekly", "w:2026-10-18", "sent", at(19, 4, 10)),  # caught up on Monday
        (TZUF, "welcome", "d:2026-10-20", "sent", at(21, 4, 10)),  # decided another day than its period
    ])
    main("--subscribers", SPEC, "--db", str(path))
    got = by_profile(table(capsys.readouterr().out)[1])
    assert got[NOAM]["last issue"] == "weekly 2026-10-18 sent (on 2026-10-19)"
    assert got[NOAM]["sent"] == "2"
    assert got[TZUF]["last issue"] == "welcome 2026-10-20 sent (on 2026-10-21)"


def test_decided_at_is_shown_as_a_local_date(tmp_path, capsys):
    # 2026-10-24 21:30Z is already Sunday 25 Oct in Israel (UTC+3 until the clocks change).
    path = make_db(tmp_path / "digest.db", issues=[
        (NOAM, "weekly", "w:2026-10-25", "sent", datetime(2026, 10, 24, 21, 30, tzinfo=UTC)),
    ])
    main("--subscribers", SPEC, "--db", str(path))
    got = by_profile(table(capsys.readouterr().out)[1])
    assert got[NOAM]["last issue"] == "weekly 2026-10-25 sent"


def test_footer_has_totals_and_the_problem_lines(db, capsys):
    main("--subscribers", SPEC, "--db", str(db))
    _, _, footer = table(capsys.readouterr().out)
    assert footer == [
        "4 active subscribers: 2 daily, 1 weekly, 1 monthly",
        "Problems (1):",
        "  - subscriber uid-malformed-1: email is missing or not a valid address",
    ]


def test_without_problems_there_is_no_problems_section(tmp_path, capsys):
    src = tmp_path / "subs.yaml"
    src.write_text("subscribers:\n  u1:\n    email: a@example.com\n    topics: [cloud]\n    cadence: weekly\n"
                   "    created_at: 2026-09-01T00:00:00Z\n    active: true\n", encoding="utf-8")
    main("--subscribers", f"file:{src}")
    _, rows, footer = table(capsys.readouterr().out)
    assert len(rows) == 1
    assert footer[0] == "1 active subscriber: 0 daily, 1 weekly, 0 monthly"
    assert not any(line.startswith("Problems") for line in footer)


def test_no_subscribers_prints_only_the_header_and_the_totals(tmp_path, capsys):
    src = tmp_path / "subs.yaml"
    src.write_text("subscribers:\n", encoding="utf-8")
    assert main("--subscribers", f"file:{src}") == 0
    header, rows, footer = table(capsys.readouterr().out)
    assert header == list(COLUMNS) and rows == []
    assert footer[0] == "0 active subscribers: 0 daily, 0 weekly, 0 monthly"


def test_without_db_there_is_no_history_and_nobody_is_called_new(capsys):
    assert main("--subscribers", SPEC) == 0
    out, _ = capsys.readouterr()
    _, rows, footer = table(out)
    got = by_profile(rows)
    for pid in ORDER:
        assert got[pid]["last issue"] == "—" and got[pid]["sent"] == "—"
        assert got[pid]["next"] != WELCOME_NEXT
    assert got[RON]["next"] == "Sun 1 Nov"
    assert any("--db" in line for line in footer)


# ------------------------------------------------------------------ csv


def test_csv_output_parses_and_has_the_header(db, capsys):
    assert main("--subscribers", SPEC, "--db", str(db), "--format", "csv") == 0
    out, err = capsys.readouterr()
    rows = list(csv.reader(io.StringIO(out)))
    assert rows[0] == list(COLUMNS)
    assert len(rows) == 5 and all(len(r) == len(COLUMNS) for r in rows)
    got = {r[PID]: dict(zip(COLUMNS, r, strict=True)) for r in rows[1:]}
    assert [r[PID] for r in rows[1:]] == ORDER
    assert got[TZUF]["last issue"] == "daily 2026-10-20 sent" and got[TZUF]["sent"] == "3"
    assert got[NOAM]["email"] == "Noam.Levi@Example.org" and got[NOAM]["topics"].count(",") == 1
    assert got[RON]["next"] == WELCOME_NEXT and got[RON]["last issue"] == "—"
    # stdout stays a clean CSV: the totals and the problems go to stderr
    assert "active subscribers" not in out and "Problems" not in out
    assert "4 active subscribers: 2 daily, 1 weekly, 1 monthly" in err
    assert "subscriber uid-malformed-1: email is missing or not a valid address" in err


def test_csv_quotes_topics_that_contain_commas(capsys):
    main("--subscribers", SPEC, "--format", "csv")
    out = capsys.readouterr().out
    assert '"Fraud, risk & compliance"' in out


# ------------------------------------------------------------------ the database is only read


def snapshot(path: Path) -> tuple[bytes, int, list[str]]:
    return path.read_bytes(), path.stat().st_mtime_ns, sorted(p.name for p in path.parent.iterdir())


def schema(path: Path) -> tuple[str, set[str]]:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
        return version, {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


@pytest.mark.parametrize("fmt", ["table", "csv"])
def test_db_is_not_modified(db, capsys, fmt):
    before = snapshot(db)
    assert main("--subscribers", SPEC, "--db", str(db), "--format", fmt) == 0
    assert snapshot(db) == before
    assert schema(db)[0] == str(SCHEMA_VERSION)


def test_an_older_schema_db_is_neither_migrated_nor_modified(db, capsys):
    conn = sqlite3.connect(db)  # make it look like v6: no issues table yet
    conn.executescript("DROP TABLE issues; UPDATE meta SET value = '6' WHERE key = 'schema_version';")
    conn.execute("INSERT INTO sends(run_id, profile_id, kind, sent_at, message_id, recipients_count, subject) "
                 "VALUES (1, 'tzuf', 'send', ?, '<old@m.test>', 1, 's')", (T0.isoformat(),))
    conn.commit()
    conn.close()
    db.chmod(0o444)  # a read-only file works as well
    before = snapshot(db)
    assert main("--subscribers", SPEC, "--db", str(db)) == 0
    assert snapshot(db) == before
    version, tables = schema(db)
    assert version == "6" and "issues" not in tables
    got = by_profile(table(capsys.readouterr().out)[1])
    assert got[TZUF]["last issue"] == "—" and got[TZUF]["sent"] == "0"
    assert got[TZUF]["next"] == "Thu 22 Oct"  # it was sent mail before issues existed: not new
    assert got[RON]["next"] == WELCOME_NEXT


def test_a_db_from_before_sends_has_no_history_at_all(tmp_path, capsys):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                       "INSERT INTO meta VALUES ('schema_version', '3');")
    conn.close()
    before = snapshot(path)
    assert main("--subscribers", SPEC, "--db", str(path)) == 0
    assert snapshot(path) == before
    got = by_profile(table(capsys.readouterr().out)[1])
    assert all(got[p]["next"] == WELCOME_NEXT for p in ORDER)


def test_a_missing_db_file_is_a_warning_and_the_list_still_prints(tmp_path, capsys):
    missing = tmp_path / "nope" / "digest.db"
    assert main("--subscribers", SPEC, "--db", str(missing)) == 0
    out, err = capsys.readouterr()
    assert err.startswith("warning:") and "continuing without history" in err
    assert not missing.exists() and not missing.parent.exists()  # nothing was created
    _, rows, footer = table(out)
    assert [r["profile_id"] for r in rows] == ORDER
    assert all(r["last issue"] == "—" and r["sent"] == "—" for r in rows)
    assert any("--db" in line for line in footer)


def test_a_file_that_is_not_a_database_is_a_warning_too(tmp_path, capsys):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not a sqlite database" * 20)
    before = snapshot(junk)
    assert main("--subscribers", SPEC, "--db", str(junk)) == 0
    out, err = capsys.readouterr()
    assert err.startswith("warning:") and "continuing without it" in err
    assert snapshot(junk) == before
    assert len(table(out)[1]) == 4


def test_read_history_directly(db):
    h = read_history(db)
    assert h.sent[TZUF] == 3 and h.sent[NOAM] == 1 and h.sent[DANA] == 0
    assert h.seen == {TZUF, NOAM}
    assert h.last[TZUF].kind == "daily" and h.last[TZUF].status == "sent"


# ------------------------------------------------------------------ the subscribers spec


def test_the_firestore_spec_goes_through_make_subscriber_source(monkeypatch, capsys):
    specs = fake_source(monkeypatch, fixture_result())
    assert main("--subscribers", "firestore", "--topics", str(TOPICS)) == 0
    assert specs == ["firestore"]
    assert len(table(capsys.readouterr().out)[1]) == 4


@pytest.mark.parametrize(("flag", "env", "expected"), [
    (None, None, "firestore"),  # no flag and no env: the live source
    (None, "file:x.yaml", "file:x.yaml"),  # $DIGEST_SUBSCRIBERS
    ("file:y.yaml", "file:x.yaml", "file:y.yaml"),  # the flag wins
    (None, "  ", "firestore"),
])
def test_the_subscribers_default(monkeypatch, capsys, flag, env, expected):
    specs = fake_source(monkeypatch, fixture_result())
    if env is not None:
        monkeypatch.setenv("DIGEST_SUBSCRIBERS", env)
    assert main(*(["--subscribers", flag] if flag else [])) == 0
    assert specs == [expected]


def test_a_load_error_exits_1(monkeypatch, capsys):
    fake_source(monkeypatch, LoadResult((), (), error="reading the Firestore subscribers failed (HTTP 403)"))
    assert main() == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err == "error: could not read the subscribers: reading the Firestore subscribers failed (HTTP 403)\n"


def test_an_unreadable_file_exits_1(tmp_path, capsys):
    assert main("--subscribers", f"file:{tmp_path / 'nope.yaml'}") == 1
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("error: could not read the subscribers: cannot read ")


def test_an_unexpected_exception_while_loading_exits_1_without_its_text(monkeypatch, capsys):
    fake_source(monkeypatch, RuntimeError("boom for dana@example.com"))
    assert main() == 1
    out, err = capsys.readouterr()
    assert out == "" and "RuntimeError" in err and "dana@example.com" not in err


@pytest.mark.parametrize(("spec", "message"), [
    ("bogus", "error: --subscribers must be file:<path> or firestore\n"),
    ("https://example.com/subscribers", "error: --subscribers must be file:<path> or firestore\n"),
    ("file:", "error: --subscribers file: needs a path (file:<path>)\n"),
])
def test_a_bad_spec_is_a_config_error_exit_2(capsys, spec, message):
    assert main("--subscribers", spec) == 2
    out, err = capsys.readouterr()
    assert (out, err) == ("", message)


def test_bad_firestore_credentials_are_a_config_error_exit_2(monkeypatch, capsys):
    monkeypatch.setenv("FIREBASE_SERVICE_ACCOUNT", "not a json key SECRET-MARKER")
    assert main("--subscribers", "firestore") == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("error: ") and "SECRET-MARKER" not in err


def test_a_bad_taxonomy_file_is_a_config_error_exit_2(tmp_path, capsys):
    assert main("--subscribers", SPEC, "--topics", str(tmp_path / "missing.yaml")) == 2
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("error: Cannot read taxonomy")


def test_a_config_error_comes_before_anything_is_loaded(monkeypatch, capsys):
    loaded = []
    monkeypatch.setattr(cli, "load_subscribers", lambda *a: loaded.append(a))
    assert main("--subscribers", "bogus") == 2
    assert loaded == []


# ------------------------------------------------------------------ privacy and the parser


def test_emails_are_printed_to_stdout_but_never_logged(db, caplog, capsys):
    with caplog.at_level(logging.DEBUG):
        assert main("--subscribers", SPEC, "--db", str(db)) == 0
        assert main("--subscribers", SPEC, "--db", str(db), "--format", "csv") == 0
    out, err = capsys.readouterr()
    for address in ADDRESSES:
        assert address in out
        assert address not in caplog.text and address.lower() not in caplog.text.lower()
        assert address not in err
    assert "@" not in caplog.text


def test_emails_are_not_logged_when_loading_fails(monkeypatch, caplog, capsys):
    fake_source(monkeypatch, RuntimeError("boom for dana@example.com"))
    with caplog.at_level(logging.DEBUG):
        assert main() == 1
    assert "@" not in caplog.text and "dana" not in caplog.text
    assert "dana@example.com" not in capsys.readouterr().err


def test_nothing_is_written_to_disk(db, tmp_path, monkeypatch, capsys):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    main("--subscribers", SPEC, "--db", str(db), "--topics", str(TOPICS))
    main("--subscribers", SPEC, "--db", str(db), "--topics", str(TOPICS), "--format", "csv")
    assert sorted(p.name for p in tmp_path.rglob("*")) == before


def test_the_help_explains_credentials_and_where_to_get_the_db(capsys):
    with pytest.raises(SystemExit) as ei:
        cli.build_parser().parse_args(["subscribers", "--help"])
    assert ei.value.code == 0
    text = " ".join(capsys.readouterr().out.split())
    assert "GOOGLE_APPLICATION_CREDENTIALS=/path/key.json" in text
    assert "FIREBASE_SERVICE_ACCOUNT" in text
    assert "git show origin/state:digest.db > data/digest.db" in text
    assert "--format {table,csv}" in text


def test_parser_defaults_and_the_run_subcommand_is_untouched():
    args = cli.build_parser().parse_args(["subscribers"])
    assert (args.command, args.subscribers, args.db, args.format, args.topics) == (
        "subscribers", None, None, "table", "topics.yaml")
    run = cli.build_parser().parse_args(["run", "--dry-run"])
    assert run.command == "run" and run.dry_run is True
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["subscribers", "--format", "json"])
