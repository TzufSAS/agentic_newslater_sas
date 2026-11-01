"""``python -m digest subscribers``: the admin's view of who gets the digest.

One row per active subscriber, oldest sign-up first: email, cadence, email language, topics,
profile_id, the sign-up date, the last issue recorded for the profile, how many issues were sent
and when the next regular one is due. The subscribers come from the same source ``run`` uses
(``--subscribers file:<path> | firestore``, default $DIGEST_SUBSCRIBERS, else firestore); the
issue history comes from a copy of the digest database (``--db``).

This is a LOCAL ADMIN tool: the email addresses are printed to stdout on purpose, so do not
paste the output anywhere. They are never logged and nothing is written to disk. The database
is opened read-only (``mode=ro``, plain sqlite3): it is never created, migrated or changed, so
a copy from an older schema works too (the tables it lacks just show no history).

Exit codes: 0 listed, 1 the subscribers could not be read, 2 usage or configuration error.
"""
from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from digest import schedule
from digest.subscribers import Subscriber
from digest.topics import DEFAULT_TOPICS_PATH, Taxonomy, load_taxonomy

NONE = "—"
WELCOME_NEXT = "welcome next work-day"  # a profile without history gets a welcome issue first
COLUMNS = ("email", "cadence", "lang", "topics", "profile_id", "since", "last issue", "sent", "next")
MAX_TOPICS_CHARS = 50  # the topics column of the table (the CSV keeps them whole)

_EPILOG = """\
Lists the active subscribers, oldest first. The email addresses are printed on purpose (this is a
local admin tool): do not paste the output into issues, chats or logs. Nothing is written to disk.

Credentials for --subscribers firestore (read-only access to the project's subscribers collection):
  export GOOGLE_APPLICATION_CREDENTIALS=/path/key.json     a service account key file, or
  export FIREBASE_SERVICE_ACCOUNT='{...the key JSON...}'   the key itself
(both can go into .env; FIREBASE_PROJECT_ID defaults to sas-digest-subscribe-699ec).

History: --db takes a copy of the digest database, opened read-only. The live one is on the
state branch:
  git fetch origin state && mkdir -p data && git show origin/state:digest.db > data/digest.db
Without it the last issue and sent columns are empty, and nobody is shown as new.
"""


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the ``subscribers`` subcommand (called by digest.cli.build_parser)."""
    p = sub.add_parser(
        "subscribers",
        help="list the active subscribers with their history (admin; prints email addresses)",
        description="List the active subscribers: topics, cadence, last issue, next send.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--subscribers", default=None, metavar="SPEC",
                   help="file:<path> or firestore (default: $DIGEST_SUBSCRIBERS, else firestore)")
    p.add_argument("--db", default=None, metavar="PATH",
                   help="digest database to read the history from, opened read-only "
                        "(default: no history); see the end of this help for how to get it")
    p.add_argument("--topics", default=str(DEFAULT_TOPICS_PATH),
                   help=f"topic taxonomy used to name the topics (default: {DEFAULT_TOPICS_PATH})")
    p.add_argument("--format", choices=("table", "csv"), default="table",
                   help="table (default) or csv (the same columns; totals and problems go to stderr)")
    return p


# --- history from the database ---------------------------------------------------------------


@dataclass(frozen=True)
class LastIssue:
    kind: str
    period_key: str
    status: str
    decided: date | None  # local date of decided_at


@dataclass
class History:
    """What the database knows, per profile_id."""

    last: dict[str, LastIssue] = field(default_factory=dict)
    sent: Counter[str] = field(default_factory=Counter)  # issues with status 'sent'
    seen: set[str] = field(default_factory=set)  # an issue of any status, or a real email


def _local_date(stored: str) -> date | None:
    try:
        when = datetime.fromisoformat(stored)
    except ValueError:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)  # the store writes UTC
    return when.astimezone(schedule.TZ).date()


def read_history(path: str | Path) -> History:
    """Per-profile issue history from ``path``, read-only. Raises sqlite3.Error if unreadable.

    Same notion of "seen" as ``Store.is_new_subscriber``: a profile is new until it has an issue
    row (any status) or a real email (``sends.kind = 'send'``; a preview does not count). A table
    the schema doesn't have yet (``issues`` is v7, ``sends`` v4) just contributes nothing.
    """
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        history = History()
        if "issues" in tables:
            for pid, kind, period_key, status, decided_at in conn.execute(
                "SELECT profile_id, kind, period_key, status, decided_at FROM issues ORDER BY decided_at, id"
            ):
                history.last[pid] = LastIssue(kind, period_key, status, _local_date(decided_at))
                history.seen.add(pid)
                if status == "sent":
                    history.sent[pid] += 1
        if "sends" in tables:
            history.seen.update(r[0] for r in conn.execute("SELECT DISTINCT profile_id FROM sends WHERE kind = 'send'"))
        return history
    finally:
        conn.close()


# --- rows ------------------------------------------------------------------------------------


def _day(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"  # "Sun 25 Oct", as in the issue subjects


def _last_issue_text(last: LastIssue) -> str:
    period = last.period_key.partition(":")[2] or last.period_key  # 'w:2026-10-25' -> '2026-10-25'
    text = f"{last.kind} {period} {last.status}"
    if last.decided is not None and last.decided.isoformat() != period:
        text += f" (on {last.decided.isoformat()})"  # a welcome or a catch-up: decided on another day
    return text


def _row(sub: Subscriber, taxonomy: Taxonomy, history: History | None, today: date) -> list[str]:
    topics = ", ".join(taxonomy.summarize(sub.choices)) or NONE
    last, sent, nxt = NONE, NONE, _day(schedule.next_send_date(sub.cadence, today))
    if history is not None:
        if sub.profile_id in history.last:
            last = _last_issue_text(history.last[sub.profile_id])
        sent = str(history.sent[sub.profile_id])
        if sub.profile_id not in history.seen:
            nxt = WELCOME_NEXT
    return [sub.email, sub.cadence, sub.lang, topics, sub.profile_id,
            sub.created_at.astimezone(schedule.TZ).date().isoformat(), last, sent, nxt]


def _shorten(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 3].rstrip(", ") + "..."


def _table(rows: list[list[str]]) -> list[str]:
    topics_col = COLUMNS.index("topics")
    shown = [[_shorten(c, MAX_TOPICS_CHARS) if i == topics_col else c for i, c in enumerate(r)] for r in rows]
    widths = [max(len(c) for c in col) for col in zip(COLUMNS, *shown)]
    sent_col = COLUMNS.index("sent")

    def line(cells: Iterable[str]) -> str:
        parts = [c.rjust(w) if i == sent_col else c.ljust(w) for i, (c, w) in enumerate(zip(cells, widths))]
        return "  ".join(parts).rstrip()

    return [line(COLUMNS), "  ".join("-" * w for w in widths), *(line(r) for r in shown)]


def _footer(subs: list[Subscriber], problems: tuple[str, ...], with_history: bool) -> list[str]:
    n = len(subs)
    by_cadence = Counter(s.cadence for s in subs)
    out = [f"{n} active subscriber{'' if n == 1 else 's'}: "
           + ", ".join(f"{by_cadence[c]} {c}" for c in schedule.CADENCES)]
    if not with_history:
        out.append("No history: pass --db <digest.db> for the last issues and who still gets a welcome.")
    if problems:
        out.append(f"Problems ({len(problems)}):")
        out.extend(f"  - {p}" for p in problems)  # these name uids and profile ids, never an address
    return out


# --- the command -----------------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    # Imported here, not at the top: digest.cli imports this module to register the subcommand.
    # Called through the module so that tests can replace make_subscriber_source and utcnow.
    from digest import cli

    spec = ((args.subscribers or "").strip() or os.environ.get(cli.SUBSCRIBERS_ENV_VAR, "").strip()
            or "firestore")
    try:
        source = cli.make_subscriber_source(spec)
        taxonomy = load_taxonomy(args.topics)
    except ValueError as e:  # cli.ConfigError is a ValueError
        print(f"error: {e}", file=sys.stderr)
        return 2

    loaded = cli.load_subscribers(source, taxonomy)
    if loaded.error:
        print(f"error: could not read the subscribers: {loaded.error}", file=sys.stderr)
        return 1

    history: History | None = None
    if args.db:
        if not Path(args.db).is_file():
            print(f"warning: database {args.db} is not a file; continuing without history", file=sys.stderr)
        else:
            try:
                history = read_history(args.db)
            except sqlite3.Error as e:
                print(f"warning: cannot read the history from {args.db} ({e}); continuing without it",
                      file=sys.stderr)

    today = schedule.local_date(cli.utcnow())
    subs = sorted(loaded.subscribers, key=lambda s: (s.created_at, s.uid))
    rows = [_row(s, taxonomy, history, today) for s in subs]
    footer = _footer(subs, loaded.problems, history is not None)

    if args.format == "csv":
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(COLUMNS)
        writer.writerows(rows)
        for line in footer:  # stdout stays a clean CSV
            print(line, file=sys.stderr)
    else:
        for line in _table(rows):
            print(line)
        print()
        for line in footer:
            print(line)
    return 0
