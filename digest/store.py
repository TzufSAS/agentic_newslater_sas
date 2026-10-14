"""SQLite store: which items are new, what was delivered to whom, run history, source health.

Items are user-agnostic and keyed on canonical URL; what a profile has already been
shown lives in ``deliveries``. Datetimes are stored as
fixed-width ISO-8601 UTC strings (so they sort lexicographically) and are always
returned tz-aware UTC. Naive datetimes are rejected with ValueError.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from digest.sources.base import FetchResult, RawItem
from digest.urls import CANON_VERSION

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 2

RUN_STATUSES = frozenset({"ok", "partial", "failed"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Future tables (NOT created yet): item_enrichment (Claude output per item),
-- item_scores (per profile_id scores per item).
-- Keep items user-agnostic; per-user data belongs in deliveries and those tables.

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
    def __init__(self, path: str | Path):
        path_str = str(path)
        if path_str != ":memory:":
            Path(path_str).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit; multi-statement writes use _tx() explicitly.
        self._conn = sqlite3.connect(path_str, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._init_schema()
        except Exception:
            self._conn.close()
            raise

    # -- lifecycle ---------------------------------------------------------

    def _init_schema(self) -> None:
        self._conn.executescript(_SCHEMA)
        row = self._conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None:
            self._conn.executescript(_DELIVERIES)
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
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
        self._record_canon_version()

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

    def start_run(self, started_at: datetime, dry_run: bool) -> int:
        cur = self._conn.execute(
            "INSERT INTO runs(started_at, dry_run) VALUES (?, ?)",
            (_to_db(started_at, "started_at"), int(bool(dry_run))),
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
        self, profile_id: str, run_id: int, urls: Iterable[str], delivered_at: datetime
    ) -> int:
        """Record that ``urls`` reached ``profile_id`` in ``run_id``; returns how many were new.

        Already-delivered urls keep their original delivery row.
        """
        at = _to_db(delivered_at, "delivered_at")
        n = 0
        with self._tx() as conn:
            for url in urls:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO deliveries(profile_id, item_url, run_id, delivered_at) "
                    "VALUES (?, ?, ?, ?)",
                    (profile_id, url, run_id, at),
                )
                n += cur.rowcount
        return n

    # -- sources -----------------------------------------------------------

    @staticmethod
    def _insert_source_run(
        conn: sqlite3.Connection, run_id: int, result: FetchResult, new_count: int, fetched: str
    ) -> None:
        conn.execute(
            "INSERT INTO source_runs(run_id, source_id, fetched_at, ok, error, item_count, "
            "new_count, duration_s) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                result.source_id,
                fetched,
                int(bool(result.ok)),
                result.error,
                len(result.items),
                new_count,
                float(result.duration_s),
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
