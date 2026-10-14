"""SQLite store: which items are new, run history, and per-source health.

Items are user-agnostic and keyed on canonical URL. Datetimes are stored as
fixed-width ISO-8601 UTC strings (so they sort lexicographically) and are always
returned tz-aware UTC. Naive datetimes are rejected with ValueError.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from digest.sources.base import FetchResult, RawItem

SCHEMA_VERSION = 1

RUN_STATUSES = frozenset({"ok", "partial", "failed"})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Future tables (NOT created yet): item_enrichment (Claude output per item),
-- item_scores (per profile_id scores per item), deliveries (what was sent to whom).
-- Keep items user-agnostic; per-user data belongs in those tables.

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
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
        elif int(row["value"]) > SCHEMA_VERSION:
            raise RuntimeError(
                f"database schema_version {row['value']} is newer than supported {SCHEMA_VERSION}"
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

    def last_successful_run_start(self) -> datetime | None:
        row = self._conn.execute(
            "SELECT started_at FROM runs WHERE status IN ('ok', 'partial') "
            "ORDER BY started_at DESC, id DESC LIMIT 1"
        ).fetchone()
        return _from_db(row["started_at"]) if row else None

    # -- items -------------------------------------------------------------

    def add_items(self, run_id: int, items: Iterable[RawItem], seen_at: datetime) -> list[RawItem]:
        """Insert items whose url is not stored yet; return only the new ones, in input order."""
        seen = _to_db(seen_at, "seen_at")
        new: list[RawItem] = []
        with self._tx() as conn:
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

    def items_for_run(self, run_id: int) -> list[RawItem]:
        rows = self._conn.execute(
            "SELECT * FROM items WHERE first_seen_run_id = ? "
            "ORDER BY published_at IS NULL, published_at DESC, rowid ASC",
            (run_id,),
        ).fetchall()
        return [
            RawItem(
                url=r["url"],
                title=r["title"],
                source_id=r["source_id"],
                published_at=_from_db(r["published_at"]),
                author=r["author"],
                snippet=r["snippet"],
                tags=tuple(json.loads(r["tags_json"])),
            )
            for r in rows
        ]

    # -- sources -----------------------------------------------------------

    def record_source_run(
        self, run_id: int, result: FetchResult, new_count: int, fetched_at: datetime
    ) -> None:
        self._conn.execute(
            "INSERT INTO source_runs(run_id, source_id, fetched_at, ok, error, item_count, "
            "new_count, duration_s) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                result.source_id,
                _to_db(fetched_at, "fetched_at"),
                int(bool(result.ok)),
                result.error,
                len(result.items),
                new_count,
                float(result.duration_s),
            ),
        )

    def source_health(self, source_id: str) -> SourceHealth:
        q = self._conn.execute
        last = q(
            "SELECT id, fetched_at, ok, error FROM source_runs WHERE source_id = ? "
            "ORDER BY fetched_at DESC, id DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        first = q("SELECT MIN(fetched_at) AS t FROM source_runs WHERE source_id = ?", (source_id,)).fetchone()
        last_ok = q(
            "SELECT id, fetched_at FROM source_runs WHERE source_id = ? AND ok = 1 "
            "ORDER BY fetched_at DESC, id DESC LIMIT 1",
            (source_id,),
        ).fetchone()
        if last_ok is None:
            failures = q(
                "SELECT COUNT(*) AS n FROM source_runs WHERE source_id = ? AND ok = 0", (source_id,)
            ).fetchone()["n"]
        else:
            failures = q(
                "SELECT COUNT(*) AS n FROM source_runs WHERE source_id = ? AND ok = 0 "
                "AND (fetched_at, id) > (?, ?)",
                (source_id, last_ok["fetched_at"], last_ok["id"]),
            ).fetchone()["n"]
        newest = q("SELECT MAX(first_seen_at) AS t FROM items WHERE source_id = ?", (source_id,)).fetchone()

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

    def silent_days(self, source_id: str, now: datetime) -> int | None:
        """Whole days since the source's last new item (or since first attempt if it never had one)."""
        now_utc = _from_db(_to_db(now, "now"))
        health = self.source_health(source_id)
        ref = health.last_new_item_at or health.first_attempt_at
        if ref is None:
            return None
        return max(0, (now_utc - ref).days)
