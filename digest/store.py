"""SQLite store: which items are new, what was delivered to whom, run history, source health.

Items are user-agnostic and keyed on canonical URL; what a profile has already been
shown lives in ``deliveries``. Claude's output is user-agnostic too (schema v7, one shared
call scores every item against the whole taxonomy in topics.yaml): ``item_enrichment`` holds
each item's description, primary group, one-line reason and the taxonomy version it was scored
against, ``item_topic_scores`` its sparse sub-topic scores (1..3, no row = 0); since v8 also the
Hebrew description and reason ('' for items scored before, which fall back to English); since v9
also ``language``, the ISO 639-1 code of the language the item is written in ('' = unknown, for
items scored before: selection treats it as English). Picking items for a subscriber is plain
code on top of those. ``issues`` is one decision per subscriber per
calendar period (UNIQUE profile_id + period_key): sent (with its ``sends`` row), empty (nothing to
send) or dry-run; ``record_issue`` writes the decision, its email and its deliveries together.
``item_scores`` (per-profile score and reason, before v7) is kept
as history and no longer written. What the Claude calls cost is in ``claude_calls`` (one row
per request) and ``call_source_usage`` (each call's estimated split by source). Datetimes are stored as
fixed-width ISO-8601 UTC strings (so they sort lexicographically) and are always
returned tz-aware UTC. Naive datetimes are rejected with ValueError.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType

from digest.sources.base import FetchResult, RawItem
from digest.urls import CANON_VERSION
from digest.usage import TOKEN_FIELDS, ItemSize, SourceShare, allocate, whole_call

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 9

RUN_STATUSES = frozenset({"ok", "partial", "failed"})
RUN_MODES = frozenset({"dry-run", "preview", "send"})
SEND_KINDS = frozenset({"preview", "send"})
ISSUE_STATUSES = frozenset({"sent", "empty", "dry-run"})
_ISSUE_KINDS = frozenset({"welcome", "daily", "weekly", "monthly"})
DB_KINDS = frozenset({"dry-run", "live"})
DRY_RUN_DB_NAME = "dry-run.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Keep items user-agnostic; per-user data belongs in deliveries and issues (and the legacy item_scores).

CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT CHECK (status IS NULL OR status IN ('ok', 'partial', 'failed')),
    dry_run     INTEGER NOT NULL DEFAULT 0,
    stats_json  TEXT
);

CREATE TABLE IF NOT EXISTS items (
    url               TEXT PRIMARY KEY,
    source_id         TEXT NOT NULL,
    title             TEXT NOT NULL,
    author            TEXT NOT NULL DEFAULT '',
    published_at      TEXT,
    snippet           TEXT NOT NULL DEFAULT '',
    tags_json         TEXT NOT NULL DEFAULT '[]',
    first_seen_at     TEXT NOT NULL,
    first_seen_run_id INTEGER NOT NULL REFERENCES runs(id)
);

CREATE TABLE IF NOT EXISTS source_runs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     INTEGER NOT NULL REFERENCES runs(id),
    source_id  TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    ok         INTEGER NOT NULL,
    error      TEXT,
    item_count INTEGER NOT NULL DEFAULT 0,
    new_count  INTEGER NOT NULL DEFAULT 0,
    duration_s REAL NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_items_source_seen ON items(source_id, first_seen_at);
CREATE INDEX IF NOT EXISTS idx_items_run ON items(first_seen_run_id);
CREATE INDEX IF NOT EXISTS idx_source_runs_source_fetched ON source_runs(source_id, fetched_at);
"""

# Added in schema v2. Kept separate so the v1 -> v2 migration runs exactly this.
_DELIVERIES = """
CREATE TABLE IF NOT EXISTS deliveries (
    profile_id   TEXT NOT NULL,
    item_url     TEXT NOT NULL REFERENCES items(url),
    run_id       INTEGER NOT NULL REFERENCES runs(id),
    delivered_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, item_url)
);

CREATE INDEX IF NOT EXISTS idx_items_first_seen ON items(first_seen_at);
"""

# Added in schema v3 (Claude enrichment). Runs inside one transaction together with the
# schema_version bump, so a crash halfway leaves the DB at v2 and the migration re-runs.
_V3 = """
ALTER TABLE deliveries ADD COLUMN shown INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS item_enrichment (
    item_url    TEXT PRIMARY KEY REFERENCES items(url),
    description TEXT NOT NULL,
    topic       TEXT NOT NULL,
    model       TEXT NOT NULL,
    enriched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_scores (
    profile_id TEXT NOT NULL,
    item_url   TEXT NOT NULL REFERENCES items(url),
    score      INTEGER NOT NULL CHECK (score IN (0, 1, 2, 3)),
    reason     TEXT NOT NULL,
    model      TEXT NOT NULL,
    scored_at  TEXT NOT NULL,
    PRIMARY KEY (profile_id, item_url)
);
"""

# Added in schema v4 (sending). Same one-transaction rule as v3. ``runs.mode`` is the CLI
# mode; runs from before v4 were all dry runs or (never shipped) unsent real runs.
_V4 = """
ALTER TABLE runs ADD COLUMN mode TEXT
    CHECK (mode IS NULL OR mode IN ('dry-run', 'preview', 'send'));
UPDATE runs SET mode = CASE WHEN dry_run = 1 THEN 'dry-run' ELSE 'send' END;

CREATE TABLE IF NOT EXISTS sends (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id           INTEGER NOT NULL REFERENCES runs(id),
    profile_id       TEXT NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('preview', 'send')),
    sent_at          TEXT NOT NULL,
    message_id       TEXT NOT NULL,
    recipients_count INTEGER NOT NULL,
    subject          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sends_profile_kind_sent ON sends(profile_id, kind, sent_at);
"""


# Added in schema v5: did the source's *primary* fetcher succeed (see FetchResult.primary_ok)?
# Differs from ``ok`` only when a fallback succeeded. Same one-transaction rule as v3/v4; rows
# from before v5 are backfilled in Store._migrate_v5.
_V5 = """
ALTER TABLE source_runs ADD COLUMN primary_ok INTEGER
    CHECK (primary_ok IS NULL OR primary_ok IN (0, 1));
UPDATE source_runs SET primary_ok = ok;
"""
# How run_fetcher worded a successful fallback before v5 (a warning in runs.stats_json).
_LEGACY_FALLBACK_WARNING = re.compile(r"^primary \(.+?\) failed: .*; used fallback \(.+\)$", re.DOTALL)

# Added in schema v6: Claude usage per API call, and each call's estimated split by source
# (see digest.usage). Same one-transaction rule as v3-v5; Store._migrate_v6 backfills older runs
# from runs.stats_json. ``call_type`` is deliberately open ('enrich', 'extract' today; later e.g.
# 'describe_score', 'onboard'), so it is only checked to be non-empty. ``profile_id`` is the
# subscriber the call served (NULL when it served none, e.g. 'extract'); ``source_id`` is set
# only for calls made for a single source. ``cost_usd`` NULL = unknown price. Token shares in
# call_source_usage add up exactly to their call's tokens.
_V6 = """
CREATE TABLE IF NOT EXISTS claude_calls (
    id                          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id                      INTEGER NOT NULL REFERENCES runs(id),
    call_type                   TEXT NOT NULL CHECK (call_type <> ''),
    profile_id                  TEXT,
    source_id                   TEXT,
    model                       TEXT NOT NULL,
    n_items                     INTEGER NOT NULL,
    input_tokens                INTEGER NOT NULL DEFAULT 0,
    output_tokens               INTEGER NOT NULL DEFAULT 0,
    cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_input_tokens     INTEGER NOT NULL DEFAULT 0,
    cost_usd                    REAL,
    request_id                  TEXT,
    stop_reason                 TEXT,
    error                       TEXT,
    duration_s                  REAL,
    created_at                  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_claude_calls_run ON claude_calls(run_id);
CREATE INDEX IF NOT EXISTS idx_claude_calls_created ON claude_calls(created_at);

CREATE TABLE IF NOT EXISTS call_source_usage (
    call_id                     INTEGER NOT NULL REFERENCES claude_calls(id),
    source_id                   TEXT NOT NULL,
    n_items                     INTEGER NOT NULL,
    input_tokens                INTEGER NOT NULL DEFAULT 0,
    output_tokens               INTEGER NOT NULL DEFAULT 0,
    cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_input_tokens     INTEGER NOT NULL DEFAULT 0,
    cost_usd                    REAL,
    PRIMARY KEY (call_id, source_id)
);

CREATE INDEX IF NOT EXISTS idx_call_source_usage_source ON call_source_usage(source_id);
"""

# Added in schema v7 (shared scoring): one shared Claude call per batch of items returns a neutral
# description, a shared one-line reason, one primary group and sparse sub-topic scores, for all
# subscribers at once. Same one-transaction rule as v3-v6 (Store._migrate_v7; a crash leaves the
# DB at v6). item_enrichment gets the primary ``group_id`` (its label goes to the old NOT NULL
# ``topic`` column), the ``reason`` and the ``taxonomy_version`` (topics.yaml) the item was scored
# against; pre-v7 rows get 0 and NULL group_id/reason, so they are scored again.
# ``item_topic_scores`` is sparse: a sub-topic without a row scores 0, so "has been scored" is
# ``item_enrichment.taxonomy_version >= 1``, never "has score rows". ``issues`` records one
# decision per subscriber per calendar period (``period_key`` like 'd:2026-10-25',
# 'w:<Sunday date>', 'm:<first-Sunday date>', local dates): 'sent' (``send_id`` is the email),
# 'empty' or 'dry-run'; used from the next milestone. ``item_scores`` (per-profile scores) is
# kept as history and no longer written by the pipeline.
_V7 = """
ALTER TABLE item_enrichment ADD COLUMN group_id TEXT;
ALTER TABLE item_enrichment ADD COLUMN reason TEXT;
ALTER TABLE item_enrichment ADD COLUMN taxonomy_version INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS item_topic_scores (
    item_url TEXT NOT NULL REFERENCES items(url),
    topic_id TEXT NOT NULL,
    score    INTEGER NOT NULL CHECK (score IN (1, 2, 3)),
    PRIMARY KEY (item_url, topic_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS issues (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     INTEGER NOT NULL REFERENCES runs(id),
    profile_id TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('welcome', 'daily', 'weekly', 'monthly')),
    period_key TEXT NOT NULL,
    status     TEXT NOT NULL CHECK (status IN ('sent', 'empty', 'dry-run')),
    send_id    INTEGER REFERENCES sends(id),
    n_shown    INTEGER NOT NULL DEFAULT 0,
    decided_at TEXT NOT NULL,
    CHECK ((status = 'sent') = (send_id IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_issues_profile_period ON issues(profile_id, period_key);
"""

# Added in schema v8 (Hebrew emails): the shared call also writes the description and reason in
# Hebrew. Same one-transaction rule as v3-v7 (Store._migrate_v8). Rows from before get '' and are
# NOT scored again: their Hebrew-language readers see the English text until they age out.
_V8 = """
ALTER TABLE item_enrichment ADD COLUMN description_he TEXT NOT NULL DEFAULT '';
ALTER TABLE item_enrichment ADD COLUMN reason_he TEXT NOT NULL DEFAULT ''
"""

# Added in schema v9: the shared call also reports the language the item is written in. Same
# one-transaction rule (Store._migrate_v9). Rows from before get '' (unknown, read as English)
# and are NOT scored again.
_V9 = """
ALTER TABLE item_enrichment ADD COLUMN language TEXT NOT NULL DEFAULT ''
"""
CLAUDE_USAGE_BY = frozenset({"source", "call_type", "profile", "run"})


@dataclass(frozen=True)
class SendRecord:
    """One email that went out: the real digest (``send``) or a ``preview``."""

    run_id: int
    profile_id: str
    kind: str  # preview | send
    sent_at: datetime
    message_id: str
    recipients_count: int
    subject: str


@dataclass(frozen=True)
class IssueRecord:
    """One decision about one subscriber's issue for one calendar period (``period_key``, e.g.
    'd:2026-10-25'): 'sent' (``send_id`` is the email in ``sends``), 'empty' (nothing to send) or
    'dry-run'. ``n_shown`` is how many items the issue holds. ``send_id`` is None on a record
    you pass to ``record_issue`` (it assigns the id) and set on a 'sent' one read back."""

    run_id: int
    profile_id: str
    kind: str  # welcome | daily | weekly | monthly
    period_key: str
    status: str  # sent | empty | dry-run
    n_shown: int
    decided_at: datetime
    send_id: int | None = None


@dataclass(frozen=True)
class ClaudeCall:
    """One Claude API request (failed, refused and retried ones included) and its split by source."""

    call_type: str  # enrich | extract | ... (open set)
    model: str
    n_items: int
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    cost_usd: float | None = None
    request_id: str | None = None
    stop_reason: str | None = None
    error: str | None = None
    duration_s: float | None = None
    profile_id: str | None = None
    source_id: str | None = None
    sources: tuple[SourceShare, ...] = ()

    @classmethod
    def from_record(cls, call_type: str, rec: dict, **kw) -> ClaudeCall:
        """From a digest.enrich.CallRecord.as_dict()-shaped dict (also what fetchers report)."""
        cost, duration = rec.get("cost_usd"), rec.get("duration_s")
        return cls(
            call_type=call_type,
            model=str(rec.get("model") or "unknown"),
            n_items=int(rec.get("n_items") or 0),
            **{f: int(rec.get(f) or 0) for f in TOKEN_FIELDS},
            cost_usd=None if cost is None else float(cost),
            request_id=rec.get("request_id") if isinstance(rec.get("request_id"), str) else None,
            stop_reason=rec.get("stop_reason") if isinstance(rec.get("stop_reason"), str) else None,
            error=rec.get("error") if isinstance(rec.get("error"), str) else None,
            duration_s=None if duration is None else float(duration),
            **kw,
        )


@dataclass(frozen=True)
class Enrichment:
    """User-agnostic Claude output for one item."""

    item_url: str
    description: str
    topic: str
    model: str
    enriched_at: datetime


@dataclass(frozen=True)
class Score:
    """Claude's score of one item for one profile."""

    profile_id: str
    item_url: str
    score: int  # 0..3
    reason: str
    model: str
    scored_at: datetime


@dataclass(frozen=True)
class SharedEnrichment:
    """The shared (subscriber-agnostic) Claude output for one item, scored against taxonomy
    version ``taxonomy_version``. ``scores`` is sparse: sub-topic id -> 1..3, a sub-topic not
    in it scores 0. It is kept as a read-only copy, so instances stay immutable (and compare
    equal to one built from a plain dict)."""

    item_url: str
    description: str
    group_id: str
    group_label: str  # also written to the legacy NOT NULL item_enrichment.topic column
    reason: str
    scores: Mapping[str, int] = field(hash=False)
    model: str
    enriched_at: datetime
    taxonomy_version: int  # >= 1; 0 only for pre-v7 rows, see Store.get_shared
    description_he: str = ""  # Hebrew; "" when there is none (pre-v8 rows): use the English
    reason_he: str = ""
    language: str = ""  # ISO 639-1 code of the item's language; "" = unknown (pre-v9 rows)

    def __post_init__(self) -> None:
        object.__setattr__(self, "scores", MappingProxyType(dict(self.scores)))


@dataclass(frozen=True)
class SourceHealth:
    source_id: str
    last_attempt_at: datetime | None
    last_ok_at: datetime | None
    last_error: str | None  # error of the most recent attempt if it failed, else None
    consecutive_failures: int
    last_new_item_at: datetime | None  # newest first_seen_at among this source's items
    first_attempt_at: datetime | None


def _to_db(dt: datetime, name: str = "datetime") -> str:
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime, got {dt!r}")
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _from_db(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value).astimezone(UTC)


class Store:
    """``kind`` ("dry-run" or "live") is written to ``meta.db_kind`` when the DB is created.
    An existing DB without it gets ``dry-run`` iff its file name is ``dry-run.db``, else
    ``live``. Dry runs mark deliveries only in a ``dry-run`` DB (see digest.pipeline)."""

    def __init__(self, path: str | Path, kind: str | None = None):
        if kind is not None and kind not in DB_KINDS:
            raise ValueError(f"kind must be one of {sorted(DB_KINDS)}, got {kind!r}")
        path_str = str(path)
        self.path = path_str
        if path_str != ":memory:":
            Path(path_str).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit; multi-statement writes use _tx() explicitly.
        self._conn = sqlite3.connect(path_str, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            created = self._init_schema()
            self.db_kind = self._init_db_kind(kind if created else None)
        except Exception:
            self._conn.close()
            raise

    # -- lifecycle ---------------------------------------------------------

    def _init_schema(self) -> bool:
        """Create or migrate the schema. Returns True when the DB was new."""
        self._conn.executescript(_SCHEMA)
        row = self._conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None:
            # New DB: build v2, then apply the v3 step, so new and migrated DBs are identical.
            self._conn.executescript(_DELIVERIES)
            self._conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '2')")
            version = 2
        else:
            version = int(row["value"])
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema_version {version} is newer than supported {SCHEMA_VERSION}"
                )
            if version < 2:
                # v1 -> v2: add deliveries. Items already in a v1 DB count as undelivered.
                self._conn.executescript(_DELIVERIES)
                self._conn.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
                logger.info("migrated database schema from v%d to v2", version)
        if version < 3:
            # v2 -> v3: Claude enrichment tables + deliveries.shown (existing rows were shown).
            self._conn.executescript(
                "BEGIN;\n" + _V3 + "\nUPDATE meta SET value = '3' WHERE key = 'schema_version';\nCOMMIT;"
            )
            if row is not None:
                logger.info("migrated database schema from v%d to v3", version)
        if version < 4:
            # v3 -> v4: runs.mode + sends.
            self._conn.executescript(
                "BEGIN;\n" + _V4 + "\nUPDATE meta SET value = '4' WHERE key = 'schema_version';\nCOMMIT;"
            )
            if row is not None:
                logger.info("migrated database schema from v%d to v4", version)
        if version < 5:
            # v4 -> v5: source_runs.primary_ok.
            n = self._migrate_v5()
            if row is not None:
                logger.info(
                    "migrated database schema from v%d to v5 (%d earlier fallback run(s) marked primary_ok = 0)",
                    version, n,
                )
        if version < 6:
            # v5 -> v6: claude_calls + call_source_usage, backfilled from run stats.
            n = self._migrate_v6()
            if row is not None:
                logger.info(
                    "migrated database schema from v%d to v6 (%d Claude call(s) backfilled from run stats)",
                    version, n,
                )
        if version < 7:
            # v6 -> v7: shared scoring (item_enrichment columns, item_topic_scores) + issues.
            n = self._migrate_v7()
            if row is not None:
                logger.info(
                    "migrated database schema from v%d to v7 (%d enriched item(s) to be scored again)",
                    version, n,
                )
        if version < 8:
            # v7 -> v8: Hebrew description and reason columns on item_enrichment.
            self._migrate_v8()
            if row is not None:
                logger.info("migrated database schema from v%d to v8", version)
        if version < 9:
            # v8 -> v9: the item's language column on item_enrichment.
            self._migrate_v9()
            if row is not None:
                logger.info("migrated database schema from v%d to v9", version)
        self._record_canon_version()
        return row is None

    def _migrate_v5(self) -> int:
        """Add source_runs.primary_ok in one transaction (a crash leaves the DB at v4).

        Existing rows get ``primary_ok = ok``, except ok rows whose run stats show that the
        fallback was used (the pre-v5 "primary (...) failed: ...; used fallback (...)" warning):
        those get 0. Returns how many rows were marked that way.
        """
        with self._tx() as conn:
            for stmt in filter(str.strip, _V5.split(";")):
                conn.execute(stmt)
            fallback_rows = []
            for r in conn.execute(
                "SELECT sr.id, sr.source_id, r.stats_json FROM source_runs sr JOIN runs r ON r.id = sr.run_id "
                "WHERE sr.ok = 1 AND r.stats_json IS NOT NULL"
            ).fetchall():
                try:
                    stats = json.loads(r["stats_json"])
                    warnings = stats["sources"][r["source_id"]].get("warnings") or []
                except (ValueError, TypeError, KeyError, AttributeError):
                    continue
                if any(isinstance(w, str) and _LEGACY_FALLBACK_WARNING.match(w) for w in warnings):
                    fallback_rows.append((r["id"],))
            conn.executemany("UPDATE source_runs SET primary_ok = 0 WHERE id = ?", fallback_rows)
            conn.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
        return len(fallback_rows)

    def _migrate_v6(self) -> int:
        """Add the Claude usage tables in one transaction (a crash leaves the DB at v5 and the
        migration simply runs again), with one ``claude_calls`` row per call found in older
        runs' stats_json. A run whose stats can't be read is skipped (and logged); it never
        stops the migration. Returns how many call rows were backfilled."""
        with self._tx() as conn:
            for stmt in filter(str.strip, _V6.split(";")):
                conn.execute(stmt)
            n = 0
            for run in conn.execute(
                "SELECT id, started_at, stats_json FROM runs WHERE stats_json IS NOT NULL ORDER BY id"
            ).fetchall():
                try:
                    calls = self._backfill_calls(conn, run)
                except (ValueError, TypeError, KeyError, AttributeError) as e:
                    logger.warning("v6 backfill: skipping run %s, unreadable stats (%s: %s)",
                                   run["id"], type(e).__name__, e)
                    continue
                for call in calls:
                    self._insert_claude_call(conn, run["id"], call, run["started_at"])
                n += len(calls)
            conn.execute("UPDATE meta SET value = '6' WHERE key = 'schema_version'")
        return n

    def _migrate_v7(self) -> int:
        """Add the shared-scoring columns and tables and ``issues`` in one transaction (a crash
        leaves the DB at v6 and the migration simply runs again). Existing item_enrichment rows
        keep their description and topic and get taxonomy_version 0, i.e. they need the shared
        call again. Returns how many such rows there are."""
        with self._tx() as conn:
            for stmt in filter(str.strip, _V7.split(";")):
                conn.execute(stmt)
            n = conn.execute("SELECT COUNT(*) FROM item_enrichment").fetchone()[0]
            conn.execute("UPDATE meta SET value = '7' WHERE key = 'schema_version'")
        return int(n)

    def _migrate_v8(self) -> None:
        """Add item_enrichment.description_he / reason_he ('' on existing rows) in one
        transaction (a crash leaves the DB at v7 and the migration simply runs again)."""
        with self._tx() as conn:
            for stmt in filter(str.strip, _V8.split(";")):
                conn.execute(stmt)
            conn.execute("UPDATE meta SET value = '8' WHERE key = 'schema_version'")

    def _migrate_v9(self) -> None:
        """Add item_enrichment.language ('' on existing rows) in one transaction (a crash leaves
        the DB at v8 and the migration simply runs again)."""
        with self._tx() as conn:
            for stmt in filter(str.strip, _V9.split(";")):
                conn.execute(stmt)
            conn.execute("UPDATE meta SET value = '9' WHERE key = 'schema_version'")

    @classmethod
    def _backfill_calls(cls, conn: sqlite3.Connection, run: sqlite3.Row) -> list[ClaudeCall]:
        """The Claude calls recorded in one pre-v6 run's stats, in the order the pipeline makes
        them (fetch-time extraction first, then enrichment). Raises on malformed stats."""
        from digest import enrich as en  # only needed for this one-time backfill

        stats = json.loads(run["stats_json"])
        if not isinstance(stats, dict):
            raise ValueError("stats_json is not an object")
        calls: list[ClaudeCall] = []
        for sid, s in (stats.get("sources") or {}).items():
            for rec in ((s or {}).get("claude") or {}).get("calls") or []:
                calls.append(ClaudeCall.from_record("extract", rec, source_id=sid, sources=tuple(whole_call(rec, sid))))
        enrich_calls = (stats.get("enrichment") or {}).get("calls") or []
        if not enrich_calls:
            return calls
        profile_id = cls._backfill_profile(conn, run)
        prompt_chars, sizes = cls._backfill_item_sizes(conn, run["started_at"], profile_id)
        for rec in enrich_calls:
            rates = en.token_rates(
                str(rec.get("model")), int(rec.get("input_tokens") or 0),
                int(rec.get("cache_creation_input_tokens") or 0), int(rec.get("cache_read_input_tokens") or 0),
            )
            # Which item went to which call is not recorded; when a run made several calls
            # (chunks, retries) each is split by the mix of all items the run enriched.
            calls.append(ClaudeCall.from_record(
                "enrich", rec, profile_id=profile_id, sources=tuple(allocate(rec, sizes, prompt_chars, rates)),
            ))
        return calls

    @staticmethod
    def _backfill_profile(conn: sqlite3.Connection, run: sqlite3.Row) -> str | None:
        """The profile a pre-v6 run scored for (runs has no profile_id): the scores it wrote
        (scored_at is the run's start time), else its sends, else its deliveries. None if
        unknown or ambiguous."""
        for sql, param in (
            ("SELECT DISTINCT profile_id FROM item_scores WHERE scored_at = ?", run["started_at"]),
            ("SELECT DISTINCT profile_id FROM sends WHERE run_id = ?", run["id"]),
            ("SELECT DISTINCT profile_id FROM deliveries WHERE run_id = ?", run["id"]),
        ):
            rows = conn.execute(sql, (param,)).fetchall()
            if rows:
                return rows[0][0] if len(rows) == 1 else None
        return None

    @staticmethod
    def _backfill_item_sizes(
        conn: sqlite3.Connection, started_at: str, profile_id: str | None
    ) -> tuple[int, list[ItemSize]]:
        """(approximate prompt chars, item sizes) of what a pre-v6 run sent to Claude.

        The pipeline stamps enrichment and scores with the run's start time, so the run's items
        are the item_enrichment rows with ``enriched_at = started_at`` (an item re-enriched by a
        later run has moved on and is missed). Payloads are rebuilt from ``items`` with the
        source id standing in for the source's display name, answers from the stored
        description/topic/score/reason, and the prompt from the current templates without the
        profile text, so the sizes are close to, not exactly, what was sent.
        """
        from digest import enrich as en

        rows = conn.execute(
            "SELECT i.source_id, i.title, i.published_at, i.tags_json, i.snippet, "
            "e.description, e.topic, s.score, s.reason "
            "FROM item_enrichment e JOIN items i ON i.url = e.item_url "
            "LEFT JOIN item_scores s ON s.item_url = e.item_url AND s.profile_id IS ? AND s.scored_at = e.enriched_at "
            "WHERE e.enriched_at = ? ORDER BY i.published_at IS NULL, i.published_at DESC, i.rowid ASC",
            (profile_id, started_at),
        ).fetchall()
        payloads, sizes = [], []
        for n, r in enumerate(rows, start=1):
            published = _from_db(r["published_at"])
            payload = {
                "id": f"i{n}",
                "title": r["title"],
                "source": r["source_id"],
                "published": published.date().isoformat() if published else None,
                "tags": json.loads(r["tags_json"]),
                "snippet": r["snippet"],
            }
            answer = {"id": f"i{n}", "topic": r["topic"], "description": r["description"],
                      "score": r["score"] if r["score"] is not None else 0, "reason": r["reason"] or ""}
            payloads.append(payload)
            sizes.append(ItemSize(r["source_id"], len(en._safe_json(payload)),
                                  len(json.dumps(answer, ensure_ascii=False))))
        user = en.LEGACY_USER_TEMPLATE.format(interests="", topics="[]", items=en._safe_json(payloads), n=len(payloads))
        return len(en.LEGACY_SYSTEM_PROMPT) + len(user), sizes

    def _init_db_kind(self, kind_for_new_db: str | None) -> str:
        row = self._conn.execute("SELECT value FROM meta WHERE key = 'db_kind'").fetchone()
        if row is not None:
            if row["value"] not in DB_KINDS:
                raise RuntimeError(f"unknown db_kind {row['value']!r} in {self.path}")
            return row["value"]
        if kind_for_new_db is not None:
            kind = kind_for_new_db
        else:
            # New DB without an explicit kind, or a DB from before db_kind existed.
            kind = "dry-run" if Path(self.path).name == DRY_RUN_DB_NAME else "live"
        self._conn.execute("INSERT INTO meta(key, value) VALUES ('db_kind', ?)", (kind,))
        return kind

    def _record_canon_version(self) -> None:
        """Remember which canonicalization rules produced the stored item URLs.

        Changing digest.urls.canonicalize_url requires bumping CANON_VERSION and
        re-keying items.url / deliveries.item_url; until then old items would come back
        as new. The mismatch is only logged here.
        """
        row = self._conn.execute("SELECT value FROM meta WHERE key = 'canon_version'").fetchone()
        if row is None:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES ('canon_version', ?)", (str(CANON_VERSION),)
            )
        elif int(row["value"]) != CANON_VERSION:
            logger.warning(
                "stored URLs use canon_version %s but the code is at %d; items need re-keying",
                row["value"], CANON_VERSION,
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # -- runs --------------------------------------------------------------

    def start_run(self, started_at: datetime, dry_run: bool, mode: str | None = None) -> int:
        """``mode`` defaults to "dry-run" / "send" from ``dry_run``. Only "dry-run" runs have
        ``dry_run = 1``; previews fetch for real and count for source windows."""
        if mode is None:
            mode = "dry-run" if dry_run else "send"
        if mode not in RUN_MODES:
            raise ValueError(f"mode must be one of {sorted(RUN_MODES)}, got {mode!r}")
        if bool(dry_run) != (mode == "dry-run"):
            raise ValueError(f"dry_run={dry_run!r} does not match mode {mode!r}")
        cur = self._conn.execute(
            "INSERT INTO runs(started_at, dry_run, mode) VALUES (?, ?, ?)",
            (_to_db(started_at, "started_at"), int(bool(dry_run)), mode),
        )
        return int(cur.lastrowid)

    def finish_run(self, run_id: int, finished_at: datetime, status: str, stats: dict) -> None:
        if status not in RUN_STATUSES:
            raise ValueError(f"status must be one of {sorted(RUN_STATUSES)}, got {status!r}")
        finished = _to_db(finished_at, "finished_at")
        stats_json = json.dumps(stats, sort_keys=True)
        cur = self._conn.execute(
            "UPDATE runs SET finished_at = ?, status = ?, stats_json = ? WHERE id = ?",
            (finished, status, stats_json, run_id),
        )
        if cur.rowcount == 0:
            raise ValueError(f"unknown run_id {run_id}")

    # -- items -------------------------------------------------------------

    @staticmethod
    def _insert_items(
        conn: sqlite3.Connection, run_id: int, items: Iterable[RawItem], seen: str
    ) -> list[RawItem]:
        new: list[RawItem] = []
        for item in items:
            published = (
                _to_db(item.published_at, "published_at") if item.published_at is not None else None
            )
            cur = conn.execute(
                "INSERT OR IGNORE INTO items(url, source_id, title, author, published_at, "
                "snippet, tags_json, first_seen_at, first_seen_run_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item.url,
                    item.source_id,
                    item.title,
                    item.author,
                    published,
                    item.snippet,
                    json.dumps(list(item.tags)),
                    seen,
                    run_id,
                ),
            )
            if cur.rowcount == 1:
                new.append(item)
        return new

    def add_items(self, run_id: int, items: Iterable[RawItem], seen_at: datetime) -> list[RawItem]:
        """Insert items whose url is not stored yet; return only the new ones, in input order."""
        seen = _to_db(seen_at, "seen_at")
        with self._tx() as conn:
            return self._insert_items(conn, run_id, items, seen)

    @staticmethod
    def _row_to_item(r: sqlite3.Row) -> RawItem:
        return RawItem(
            url=r["url"],
            title=r["title"],
            source_id=r["source_id"],
            published_at=_from_db(r["published_at"]),
            author=r["author"],
            snippet=r["snippet"],
            tags=tuple(json.loads(r["tags_json"])),
        )

    def items_for_run(self, run_id: int) -> list[RawItem]:
        rows = self._conn.execute(
            "SELECT * FROM items WHERE first_seen_run_id = ? "
            "ORDER BY published_at IS NULL, published_at DESC, rowid ASC",
            (run_id,),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    # -- deliveries --------------------------------------------------------

    def items_needing_enrichment(self, since_first_seen: datetime, taxonomy_version: int) -> list[RawItem]:
        """Items first seen at/after ``since_first_seen`` that still need the shared Claude call:
        no item_enrichment row yet, or one scored against a taxonomy older than
        ``taxonomy_version`` (pre-v7 rows are version 0). Newest published first, undated last.
        """
        if not isinstance(taxonomy_version, int) or isinstance(taxonomy_version, bool) or taxonomy_version < 1:
            raise ValueError(f"taxonomy_version must be an int >= 1, got {taxonomy_version!r}")
        rows = self._conn.execute(
            "SELECT i.* FROM items i LEFT JOIN item_enrichment e ON e.item_url = i.url "
            "WHERE i.first_seen_at >= ? AND (e.item_url IS NULL OR e.taxonomy_version < ?) "
            "ORDER BY i.published_at IS NULL, i.published_at DESC, i.rowid ASC",
            (_to_db(since_first_seen, "since_first_seen"), taxonomy_version),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def undelivered_items(self, profile_id: str, since_first_seen: datetime) -> list[RawItem]:
        """Items not yet delivered to ``profile_id`` and first seen at/after ``since_first_seen``.

        Newest published first, undated last.
        """
        rows = self._conn.execute(
            "SELECT i.* FROM items i WHERE i.first_seen_at >= ? AND NOT EXISTS ("
            "  SELECT 1 FROM deliveries d WHERE d.profile_id = ? AND d.item_url = i.url) "
            "ORDER BY i.published_at IS NULL, i.published_at DESC, i.rowid ASC",
            (_to_db(since_first_seen, "since_first_seen"), profile_id),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def mark_delivered(
        self,
        profile_id: str,
        run_id: int,
        urls: Iterable[str],
        delivered_at: datetime,
        shown_urls: Iterable[str] | None = None,
    ) -> int:
        """Record that ``urls`` were handled for ``profile_id`` in ``run_id``; returns how many were new.

        ``shown_urls`` (a subset of ``urls``) are the ones actually in the digest; the rest
        were considered but not shown (score 0, or beyond the digest cap) and get
        ``shown = 0``. With ``shown_urls=None`` every url counts as shown.
        Already-delivered urls keep their original delivery row.
        """
        with self._tx() as conn:
            return self._insert_deliveries(conn, profile_id, run_id, urls, delivered_at, shown_urls)

    @staticmethod
    def _insert_deliveries(
        conn: sqlite3.Connection,
        profile_id: str,
        run_id: int,
        urls: Iterable[str],
        delivered_at: datetime,
        shown_urls: Iterable[str] | None,
    ) -> int:
        at = _to_db(delivered_at, "delivered_at")
        shown = None if shown_urls is None else set(shown_urls)
        n = 0
        for url in urls:
            cur = conn.execute(
                "INSERT OR IGNORE INTO deliveries(profile_id, item_url, run_id, delivered_at, shown) "
                "VALUES (?, ?, ?, ?, ?)",
                (profile_id, url, run_id, at, int(shown is None or url in shown)),
            )
            n += cur.rowcount
        return n

    def record_send_and_deliver(
        self,
        send: SendRecord,
        urls: Iterable[str],
        delivered_at: datetime,
        shown_urls: Iterable[str] | None = None,
    ) -> int:
        """After a successful real send: record it and mark ``urls`` delivered, atomically.

        Returns how many deliveries were new (see ``mark_delivered``).
        """
        if send.kind != "send":
            raise ValueError("record_send_and_deliver is only for kind='send'; use record_send")
        with self._tx() as conn:
            self._insert_send(conn, send)
            return self._insert_deliveries(conn, send.profile_id, send.run_id, urls, delivered_at, shown_urls)

    def record_send(self, send: SendRecord) -> None:
        """Record an email without delivering anything (previews)."""
        with self._tx() as conn:
            self._insert_send(conn, send)

    @staticmethod
    def _insert_send(conn: sqlite3.Connection, send: SendRecord) -> int:
        if send.kind not in SEND_KINDS:
            raise ValueError(f"kind must be one of {sorted(SEND_KINDS)}, got {send.kind!r}")
        cur = conn.execute(
            "INSERT INTO sends(run_id, profile_id, kind, sent_at, message_id, recipients_count, subject) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (send.run_id, send.profile_id, send.kind, _to_db(send.sent_at, "sent_at"),
             send.message_id, int(send.recipients_count), send.subject),
        )
        return int(cur.lastrowid)

    def last_sent_at(self, profile_id: str, kind: str = "send") -> datetime | None:
        """When the newest email of ``kind`` went to ``profile_id`` (None if never)."""
        row = self._conn.execute(
            "SELECT MAX(sent_at) AS t FROM sends WHERE profile_id = ? AND kind = ?", (profile_id, kind)
        ).fetchone()
        return _from_db(row["t"])

    def last_sent_run_started_at(self, profile_id: str, kind: str = "send") -> datetime | None:
        """When the run that sent the newest email of ``kind`` to ``profile_id`` started (None if
        never)."""
        row = self._conn.execute(
            "SELECT r.started_at AS t FROM sends s JOIN runs r ON r.id = s.run_id"
            " WHERE s.profile_id = ? AND s.kind = ? ORDER BY s.sent_at DESC, s.id DESC LIMIT 1",
            (profile_id, kind),
        ).fetchone()
        return _from_db(row["t"]) if row else None

    def sends(self, profile_id: str | None = None) -> list[SendRecord]:
        rows = self._conn.execute(
            "SELECT * FROM sends" + (" WHERE profile_id = ?" if profile_id else "") + " ORDER BY id",
            (profile_id,) if profile_id else (),
        ).fetchall()
        return [
            SendRecord(r["run_id"], r["profile_id"], r["kind"], _from_db(r["sent_at"]), r["message_id"],
                       r["recipients_count"], r["subject"])
            for r in rows
        ]

    # -- issues --------------------------------------------------------------

    @staticmethod
    def _row_to_issue(r: sqlite3.Row) -> IssueRecord:
        return IssueRecord(
            run_id=r["run_id"], profile_id=r["profile_id"], kind=r["kind"], period_key=r["period_key"],
            status=r["status"], n_shown=r["n_shown"], decided_at=_from_db(r["decided_at"]),
            send_id=r["send_id"],
        )

    def issue_for_period(self, profile_id: str, period_key: str) -> IssueRecord | None:
        """The decision already recorded for ``profile_id`` in ``period_key`` (any status), else None."""
        row = self._conn.execute(
            "SELECT * FROM issues WHERE profile_id = ? AND period_key = ?", (profile_id, period_key)
        ).fetchone()
        return None if row is None else self._row_to_issue(row)

    def issues(self, profile_id: str | None = None) -> list[IssueRecord]:
        """Recorded issue decisions (of one profile, or all), oldest first (by id)."""
        rows = self._conn.execute(
            "SELECT * FROM issues" + (" WHERE profile_id = ?" if profile_id is not None else "") + " ORDER BY id",
            (profile_id,) if profile_id is not None else (),
        ).fetchall()
        return [self._row_to_issue(r) for r in rows]

    def is_new_subscriber(self, profile_id: str) -> bool:
        """True while ``profile_id`` has never been dealt with: no issue row of any status (a
        'dry-run' or 'empty' decision counts) and no real email (``sends.kind = 'send'``; a
        'preview' does not count). A profile that was sent mail before issues existed is not new."""
        row = self._conn.execute(
            "SELECT EXISTS(SELECT 1 FROM issues WHERE profile_id = :p) "
            "OR EXISTS(SELECT 1 FROM sends WHERE profile_id = :p AND kind = 'send') AS seen",
            {"p": profile_id},
        ).fetchone()
        return not row["seen"]

    def record_issue(
        self,
        issue: IssueRecord,
        *,
        send: SendRecord | None,
        deliver: Iterable[str],
        shown: Iterable[str],
        delivered_at: datetime,
    ) -> int:
        """Record one issue decision atomically: the email (``send``), the issue row and the deliveries.

        ``send`` is given iff ``issue.status == 'sent'``; it must be kind 'send' with the issue's
        profile_id and run_id, and the issue row gets its id (``issue.send_id`` must be None).
        ``deliver`` are the item urls handled for this profile (existing delivery rows are kept),
        ``shown`` (a subset of ``deliver``) the ones in the issue; the rest get ``shown = 0``.
        Returns how many delivery rows were new. ValueError for an invalid issue, a send that does
        not fit it or ``shown`` not within ``deliver``, before the DB is touched; a violated
        constraint (the profile already has an issue for ``period_key``, unknown run or item url)
        raises sqlite3.IntegrityError. Either way nothing of the call is kept.
        """
        if issue.kind not in _ISSUE_KINDS:
            raise ValueError(f"issue kind must be one of {sorted(_ISSUE_KINDS)}, got {issue.kind!r}")
        if issue.status not in ISSUE_STATUSES:
            raise ValueError(f"issue status must be one of {sorted(ISSUE_STATUSES)}, got {issue.status!r}")
        for name in ("profile_id", "period_key"):
            if not isinstance(getattr(issue, name), str) or not getattr(issue, name):
                raise ValueError(f"issue {name} must be a non-empty string, got {getattr(issue, name)!r}")
        if not isinstance(issue.n_shown, int) or isinstance(issue.n_shown, bool) or issue.n_shown < 0:
            raise ValueError(f"issue n_shown must be an int >= 0, got {issue.n_shown!r}")
        if issue.status == "empty" and issue.n_shown != 0:
            raise ValueError(f"an empty issue shows nothing, got n_shown {issue.n_shown!r}")
        if issue.send_id is not None:
            raise ValueError("issue.send_id is assigned by record_issue; pass the email as send=")
        decided = _to_db(issue.decided_at, "decided_at")
        _to_db(delivered_at, "delivered_at")
        if send is not None:
            _to_db(send.sent_at, "sent_at")
        if issue.status == "sent":
            if send is None:
                raise ValueError("a 'sent' issue needs its send record")
            if send.kind != "send":
                raise ValueError(f"the send of an issue must have kind 'send', got {send.kind!r}")
            if send.profile_id != issue.profile_id:
                raise ValueError("the send belongs to another profile than the issue")
            if send.run_id != issue.run_id:
                raise ValueError("the send belongs to another run than the issue")
        elif send is not None:
            raise ValueError(f"a {issue.status!r} issue has no email; send must be None")
        urls = list(dict.fromkeys(deliver))
        shown_urls = set(shown)
        if not shown_urls <= set(urls):
            raise ValueError(f"shown urls not in deliver: {sorted(shown_urls - set(urls))}")
        with self._tx() as conn:
            send_id = None if send is None else self._insert_send(conn, send)
            conn.execute(
                "INSERT INTO issues(run_id, profile_id, kind, period_key, status, send_id, n_shown, decided_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (issue.run_id, issue.profile_id, issue.kind, issue.period_key, issue.status, send_id,
                 issue.n_shown, decided),
            )
            return self._insert_deliveries(conn, issue.profile_id, issue.run_id, urls, delivered_at, shown_urls)

    def collected_on(self, start: datetime, end: datetime, *, include_dry_runs: bool = False) -> bool:
        """Did a run that fetched successfully (status ok or partial) start in ``[start, end)``?

        Runs of mode 'dry-run' count only with ``include_dry_runs``. Both bounds must be
        timezone-aware; ``end`` before ``start`` is a ValueError (equal bounds: always False).
        """
        lo, hi = _to_db(start, "start"), _to_db(end, "end")
        if hi < lo:
            raise ValueError(f"end {end!r} is before start {start!r}")
        row = self._conn.execute(
            "SELECT EXISTS(SELECT 1 FROM runs WHERE status IN ('ok', 'partial') "
            "AND started_at >= ? AND started_at < ?"
            + ("" if include_dry_runs else " AND (mode IS NULL OR mode <> 'dry-run')")
            + ") AS found",
            (lo, hi),
        ).fetchone()
        return bool(row["found"])

    # -- enrichment ----------------------------------------------------------

    def _select_in(self, sql: str, params_head: tuple, urls: list[str]) -> list[sqlite3.Row]:
        """Run ``sql`` (with one ``IN ({})``) over ``urls`` in batches below SQLite's variable limit."""
        rows: list[sqlite3.Row] = []
        for i in range(0, len(urls), 500):
            batch = urls[i : i + 500]
            marks = ",".join("?" * len(batch))
            rows.extend(self._conn.execute(sql.format(marks), (*params_head, *batch)).fetchall())
        return rows

    def get_enrichment(self, urls: Iterable[str]) -> dict[str, Enrichment]:
        """Stored description/topic for those of ``urls`` that have one."""
        rows = self._select_in(
            "SELECT * FROM item_enrichment WHERE item_url IN ({})", (), list(dict.fromkeys(urls))
        )
        return {
            r["item_url"]: Enrichment(
                item_url=r["item_url"],
                description=r["description"],
                topic=r["topic"],
                model=r["model"],
                enriched_at=_from_db(r["enriched_at"]),
            )
            for r in rows
        }

    def get_scores(self, profile_id: str, urls: Iterable[str]) -> dict[str, Score]:
        """Stored scores of ``profile_id`` for those of ``urls`` that have one."""
        rows = self._select_in(
            "SELECT * FROM item_scores WHERE profile_id = ? AND item_url IN ({})",
            (profile_id,),
            list(dict.fromkeys(urls)),
        )
        return {
            r["item_url"]: Score(
                profile_id=r["profile_id"],
                item_url=r["item_url"],
                score=int(r["score"]),
                reason=r["reason"],
                model=r["model"],
                scored_at=_from_db(r["scored_at"]),
            )
            for r in rows
        }

    def save_enrichment(self, enrichments: Iterable[Enrichment], scores: Iterable[Score]) -> None:
        """Upsert enrichment rows and score rows in one transaction (all or nothing).

        Legacy (pre-v7) path: it leaves an existing row's group_id, reason, taxonomy_version and
        item_topic_scores alone; a new row gets taxonomy_version 0."""
        with self._tx() as conn:
            for e in enrichments:
                conn.execute(
                    "INSERT INTO item_enrichment(item_url, description, topic, model, enriched_at) "
                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(item_url) DO UPDATE SET "
                    "description = excluded.description, topic = excluded.topic, "
                    "model = excluded.model, enriched_at = excluded.enriched_at",
                    (e.item_url, e.description, e.topic, e.model, _to_db(e.enriched_at, "enriched_at")),
                )
            for s in scores:
                if s.score not in (0, 1, 2, 3):
                    raise ValueError(f"score must be 0..3, got {s.score!r}")
                conn.execute(
                    "INSERT INTO item_scores(profile_id, item_url, score, reason, model, scored_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(profile_id, item_url) DO UPDATE SET "
                    "score = excluded.score, reason = excluded.reason, "
                    "model = excluded.model, scored_at = excluded.scored_at",
                    (s.profile_id, s.item_url, s.score, s.reason, s.model, _to_db(s.scored_at, "scored_at")),
                )

    @staticmethod
    def _check_shared(e: SharedEnrichment) -> None:
        def bad_int(v) -> bool:
            return not isinstance(v, int) or isinstance(v, bool)

        if bad_int(e.taxonomy_version) or e.taxonomy_version < 1:
            raise ValueError(f"{e.item_url}: taxonomy_version must be an int >= 1, got {e.taxonomy_version!r}")
        for name in ("group_id", "group_label"):
            if not isinstance(getattr(e, name), str) or not getattr(e, name):
                raise ValueError(f"{e.item_url}: {name} must be a non-empty string, got {getattr(e, name)!r}")
        for topic_id, score in e.scores.items():
            if not isinstance(topic_id, str) or not topic_id:
                raise ValueError(f"{e.item_url}: sub-topic id must be a non-empty string, got {topic_id!r}")
            if bad_int(score) or score not in (1, 2, 3):
                raise ValueError(f"{e.item_url}: score of {topic_id!r} must be 1..3, got {score!r}")

    def save_shared_enrichment(self, rows: Iterable[SharedEnrichment]) -> None:
        """Store shared Claude output, all or nothing.

        Per row: upsert its item_enrichment row (the legacy ``topic`` column gets the group
        label) and replace, not merge, its sub-topic scores (empty ``scores`` leaves none).
        ValueError on a score outside 1..3, an empty sub-topic id, an empty group id/label, a
        taxonomy_version below 1 or a naive enriched_at; sqlite3.IntegrityError (foreign key) on
        an item_url that is not in ``items``. Either way nothing of the call is kept. A url given
        twice: the last row wins.
        """
        with self._tx() as conn:
            for e in rows:
                self._check_shared(e)
                conn.execute(
                    "INSERT INTO item_enrichment(item_url, description, topic, model, enriched_at, "
                    "group_id, reason, taxonomy_version, description_he, reason_he, language) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(item_url) DO UPDATE SET description = excluded.description, "
                    "topic = excluded.topic, model = excluded.model, enriched_at = excluded.enriched_at, "
                    "group_id = excluded.group_id, reason = excluded.reason, "
                    "taxonomy_version = excluded.taxonomy_version, "
                    "description_he = excluded.description_he, reason_he = excluded.reason_he, "
                    "language = excluded.language",
                    (e.item_url, e.description, e.group_label, e.model, _to_db(e.enriched_at, "enriched_at"),
                     e.group_id, e.reason, e.taxonomy_version, e.description_he, e.reason_he,
                     e.language),
                )
                conn.execute("DELETE FROM item_topic_scores WHERE item_url = ?", (e.item_url,))
                conn.executemany(
                    "INSERT INTO item_topic_scores(item_url, topic_id, score) VALUES (?, ?, ?)",
                    [(e.item_url, topic_id, score) for topic_id, score in e.scores.items()],
                )

    def get_shared(self, urls: Iterable[str], min_taxonomy_version: int = 1) -> dict[str, SharedEnrichment]:
        """Shared Claude output of those of ``urls`` scored against taxonomy version
        ``min_taxonomy_version`` or newer, with their scores (an empty mapping when no sub-topic
        scored). ``min_taxonomy_version=0`` also returns pre-v7 rows: version 0, group_id and
        reason '', no scores. Rows scored before v8 have description_he and reason_he '', and
        rows scored before v9 have language ''."""
        rows = self._select_in(
            "SELECT * FROM item_enrichment WHERE taxonomy_version >= ? AND item_url IN ({})",
            (int(min_taxonomy_version),),
            list(dict.fromkeys(urls)),
        )
        scores: dict[str, dict[str, int]] = {r["item_url"]: {} for r in rows}
        for s in self._select_in(
            "SELECT item_url, topic_id, score FROM item_topic_scores WHERE item_url IN ({}) "
            "ORDER BY item_url, topic_id",
            (),
            list(scores),
        ):
            scores[s["item_url"]][s["topic_id"]] = int(s["score"])
        return {
            r["item_url"]: SharedEnrichment(
                item_url=r["item_url"],
                description=r["description"],
                group_id=r["group_id"] or "",
                group_label=r["topic"],
                reason=r["reason"] or "",
                scores=scores[r["item_url"]],
                model=r["model"],
                enriched_at=_from_db(r["enriched_at"]),
                taxonomy_version=int(r["taxonomy_version"]),
                description_he=r["description_he"] or "",
                reason_he=r["reason_he"] or "",
                language=r["language"] or "",
            )
            for r in rows
        }

    # -- Claude usage --------------------------------------------------------

    @staticmethod
    def _insert_claude_call(conn: sqlite3.Connection, run_id: int, call: ClaudeCall, created: str) -> int:
        cur = conn.execute(
            "INSERT INTO claude_calls(run_id, call_type, profile_id, source_id, model, n_items, "
            "input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens, "
            "cost_usd, request_id, stop_reason, error, duration_s, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, call.call_type, call.profile_id, call.source_id, call.model, call.n_items,
             *(getattr(call, f) for f in TOKEN_FIELDS),
             call.cost_usd, call.request_id, call.stop_reason, call.error, call.duration_s, created),
        )
        call_id = int(cur.lastrowid)
        conn.executemany(
            "INSERT INTO call_source_usage(call_id, source_id, n_items, input_tokens, output_tokens, "
            "cache_creation_input_tokens, cache_read_input_tokens, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(call_id, s.source_id, s.n_items, *(getattr(s, f) for f in TOKEN_FIELDS), s.cost_usd)
             for s in call.sources],
        )
        return call_id

    def record_claude_calls(self, run_id: int, calls: Iterable[ClaudeCall], created_at: datetime) -> list[int]:
        """Store Claude calls of ``run_id`` with their per-source split, all or nothing.
        Returns the new call ids."""
        created = _to_db(created_at, "created_at")
        with self._tx() as conn:
            return [self._insert_claude_call(conn, run_id, c, created) for c in calls]

    def claude_usage(self, by: str, run_id: int | None = None) -> dict:
        """Recorded Claude usage grouped by ``by``: "source" (from each call's split by source;
        calls with no split are not counted), "call_type", "profile" or "run".

        Each value is {"calls", "n_items", <TOKEN_FIELDS>, "cost_usd"}; cost_usd is None when a
        billed call has an unknown price. ``run_id`` limits it to one run.
        """
        if by not in CLAUDE_USAGE_BY:
            raise ValueError(f"by must be one of {sorted(CLAUDE_USAGE_BY)}, got {by!r}")
        # x: the rows whose tokens/cost are summed
        if by == "source":
            frm, run_col = "call_source_usage x JOIN claude_calls c ON c.id = x.call_id", "c.run_id"
            key, calls = "x.source_id", "COUNT(DISTINCT x.call_id)"
        else:
            frm, run_col = "claude_calls x", "x.run_id"
            key, calls = "x." + {"call_type": "call_type", "profile": "profile_id", "run": "run_id"}[by], "COUNT(*)"
        where = f" WHERE {run_col} = ?" if run_id is not None else ""
        rows = self._conn.execute(
            f"SELECT {key} AS k, {calls} AS calls, SUM(x.n_items) AS n_items, "
            + "".join(f"SUM(x.{f}) AS {f}, " for f in TOKEN_FIELDS)
            + "CASE WHEN SUM(x.cost_usd IS NULL AND x.input_tokens + x.output_tokens > 0) > 0 THEN NULL "
            "ELSE ROUND(TOTAL(x.cost_usd), 8) END AS cost_usd "
            f"FROM {frm}{where} GROUP BY {key} ORDER BY {key}",
            (run_id,) if run_id is not None else (),
        ).fetchall()
        return {r["k"]: {name: r[name] for name in ("calls", "n_items", *TOKEN_FIELDS, "cost_usd")} for r in rows}

    # -- sources -----------------------------------------------------------

    @staticmethod
    def _insert_source_run(
        conn: sqlite3.Connection, run_id: int, result: FetchResult, new_count: int, fetched: str
    ) -> None:
        primary_ok = result.ok if result.primary_ok is None else result.primary_ok
        conn.execute(
            "INSERT INTO source_runs(run_id, source_id, fetched_at, ok, error, item_count, "
            "new_count, duration_s, primary_ok) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                result.source_id,
                fetched,
                int(bool(result.ok)),
                result.error,
                len(result.items),
                new_count,
                float(result.duration_s),
                int(bool(primary_ok)),
            ),
        )

    def record_source_run(
        self, run_id: int, result: FetchResult, new_count: int, fetched_at: datetime
    ) -> None:
        self._insert_source_run(self._conn, run_id, result, new_count, _to_db(fetched_at, "fetched_at"))

    def record_fetch(self, run_id: int, result: FetchResult, seen_at: datetime) -> list[RawItem]:
        """Store one source's fetch in a single transaction: its new items and its source_runs row.

        Returns the newly inserted items. On any error nothing of this fetch is kept.
        """
        seen = _to_db(seen_at, "seen_at")
        with self._tx() as conn:
            new = self._insert_items(conn, run_id, result.items, seen)
            self._insert_source_run(conn, run_id, result, len(new), seen)
        return new

    def source_health(self, source_id: str, include_dry_runs: bool = True) -> SourceHealth:
        """Health of one source. With ``include_dry_runs=False`` only non-dry runs count."""
        q = self._conn.execute
        # source_runs / items rows that belong to a run we count
        sr = "" if include_dry_runs else " AND run_id IN (SELECT id FROM runs WHERE dry_run = 0)"
        it = "" if include_dry_runs else " AND first_seen_run_id IN (SELECT id FROM runs WHERE dry_run = 0)"
        last = q(
            "SELECT id, fetched_at, ok, error FROM source_runs WHERE source_id = ?" + sr
            + " ORDER BY fetched_at DESC, id DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        first = q(
            "SELECT MIN(fetched_at) AS t FROM source_runs WHERE source_id = ?" + sr, (source_id,)
        ).fetchone()
        last_ok = q(
            "SELECT id, fetched_at FROM source_runs WHERE source_id = ? AND ok = 1" + sr
            + " ORDER BY fetched_at DESC, id DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        if last_ok is None:
            failures = q(
                "SELECT COUNT(*) AS n FROM source_runs WHERE source_id = ? AND ok = 0" + sr, (source_id,)
            ).fetchone()["n"]
        else:
            failures = q(
                "SELECT COUNT(*) AS n FROM source_runs WHERE source_id = ? AND ok = 0 "
                "AND (fetched_at, id) > (?, ?)" + sr,
                (source_id, last_ok["fetched_at"], last_ok["id"]),
            ).fetchone()["n"]
        newest = q(
            "SELECT MAX(first_seen_at) AS t FROM items WHERE source_id = ?" + it, (source_id,)
        ).fetchone()

        last_error = None
        if last is not None and not last["ok"]:
            last_error = last["error"] or "unknown error"
        return SourceHealth(
            source_id=source_id,
            last_attempt_at=_from_db(last["fetched_at"]) if last else None,
            last_ok_at=_from_db(last_ok["fetched_at"]) if last_ok else None,
            last_error=last_error,
            consecutive_failures=int(failures),
            last_new_item_at=_from_db(newest["t"]),
            first_attempt_at=_from_db(first["t"]),
        )

    def silent_days(self, source_id: str, now: datetime, include_dry_runs: bool = True) -> int | None:
        """Whole days since the source's last new item (or since first attempt if it never had one)."""
        now_utc = _from_db(_to_db(now, "now"))
        health = self.source_health(source_id, include_dry_runs=include_dry_runs)
        ref = health.last_new_item_at or health.first_attempt_at
        if ref is None:
            return None
        return max(0, (now_utc - ref).days)

    def days_primary_failing(self, source_id: str, now: datetime, include_dry_runs: bool = True) -> int:
        """For how many calendar days (UTC, counting both ends) the source's primary fetcher has
        failed on every run, up to ``now``; 0 if its most recent run's primary succeeded or it
        has no runs. A failure that started yesterday and continues today gives 2.

        Only rows with a known ``primary_ok`` count. With ``include_dry_runs=False`` only
        non-dry runs count (like source_health).
        """
        now_utc = _from_db(_to_db(now, "now"))
        sr = "" if include_dry_runs else " AND run_id IN (SELECT id FROM runs WHERE dry_run = 0)"
        q = self._conn.execute
        last_ok = q(
            "SELECT id, fetched_at FROM source_runs WHERE source_id = ? AND primary_ok = 1" + sr
            + " ORDER BY fetched_at DESC, id DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        if last_ok is None:
            row = q(
                "SELECT MIN(fetched_at) AS t FROM source_runs WHERE source_id = ? AND primary_ok = 0" + sr,
                (source_id,),
            ).fetchone()
        else:
            row = q(
                "SELECT MIN(fetched_at) AS t FROM source_runs WHERE source_id = ? AND primary_ok = 0 "
                "AND (fetched_at, id) > (?, ?)" + sr,
                (source_id, last_ok["fetched_at"], last_ok["id"]),
            ).fetchone()
        first_fail = _from_db(row["t"])
        if first_fail is None:
            return 0
        return max(1, (now_utc.date() - first_fail.date()).days + 1)
