from datetime import UTC, datetime, timedelta, timezone

import pytest

from digest.sources.base import FetchResult, RawItem
import sqlite3

from digest.store import SCHEMA_VERSION, SourceHealth, Store, _from_db
from digest.urls import CANON_VERSION

T0 = datetime(2026, 3, 1, 6, 0, tzinfo=UTC)


def day(n: int) -> datetime:
    return T0 + timedelta(days=n)


def item(n: int, source_id: str = "s1", published_at: datetime | None = None, **kw) -> RawItem:
    return RawItem(
        url=f"https://example.com/{n}", title=f"Title {n}", source_id=source_id,
        published_at=published_at, **kw,
    )


def ok_result(source_id: str, items: list[RawItem]) -> FetchResult:
    return FetchResult(source_id=source_id, items=items, ok=True, duration_s=0.5)


def fail_result(source_id: str, error: str = "boom") -> FetchResult:
    return FetchResult(source_id=source_id, items=[], ok=False, error=error, duration_s=0.1)


@pytest.fixture
def store():
    with Store(":memory:") as s:
        yield s


def test_schema_created_with_version_and_parent_dir(tmp_path):
    path = tmp_path / "nested" / "dir" / "digest.db"
    with Store(path) as s:
        row = s._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        assert row["value"] == str(SCHEMA_VERSION)
        assert s._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert path.exists()


def test_dedupe_across_runs(store):
    items = [item(1), item(2), item(3)]
    r1 = store.start_run(day(0), dry_run=False)
    assert store.add_items(r1, items, day(0)) == items
    r2 = store.start_run(day(1), dry_run=False)
    assert store.add_items(r2, items, day(1)) == []
    assert store.items_for_run(r2) == []
    assert len(store.items_for_run(r1)) == 3


def test_dedupe_within_batch_first_wins_and_order_kept(store):
    a, b, c = item(1), item(2), item(3)
    dup_b = RawItem(url=b.url, title="OTHER TITLE", source_id="s2", published_at=None)
    r = store.start_run(day(0), dry_run=False)
    new = store.add_items(r, [c, b, a, dup_b], day(0))
    assert new == [c, b, a]
    stored = {i.url: i for i in store.items_for_run(r)}
    assert len(stored) == 3
    assert stored[b.url].title == b.title


def test_existing_rows_never_modified(store):
    r1 = store.start_run(day(0), dry_run=False)
    store.add_items(r1, [item(1)], day(0))
    r2 = store.start_run(day(1), dry_run=False)
    changed = RawItem(url=item(1).url, title="changed", source_id="s9", published_at=None)
    assert store.add_items(r2, [changed], day(1)) == []
    (stored,) = store.items_for_run(r1)
    assert stored.title == "Title 1" and stored.source_id == "s1"


def test_reopen_keeps_data(tmp_path):
    path = tmp_path / "digest.db"
    with Store(path) as s:
        r1 = s.start_run(day(0), dry_run=False)
        s.add_items(r1, [item(1), item(2)], day(0))
        s.record_source_run(r1, ok_result("s1", [item(1), item(2)]), 2, day(0))
        s.finish_run(r1, day(0), "ok", {"n": 2})
    with Store(path) as s:
        r2 = s.start_run(day(1), dry_run=False)
        assert r2 > r1
        assert s.add_items(r2, [item(1), item(2), item(3)], day(1)) == [item(3)]
        assert s.source_health("s1").last_ok_at == day(0)


def test_finish_run_validation_and_stats_json(store):
    r = store.start_run(day(0), dry_run=True)
    with pytest.raises(ValueError):
        store.finish_run(r, day(0), "weird", {})
    with pytest.raises(ValueError):
        store.finish_run(999, day(0), "ok", {})
    store.finish_run(r, day(0), "ok", {"new": 3, "by_source": {"s1": 3}})
    row = store._conn.execute("SELECT stats_json, dry_run FROM runs WHERE id=?", (r,)).fetchone()
    assert row["dry_run"] == 1
    assert '"new": 3' in row["stats_json"]


def test_source_health_unknown_source(store):
    h = store.source_health("nope")
    assert h == SourceHealth("nope", None, None, None, 0, None, None)


def test_source_health_failures_counted_after_last_ok(store):
    r = store.start_run(day(0), dry_run=False)
    # fail, fail, ok, fail, fail, fail
    seq = [False, False, True, False, False, False]
    for n, ok in enumerate(seq):
        res = ok_result("s1", []) if ok else fail_result("s1", f"err{n}")
        store.record_source_run(r, res, 0, day(n))
    h = store.source_health("s1")
    assert h.consecutive_failures == 3
    assert h.last_error == "err5"
    assert h.last_ok_at == day(2)
    assert h.last_attempt_at == day(5)
    assert h.first_attempt_at == day(0)


def test_source_health_error_cleared_after_success(store):
    r = store.start_run(day(0), dry_run=False)
    store.record_source_run(r, fail_result("s1"), 0, day(0))
    assert store.source_health("s1").last_error == "boom"
    store.record_source_run(r, ok_result("s1", []), 0, day(1))
    h = store.source_health("s1")
    assert h.last_error is None
    assert h.consecutive_failures == 0


def test_source_health_never_ok(store):
    r = store.start_run(day(0), dry_run=False)
    store.record_source_run(r, fail_result("s1"), 0, day(0))
    store.record_source_run(r, fail_result("s1"), 0, day(1))
    h = store.source_health("s1")
    assert h.consecutive_failures == 2
    assert h.last_ok_at is None


def test_source_health_is_per_source(store):
    r = store.start_run(day(0), dry_run=False)
    store.record_source_run(r, fail_result("s1"), 0, day(0))
    store.record_source_run(r, ok_result("s2", []), 0, day(0))
    assert store.source_health("s1").consecutive_failures == 1
    assert store.source_health("s2").consecutive_failures == 0


def test_source_health_last_new_item_at(store):
    r1 = store.start_run(day(0), dry_run=False)
    store.add_items(r1, [item(1)], day(0))
    r2 = store.start_run(day(3), dry_run=False)
    store.add_items(r2, [item(2), item(3, source_id="s2")], day(3))
    assert store.source_health("s1").last_new_item_at == day(3)
    assert store.source_health("s2").last_new_item_at == day(3)


def test_silent_days(store):
    r1 = store.start_run(day(0), dry_run=False)
    # with items: last new item on day 0
    store.add_items(r1, [item(1)], day(0))
    store.record_source_run(r1, ok_result("s1", [item(1)]), 1, day(0))
    assert store.silent_days("s1", day(0)) == 0
    assert store.silent_days("s1", day(0) + timedelta(hours=23)) == 0
    assert store.silent_days("s1", day(10) + timedelta(hours=5)) == 10

    # never produced an item: counted from first attempt
    store.record_source_run(r1, ok_result("empty", []), 0, day(2))
    store.record_source_run(r1, fail_result("empty"), 0, day(5))
    assert store.silent_days("empty", day(9)) == 7

    # never attempted
    assert store.silent_days("ghost", day(9)) is None


def test_items_for_run_ordering_and_roundtrip(store):
    pub_new = datetime(2026, 2, 28, 12, 0, tzinfo=UTC)
    pub_old = datetime(2026, 2, 20, 8, 30, tzinfo=UTC)
    r = store.start_run(day(0), dry_run=False)
    a = item(1, published_at=None, author="Ann", snippet="snip", tags=("ai", "ml"))
    b = item(2, published_at=pub_old)
    c = item(3, published_at=pub_new)
    d = item(4, published_at=None)
    store.add_items(r, [a, b, c, d], day(0))
    out = store.items_for_run(r)
    assert [i.url for i in out] == [c.url, b.url, a.url, d.url]
    assert out[2] == a  # author, snippet, tags tuple survive
    assert isinstance(out[2].tags, tuple)


def test_datetimes_round_trip_tz_aware_utc(store):
    plus3 = timezone(timedelta(hours=3))
    local = datetime(2026, 3, 1, 9, 0, tzinfo=plus3)  # == 06:00 UTC
    r = store.start_run(local, dry_run=False)
    store.finish_run(r, local, "ok", {})
    row = store._conn.execute("SELECT started_at FROM runs WHERE id = ?", (r,)).fetchone()
    got = _from_db(row["started_at"])
    assert got == T0
    assert got.tzinfo is not None and got.utcoffset() == timedelta(0)

    pub = datetime(2026, 2, 1, 10, 0, tzinfo=plus3)
    store.add_items(r, [item(1, published_at=pub)], local)
    (stored,) = store.items_for_run(r)
    assert stored.published_at == pub
    assert stored.published_at.utcoffset() == timedelta(0)

    store.record_source_run(r, ok_result("s1", []), 0, local)
    h = store.source_health("s1")
    assert h.last_attempt_at == T0 and h.last_attempt_at.utcoffset() == timedelta(0)


def test_naive_datetimes_rejected(store):
    naive = datetime(2026, 3, 1, 6, 0)
    with pytest.raises(ValueError):
        store.start_run(naive, dry_run=False)
    r = store.start_run(T0, dry_run=False)
    with pytest.raises(ValueError):
        store.finish_run(r, naive, "ok", {})
    with pytest.raises(ValueError):
        store.add_items(r, [item(1)], naive)
    with pytest.raises(ValueError):
        store.record_source_run(r, ok_result("s1", []), 0, naive)
    with pytest.raises(ValueError):
        store.silent_days("s1", naive)
    # nothing was written by the rejected add_items
    assert store.items_for_run(r) == []


def test_add_items_atomic_on_unknown_run(store):
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        store.add_items(12345, [item(1)], T0)
    r = store.start_run(T0, dry_run=False)
    assert store.add_items(r, [item(1)], T0) == [item(1)]


# ---------------------------------------------------------------- schema v2 / meta


V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT,
    status TEXT, dry_run INTEGER NOT NULL DEFAULT 0, stats_json TEXT);
CREATE TABLE items (url TEXT PRIMARY KEY, source_id TEXT NOT NULL, title TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '', published_at TEXT, snippet TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]', first_seen_at TEXT NOT NULL,
    first_seen_run_id INTEGER NOT NULL REFERENCES runs(id));
CREATE TABLE source_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL REFERENCES runs(id),
    source_id TEXT NOT NULL, fetched_at TEXT NOT NULL, ok INTEGER NOT NULL, error TEXT,
    item_count INTEGER NOT NULL DEFAULT 0, new_count INTEGER NOT NULL DEFAULT 0, duration_s REAL NOT NULL DEFAULT 0);
INSERT INTO meta VALUES ('schema_version', '1');
INSERT INTO runs(started_at, dry_run) VALUES ('2026-03-01T06:00:00.000000+00:00', 1);
INSERT INTO items(url, source_id, title, first_seen_at, first_seen_run_id)
    VALUES ('https://example.com/old', 's1', 'Old', '2026-03-01T06:00:00.000000+00:00', 1);
"""


def meta(s: Store, key: str) -> str | None:
    row = s._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def test_new_db_is_current_with_deliveries_and_canon_version(store):
    assert SCHEMA_VERSION == 7
    assert meta(store, "schema_version") == str(SCHEMA_VERSION)
    assert meta(store, "canon_version") == str(CANON_VERSION)
    tables = {r[0] for r in store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "deliveries" in tables


def test_migrates_v1_db_to_current(tmp_path):
    path = tmp_path / "v1.db"
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.close()

    with Store(path) as s:
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert meta(s, "canon_version") == str(CANON_VERSION)
        # v1 items survive and are simply undelivered
        assert [i.url for i in s.undelivered_items("me", day(-1))] == ["https://example.com/old"]
        r = s.start_run(day(1), dry_run=True)
        assert s.mark_delivered("me", r, ["https://example.com/old"], day(1)) == 1
        assert s.undelivered_items("me", day(-1)) == []
    with Store(path) as s:  # reopening a migrated DB is a no-op
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert s.undelivered_items("me", day(-1)) == []


@pytest.mark.parametrize("future", [SCHEMA_VERSION + 1, 99])
def test_newer_schema_rejected(tmp_path, future):
    path = tmp_path / "future.db"
    with Store(path) as s:
        s._conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(future),))
    with pytest.raises(RuntimeError, match="newer"):
        Store(path)


def test_canon_version_mismatch_is_kept_and_logged(tmp_path, caplog):
    path = tmp_path / "c.db"
    with Store(path) as s:
        s._conn.execute("UPDATE meta SET value = '0' WHERE key = 'canon_version'")
    with caplog.at_level("WARNING", logger="digest.store"), Store(path) as s:
        assert meta(s, "canon_version") == "0"
    assert "re-keying" in caplog.text


# ---------------------------------------------------------------- deliveries


def test_undelivered_items_order_window_and_profiles(store):
    r1 = store.start_run(day(0), dry_run=False)
    store.add_items(r1, [item(1, published_at=day(-5))], day(0))
    r2 = store.start_run(day(3), dry_run=False)
    store.add_items(
        r2, [item(2, published_at=None), item(3, published_at=day(2)), item(4, published_at=day(-1))], day(3)
    )
    # newest published first, undated last
    assert [i.url for i in store.undelivered_items("me", day(0))] == [
        item(3).url, item(4).url, item(1).url, item(2).url
    ]
    # first_seen_at window: item 1 (seen day 0) is out
    assert [i.url for i in store.undelivered_items("me", day(1))] == [item(3).url, item(4).url, item(2).url]

    assert store.mark_delivered("me", r2, [item(3).url, item(1).url], day(3)) == 2
    assert [i.url for i in store.undelivered_items("me", day(0))] == [item(4).url, item(2).url]
    # another profile is unaffected
    assert len(store.undelivered_items("you", day(0))) == 4


def test_mark_delivered_is_idempotent_and_keeps_first_delivery(store):
    r1 = store.start_run(day(0), dry_run=False)
    store.add_items(r1, [item(1)], day(0))
    assert store.mark_delivered("me", r1, [item(1).url], day(0)) == 1
    r2 = store.start_run(day(1), dry_run=False)
    assert store.mark_delivered("me", r2, [item(1).url], day(1)) == 0
    row = store._conn.execute("SELECT run_id, delivered_at FROM deliveries").fetchone()
    assert row["run_id"] == r1 and _from_db(row["delivered_at"]) == day(0)


def test_mark_delivered_unknown_url_rolls_back(store):
    r = store.start_run(day(0), dry_run=False)
    store.add_items(r, [item(1)], day(0))
    with pytest.raises(sqlite3.IntegrityError):
        store.mark_delivered("me", r, [item(1).url, "https://example.com/never-stored"], day(0))
    assert len(store.undelivered_items("me", day(0))) == 1
    with pytest.raises(ValueError):
        store.mark_delivered("me", r, [item(1).url], datetime(2026, 3, 1))


# ---------------------------------------------------------------- record_fetch


def test_record_fetch_stores_items_and_source_run(store):
    r = store.start_run(day(0), dry_run=False)
    store.add_items(r, [item(1)], day(0))
    new = store.record_fetch(r, ok_result("s1", [item(1), item(2)]), day(0))
    assert new == [item(2)]
    row = store._conn.execute("SELECT item_count, new_count, ok FROM source_runs").fetchone()
    assert (row["item_count"], row["new_count"], row["ok"]) == (2, 1, 1)
    assert store.source_health("s1").last_ok_at == day(0)


def test_record_fetch_rolls_back_items_when_source_run_insert_fails(store, monkeypatch):
    r = store.start_run(day(0), dry_run=False)

    def broken(conn, *a, **kw):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Store, "_insert_source_run", staticmethod(broken))
    with pytest.raises(sqlite3.OperationalError):
        store.record_fetch(r, ok_result("s1", [item(1), item(2)]), day(0))
    assert store.items_for_run(r) == []
    monkeypatch.undo()
    assert store.record_fetch(r, ok_result("s1", [item(1), item(2)]), day(0)) == [item(1), item(2)]


def test_record_fetch_rolls_back_on_unknown_run(store):
    with pytest.raises(sqlite3.IntegrityError):
        store.record_fetch(4242, ok_result("s1", [item(1)]), day(0))
    assert store._conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    assert store._conn.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0] == 0


# ---------------------------------------------------------------- dry runs


def test_source_health_can_ignore_dry_runs(store):
    real = store.start_run(day(0), dry_run=False)
    store.record_fetch(real, ok_result("s1", [item(1)]), day(0))
    dry = store.start_run(day(5), dry_run=True)
    store.record_fetch(dry, ok_result("s1", [item(2)]), day(5))
    store.record_fetch(dry, fail_result("s1"), day(6))

    assert store.source_health("s1").last_ok_at == day(5)
    assert store.source_health("s1").last_error == "boom"
    h = store.source_health("s1", include_dry_runs=False)
    assert h.last_ok_at == day(0) and h.last_attempt_at == day(0)
    assert h.last_error is None and h.consecutive_failures == 0
    assert h.last_new_item_at == day(0)
    assert store.silent_days("s1", day(10)) == 5
    assert store.silent_days("s1", day(10), include_dry_runs=False) == 10


# ---------------------------------------------------------------- schema v3 / enrichment

V2_EXTRA = """
CREATE TABLE deliveries (profile_id TEXT NOT NULL, item_url TEXT NOT NULL REFERENCES items(url),
    run_id INTEGER NOT NULL REFERENCES runs(id), delivered_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, item_url));
CREATE INDEX idx_items_first_seen ON items(first_seen_at);
INSERT INTO items(url, source_id, title, first_seen_at, first_seen_run_id)
    VALUES ('https://example.com/delivered', 's1', 'Delivered', '2026-03-01T06:00:00.000000+00:00', 1);
INSERT INTO deliveries VALUES ('me', 'https://example.com/delivered', 1, '2026-03-01T07:00:00.000000+00:00');
UPDATE meta SET value = '2' WHERE key = 'schema_version';
"""


def test_migrates_v2_db_to_current(tmp_path, caplog):
    import logging

    from digest.store import Enrichment, Score

    path = tmp_path / "v2.db"
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA + V2_EXTRA)
    conn.close()

    with caplog.at_level(logging.INFO):
        s = Store(path)
    with s:
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert "from v2 to v3" in caplog.text
        # the existing delivery survives and counts as shown
        row = s._conn.execute("SELECT shown FROM deliveries WHERE item_url = 'https://example.com/delivered'").fetchone()
        assert row["shown"] == 1
        assert [i.url for i in s.undelivered_items("me", day(-1))] == ["https://example.com/old"]
        # new tables work
        s.save_enrichment(
            [Enrichment("https://example.com/old", "D", "Other", "m", day(1))],
            [Score("me", "https://example.com/old", 2, "R", "m", day(1))],
        )
        assert s.get_scores("me", ["https://example.com/old"])["https://example.com/old"].score == 2
    with Store(path) as s:  # reopening is a no-op
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert s.get_enrichment(["https://example.com/old"])["https://example.com/old"].description == "D"


def test_enrichment_and_scores_roundtrip_and_upsert(store):
    from digest.store import Enrichment, Score

    r = store.start_run(T0, dry_run=False)
    store.add_items(r, [item(1), item(2), item(3)], T0)
    u1, u2, u3 = (f"https://example.com/{n}" for n in (1, 2, 3))
    store.save_enrichment(
        [Enrichment(u1, "Desc 1", "AI agents", "haiku", day(1)), Enrichment(u2, "Desc 2", "Other", "haiku", day(1))],
        [Score("me", u1, 3, "Big", "haiku", day(1)), Score("you", u1, 0, "Meh", "haiku", day(1))],
    )
    enr = store.get_enrichment([u1, u2, u3, u1])
    assert set(enr) == {u1, u2}
    assert enr[u1] == Enrichment(u1, "Desc 1", "AI agents", "haiku", day(1))
    assert enr[u1].enriched_at.tzinfo is not None
    assert store.get_scores("me", [u1, u2]) == {u1: Score("me", u1, 3, "Big", "haiku", day(1))}
    assert store.get_scores("you", [u1])[u1].score == 0
    assert store.get_enrichment([]) == {} and store.get_scores("me", []) == {}

    # upsert replaces
    store.save_enrichment([Enrichment(u1, "New", "Other", "sonnet", day(2))], [Score("me", u1, 1, "Less", "sonnet", day(2))])
    assert store.get_enrichment([u1])[u1].description == "New"
    assert store.get_scores("me", [u1])[u1].reason == "Less"


def test_save_enrichment_is_atomic(store):
    from digest.store import Enrichment, Score

    r = store.start_run(T0, dry_run=False)
    store.add_items(r, [item(1)], T0)
    u1 = "https://example.com/1"
    with pytest.raises(ValueError):
        store.save_enrichment([Enrichment(u1, "D", "Other", "m", day(1))], [Score("me", u1, 5, "bad", "m", day(1))])
    assert store.get_enrichment([u1]) == {}
    with pytest.raises(sqlite3.IntegrityError):  # unknown item url (foreign key)
        store.save_enrichment([], [Score("me", "https://example.com/nope", 1, "r", "m", day(1))])


def test_mark_delivered_shown_flag(store):
    r = store.start_run(T0, dry_run=False)
    store.add_items(r, [item(1), item(2), item(3)], T0)
    urls = [f"https://example.com/{n}" for n in (1, 2, 3)]
    assert store.mark_delivered("me", r, urls, day(1), shown_urls=urls[:1]) == 3
    rows = dict(store._conn.execute("SELECT item_url, shown FROM deliveries WHERE profile_id = 'me'").fetchall())
    assert rows == {urls[0]: 1, urls[1]: 0, urls[2]: 0}
    store.mark_delivered("you", r, urls[:1], day(1))  # default: shown
    assert store._conn.execute("SELECT shown FROM deliveries WHERE profile_id = 'you'").fetchone()["shown"] == 1


# ---------------------------------------------------------------- schema v5: primary_ok


def fb_result(source_id: str, items=()) -> FetchResult:
    """The primary failed, the fallback worked (as run_fetcher returns it)."""
    return FetchResult(source_id=source_id, items=list(items), ok=True, primary_ok=False,
                       fallback_used=True, primary_error="HTTPError: 404")


def fetch_on(s: Store, at: datetime, result: FetchResult, dry_run: bool = False) -> None:
    r = s.start_run(at, dry_run=dry_run)
    s.record_fetch(r, result, at)


def primary_ok_rows(s: Store, source_id: str) -> list:
    return [r[0] for r in s._conn.execute(
        "SELECT primary_ok FROM source_runs WHERE source_id = ? ORDER BY id", (source_id,))]


def test_record_fetch_stores_primary_ok(store):
    fetch_on(store, day(0), ok_result("s1", []))
    fetch_on(store, day(1), fail_result("s1"))
    fetch_on(store, day(2), fb_result("s1"))
    fetch_on(store, day(3), FetchResult("s1", [], ok=False, error="both", primary_ok=False))
    assert primary_ok_rows(store, "s1") == [1, 0, 0, 0]
    assert store.source_health("s1").last_ok_at == day(2)  # the fallback run counts as a success


def test_days_primary_failing(store):
    at = lambda d, h=4: T0.replace(hour=h, minute=10) + timedelta(days=d)  # noqa: E731
    assert store.days_primary_failing("s1", at(0)) == 0  # no runs
    fetch_on(store, at(0), ok_result("s1", []))
    assert store.days_primary_failing("s1", at(0)) == 0
    fetch_on(store, at(1), fb_result("s1"))
    assert store.days_primary_failing("s1", at(1)) == 1
    fetch_on(store, at(2), fail_result("s1"))  # fallback failed too: still a primary failure
    fetch_on(store, at(3), fb_result("s1"))
    assert store.days_primary_failing("s1", at(3)) == 3
    # calendar days, not 24h periods: a later run the same day is still day 3, the next morning day 4
    assert store.days_primary_failing("s1", at(3, 23)) == 3
    assert store.days_primary_failing("s1", at(4, 1)) == 4
    # one primary success resets the streak
    fetch_on(store, at(3, 9), ok_result("s1", []))
    assert store.days_primary_failing("s1", at(3, 9)) == 0
    fetch_on(store, at(4), fb_result("s1"))
    assert store.days_primary_failing("s1", at(4)) == 1
    assert store.days_primary_failing("other", at(4)) == 0  # per source


def test_days_primary_failing_can_ignore_dry_runs(store):
    fetch_on(store, day(0), fb_result("s1"))
    fetch_on(store, day(1), ok_result("s1", []), dry_run=True)  # a dry run where the primary worked
    fetch_on(store, day(2), fb_result("s1"))
    assert store.days_primary_failing("s1", day(2)) == 1
    assert store.days_primary_failing("s1", day(2), include_dry_runs=False) == 3


def _v4_db(path) -> None:
    """A database exactly as the v4 code left it, with a pre-v5 fallback run in its history."""
    import json

    from digest import store as store_mod

    conn = sqlite3.connect(path)
    conn.executescript(store_mod._SCHEMA + store_mod._DELIVERIES + store_mod._V3 + store_mod._V4)
    stats_ok = {"sources": {"yt": {"ok": True, "warnings": []}, "blogs": {"ok": True, "warnings": []}}}
    stats_fb = {"sources": {
        "yt": {"ok": True, "warnings": [
            "primary (rss) failed: HTTPError: 404 Client Error: Not Found for url: "
            "https://www.youtube.com/feeds/videos.xml?channel_id=X; used fallback (scraper/youtube_page)",
        ]},
        "blogs": {"ok": True, "warnings": ["1 of 2 requests failed: https://blogs.sas.com/x"]},
    }}
    conn.executescript(f"""
        INSERT INTO meta VALUES ('schema_version', '4'), ('canon_version', '{CANON_VERSION}'), ('db_kind', 'live');
        INSERT INTO runs(started_at, dry_run, mode, status, stats_json) VALUES
            ('2026-10-14T04:10:00.000000+00:00', 0, 'send', 'ok', '{json.dumps(stats_ok)}'),
            ('2026-10-15T04:10:00.000000+00:00', 0, 'send', 'ok', '{json.dumps(stats_fb)}'),
            ('2026-10-16T04:10:00.000000+00:00', 0, 'send', 'partial', NULL);
        INSERT INTO source_runs(run_id, source_id, fetched_at, ok, error, item_count) VALUES
            (1, 'yt', '2026-10-14T04:10:00.000000+00:00', 1, NULL, 3),
            (1, 'blogs', '2026-10-14T04:10:00.000000+00:00', 1, NULL, 2),
            (2, 'yt', '2026-10-15T04:10:00.000000+00:00', 1, NULL, 1),
            (2, 'blogs', '2026-10-15T04:10:00.000000+00:00', 1, NULL, 2),
            (3, 'yt', '2026-10-16T04:10:00.000000+00:00', 0, 'both failed', 0),
            (3, 'blogs', '2026-10-16T04:10:00.000000+00:00', 1, NULL, 2);
    """)
    conn.close()


def test_migrates_v4_db_to_v5(tmp_path, caplog):
    import logging

    path = tmp_path / "digest.db"
    _v4_db(path)
    with caplog.at_level(logging.INFO):
        s = Store(path)
    with s:
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert "from v4 to v5 (1 earlier fallback run(s)" in caplog.text
        assert s.db_kind == "live"
        # ok rows -> 1, failed rows -> 0, the pre-v5 fallback run (found via its warning) -> 0;
        # another source's ordinary warning on the same run does not count
        assert primary_ok_rows(s, "yt") == [1, 0, 0]
        assert primary_ok_rows(s, "blogs") == [1, 1, 1]
        now = datetime(2026, 10, 17, 4, 10, tzinfo=UTC)
        assert s.days_primary_failing("yt", now) == 3  # since Oct 15, inclusive
        assert s.days_primary_failing("blogs", now) == 0
        # history is otherwise untouched
        assert s.source_health("yt").last_ok_at == datetime(2026, 10, 15, 4, 10, tzinfo=UTC)
        assert s._conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3
        with pytest.raises(sqlite3.IntegrityError):
            s._conn.execute("UPDATE source_runs SET primary_ok = 7 WHERE id = 1")
        fetch_on(s, now, fb_result("yt"))
        assert s.days_primary_failing("yt", now) == 3
    with Store(path) as s:  # reopening is a no-op
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert primary_ok_rows(s, "yt") == [1, 0, 0, 0]
        assert s._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_v5_migration_is_all_or_nothing(tmp_path, monkeypatch):
    from digest import store as store_mod

    path = tmp_path / "digest.db"
    _v4_db(path)

    class Boom:
        def match(self, _):
            raise RuntimeError("crash halfway")

    monkeypatch.setattr(store_mod, "_LEGACY_FALLBACK_WARNING", Boom())
    with pytest.raises(RuntimeError, match="crash halfway"):
        Store(path)
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "4"
        cols = [r[1] for r in conn.execute("PRAGMA table_info(source_runs)")]
        assert "primary_ok" not in cols  # the ALTER TABLE was rolled back too
    finally:
        conn.close()
    monkeypatch.undo()
    with Store(path) as s:  # and the migration simply runs again
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert primary_ok_rows(s, "yt") == [1, 0, 0]


def test_new_db_has_primary_ok_like_a_migrated_one(tmp_path):
    with Store(tmp_path / "new.db") as s:
        new_cols = [tuple(r)[1:] for r in s._conn.execute("PRAGMA table_info(source_runs)")]
    _v4_db(tmp_path / "old.db")
    with Store(tmp_path / "old.db") as s:
        old_cols = [tuple(r)[1:] for r in s._conn.execute("PRAGMA table_info(source_runs)")]
    assert new_cols == old_cols and new_cols[-1][0] == "primary_ok"


# ---------------------------------------------------------------- schema v6: Claude usage

from digest.enrich import cost_usd  # noqa: E402
from digest.store import ClaudeCall  # noqa: E402
from digest.usage import TOKEN_FIELDS, SourceShare  # noqa: E402

HAIKU = "claude-haiku-5-5"
R1, R4, R6 = "2026-10-14T04:10:00.000000+00:00", "2026-10-16T04:10:00.000000+00:00", "2026-10-18T04:10:00.000000+00:00"


def _call(model=HAIKU, n_items=3, inp=3000, out=600, **kw) -> dict:
    """A CallRecord.as_dict() as pre-v6 runs stored it in stats_json."""
    return {"model": model, "n_items": n_items, "request_id": kw.pop("request_id", "req_x"),
            "stop_reason": "end_turn", "input_tokens": inp, "output_tokens": out,
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
            "cost_usd": cost_usd(model, inp, out), "duration_s": 4.2, "error": None, **kw}


def _v5_db(path) -> None:
    """A database as the v5 code left it, with Claude calls only in runs.stats_json."""
    import json

    from digest import store as store_mod

    conn = sqlite3.connect(path)
    conn.executescript(store_mod._SCHEMA + store_mod._DELIVERIES + store_mod._V3 + store_mod._V4 + store_mod._V5)
    extract = _call(n_items=9, inp=20_000, out=1_000, request_id="req_pg")
    runs = [
        # 1: an enrich call over 2 blogs items + 1 yt item, and an extract call of source pg
        (R1, "send", {"sources": {"blogs": {"ok": True}, "pg": {"ok": True, "claude": {"calls": [extract]}}},
                      "enrichment": {"calls": [_call(request_id="req_1")]}}),
        (R1.replace("14T", "15T"), "send", "{not json"),  # 2: unreadable stats: skipped
        (R1.replace("14T", "15T").replace("04:10", "05:10"), "send", {"enrichment": {"calls": []}}),  # 3: no calls
        # 4: a failed call; nothing of it was saved, so it can't be split by source
        (R4, "preview", {"enrichment": {"calls": [_call(n_items=2, inp=0, out=0, cost_usd=None, error="boom")]}}),
        (R4.replace("16T", "17T"), "send", None),  # 5: unfinished run
        # 6: a refusal and its fallback call: both split by the run's item mix
        (R6, "send", {"enrichment": {"calls": [
            _call(n_items=2, inp=2500, out=40, stop_reason="refusal", error="refusal"),
            _call(model="claude-sonnet-5-5", n_items=2, inp=2500, out=300)]}}),
    ]
    for started, mode, stats in runs:
        stats_json = stats if stats is None or isinstance(stats, str) else json.dumps(stats)
        conn.execute("INSERT INTO runs(started_at, dry_run, mode, status, stats_json) VALUES (?, 0, ?, 'ok', ?)",
                     (started, mode, stats_json))
    items = [  # url, source, run, snippet
        ("https://e.com/b1", "blogs", 1, "x" * 2000), ("https://e.com/b2", "blogs", 1, "y" * 1500),
        ("https://e.com/y1", "yt", 1, ""), ("https://e.com/old", "blogs", 1, "re-enriched later"),
        ("https://e.com/n1", "news", 6, "n" * 300), ("https://e.com/y2", "yt", 6, "z" * 300),
    ]
    for url, sid, run, snippet in items:
        conn.execute("INSERT INTO items(url, source_id, title, snippet, published_at, first_seen_at, first_seen_run_id) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (url, sid, f"Title of {url}", snippet, R1, R1, run))
    enriched = [("https://e.com/b1", R1), ("https://e.com/b2", R1), ("https://e.com/y1", R1),
                ("https://e.com/old", R6.replace("18T", "19T")), ("https://e.com/n1", R6), ("https://e.com/y2", R6)]
    for url, at in enriched:
        conn.execute("INSERT INTO item_enrichment VALUES (?, 'A description.', 'Other', ?, ?)", (url, HAIKU, at))
        conn.execute("INSERT INTO item_scores VALUES ('tzuf', ?, 2, 'A reason.', ?, ?)", (url, HAIKU, at))
    conn.execute("INSERT INTO sends(run_id, profile_id, kind, sent_at, message_id, recipients_count, subject) "
                 "VALUES (4, 'pat', 'preview', ?, '<m>', 1, 's')", (R4,))
    conn.execute(f"INSERT INTO meta VALUES ('schema_version', '5'), ('canon_version', '{CANON_VERSION}'), "
                 "('db_kind', 'live')")
    conn.commit()
    conn.close()


def call_rows(s: Store) -> list[dict]:
    return [dict(r) for r in s._conn.execute("SELECT * FROM claude_calls ORDER BY id")]


def usage_rows(s: Store, call_id: int) -> dict[str, dict]:
    return {r["source_id"]: dict(r) for r in s._conn.execute(
        "SELECT * FROM call_source_usage WHERE call_id = ?", (call_id,))}


def assert_shares_add_up(s: Store) -> None:
    for c in call_rows(s):
        shares = usage_rows(s, c["id"]).values()
        if not shares:
            continue
        for f in TOKEN_FIELDS:
            assert sum(u[f] for u in shares) == c[f], (c["id"], f)
        assert sum(u["n_items"] for u in shares) == c["n_items"]
        if c["cost_usd"] is None:
            assert all(u["cost_usd"] is None for u in shares)
        else:
            assert round(sum(u["cost_usd"] for u in shares), 8) == round(c["cost_usd"], 8)


def test_migrates_v5_db_to_v6_with_backfill(tmp_path, caplog):
    import logging

    path = tmp_path / "digest.db"
    _v5_db(path)
    with caplog.at_level(logging.INFO):
        s = Store(path)
    with s:
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert "from v5 to v6 (5 Claude call(s) backfilled" in caplog.text
        assert "skipping run 2" in caplog.text
        rows = call_rows(s)
        assert [(r["run_id"], r["call_type"], r["profile_id"], r["source_id"], r["model"], r["request_id"])
                for r in rows] == [
            (1, "extract", None, "pg", HAIKU, "req_pg"),
            (1, "enrich", "tzuf", None, HAIKU, "req_1"),
            (4, "enrich", "pat", None, HAIKU, "req_x"),  # profile from the run's send
            (6, "enrich", "tzuf", None, HAIKU, "req_x"),
            (6, "enrich", "tzuf", None, "claude-sonnet-5-5", "req_x"),
        ]
        ex, en1, failed, refused, fallback = rows
        assert (ex["input_tokens"], ex["output_tokens"], ex["n_items"]) == (20_000, 1_000, 9)
        assert ex["cost_usd"] == pytest.approx(cost_usd(HAIKU, 20_000, 1_000))
        assert ex["created_at"] == R1 and ex["duration_s"] == 4.2 and ex["stop_reason"] == "end_turn"
        assert failed["error"] == "boom" and failed["cost_usd"] is None
        assert refused["stop_reason"] == "refusal" and refused["error"] == "refusal"

        assert usage_rows(s, ex["id"])["pg"]["input_tokens"] == 20_000  # extraction: all to its source
        u1 = usage_rows(s, en1["id"])
        assert set(u1) == {"blogs", "yt"}  # "old" was re-enriched by a later run: not matched
        assert (u1["blogs"]["n_items"], u1["yt"]["n_items"]) == (2, 1)
        assert u1["blogs"]["input_tokens"] > 2 * u1["yt"]["input_tokens"]  # long snippets cost more
        assert usage_rows(s, failed["id"]) == {}  # no items could be matched
        u_ref, u_fb = usage_rows(s, refused["id"]), usage_rows(s, fallback["id"])
        assert set(u_ref) == set(u_fb) == {"news", "yt"}
        assert u_ref["news"]["input_tokens"] == u_fb["news"]["input_tokens"]  # same mix for both calls
        assert_shares_add_up(s)

        by_type = s.claude_usage("call_type")
        total = sum(c["cost_usd"] for c in (_call(), _call(n_items=9, inp=20_000, out=1_000),
                                            _call(inp=2500, out=40), _call(model="claude-sonnet-5-5", inp=2500, out=300)))
        assert by_type["enrich"]["calls"] == 4 and by_type["extract"]["calls"] == 1
        assert by_type["enrich"]["cost_usd"] + by_type["extract"]["cost_usd"] == pytest.approx(total)
        by_source = s.claude_usage("source")
        assert set(by_source) == {"blogs", "yt", "pg", "news"}
        assert by_source["yt"]["calls"] == 3  # run 1's enrich call and both of run 6
        # the failed call has no split, so the source totals miss only its (zero) cost
        assert sum(v["cost_usd"] for v in by_source.values()) == pytest.approx(total)
        pat = s.claude_usage("profile")["pat"]
        assert (pat["calls"], pat["input_tokens"], pat["cost_usd"]) == (1, 0, 0.0)  # an unbilled failure
        assert s.claude_usage("run", run_id=6)[6]["calls"] == 2
    with Store(path) as s:  # reopening is a no-op
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert len(call_rows(s)) == 5
        assert s._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert s._conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v6_migration_is_all_or_nothing(tmp_path, monkeypatch):
    path = tmp_path / "digest.db"
    _v5_db(path)
    real = Store._backfill_calls.__func__
    seen = []

    def crash_on_run_6(cls, conn, run):
        seen.append(run["id"])
        if run["id"] == 6:
            raise RuntimeError("crash halfway")
        return real(cls, conn, run)

    monkeypatch.setattr(Store, "_backfill_calls", classmethod(crash_on_run_6))
    with pytest.raises(RuntimeError, match="crash halfway"):
        Store(path)
    assert 1 in seen  # rows of run 1 were already written when it crashed
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "5"
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert "claude_calls" not in tables and "call_source_usage" not in tables
    finally:
        conn.close()
    monkeypatch.undo()
    with Store(path) as s:  # and the migration simply runs again
        assert meta(s, "schema_version") == str(SCHEMA_VERSION)
        assert len(call_rows(s)) == 5


def schema_of(path) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    finally:
        conn.close()


def test_new_db_schema_equals_a_migrated_one(tmp_path):
    with Store(tmp_path / "new.db"):
        pass
    _v5_db(tmp_path / "v5.db")
    with Store(tmp_path / "v5.db"):
        pass
    _v4_db(tmp_path / "v4.db")
    with Store(tmp_path / "v4.db"):
        pass
    _v6_db(tmp_path / "v6.db")
    with Store(tmp_path / "v6.db"):
        pass
    new = schema_of(tmp_path / "new.db")
    assert schema_of(tmp_path / "v6.db") == schema_of(tmp_path / "v5.db") == new == schema_of(tmp_path / "v4.db")
    assert {"claude_calls", "call_source_usage", "item_topic_scores", "issues",
            "idx_issues_profile_period"} <= {r[1] for r in new}


def test_record_claude_calls_and_usage_queries(store):
    r1 = store.start_run(T0, dry_run=False)
    r2 = store.start_run(day(1), dry_run=False)
    enrich_call = ClaudeCall("enrich", HAIKU, 3, 1000, 100, cost_usd=0.00015, profile_id="me", sources=(
        SourceShare("a", 2, 700, 60, 0, 0, 0.0001), SourceShare("b", 1, 300, 40, 0, 0, 0.00005)))
    extract_call = ClaudeCall("extract", HAIKU, 9, 500, 50, cost_usd=None, source_id="b",
                              sources=(SourceShare("b", 9, 500, 50),))
    ids = store.record_claude_calls(r1, [enrich_call, extract_call], T0)
    store.record_claude_calls(r2, [ClaudeCall("onboard", HAIKU, 0, 10, 10, cost_usd=0.00001, profile_id="you")], day(1))
    assert len(ids) == 2
    row = store._conn.execute("SELECT * FROM claude_calls WHERE id = ?", (ids[0],)).fetchone()
    assert _from_db(row["created_at"]) == T0 and row["profile_id"] == "me" and row["source_id"] is None

    by_source = store.claude_usage("source")
    assert by_source["a"]["input_tokens"] == 700 and by_source["a"]["cost_usd"] == pytest.approx(0.0001)
    assert by_source["b"]["calls"] == 2 and by_source["b"]["input_tokens"] == 800
    assert by_source["b"]["cost_usd"] is None  # a billed call without a known price
    by_type = store.claude_usage("call_type")
    assert set(by_type) == {"enrich", "extract", "onboard"}  # call types are an open set
    assert store.claude_usage("profile")["me"]["n_items"] == 3
    assert set(store.claude_usage("call_type", run_id=r2)) == {"onboard"}
    assert set(store.claude_usage("source", run_id=r2)) == set()
    with pytest.raises(ValueError):
        store.claude_usage("model")
    # all or nothing: a bad row (empty call type) rolls back the whole batch
    with pytest.raises(sqlite3.IntegrityError):
        store.record_claude_calls(r2, [enrich_call, ClaudeCall("", HAIKU, 0)], day(1))
    assert store._conn.execute("SELECT COUNT(*) FROM claude_calls").fetchone()[0] == 3
    with pytest.raises(ValueError):
        store.record_claude_calls(r2, [enrich_call], datetime(2026, 3, 1))


# ---------------------------------------------------------------- schema v7: shared scoring + issues

import logging  # noqa: E402
from collections.abc import Mapping  # noqa: E402

from digest.store import Enrichment, SendRecord, SharedEnrichment  # noqa: E402

V5_URLS = [f"https://e.com/{k}" for k in ("b1", "b2", "y1", "old", "n1", "y2")]  # all enriched pre-v7
LEGACY_COLUMNS = ["item_url", "description", "topic", "model", "enriched_at"]


def _v6_db(path) -> None:
    """A database as the v6 code left it: the v5 history plus the usage tables, with one call."""
    from digest import store as store_mod

    _v5_db(path)
    conn = sqlite3.connect(path)
    conn.executescript(store_mod._V6 + f"""
        INSERT INTO claude_calls(run_id, call_type, profile_id, model, n_items, input_tokens, output_tokens,
                                 cost_usd, created_at)
            VALUES (6, 'enrich', 'tzuf', '{HAIKU}', 2, 2500, 300, 0.001, '{R6}');
        INSERT INTO call_source_usage(call_id, source_id, n_items, input_tokens, output_tokens, cost_usd)
            VALUES (1, 'news', 2, 2500, 300, 0.001);
        UPDATE meta SET value = '6' WHERE key = 'schema_version';
    """)
    conn.close()


def usage_dump(s: Store) -> tuple[list, list]:
    return ([tuple(r) for r in s._conn.execute("SELECT * FROM claude_calls ORDER BY id")],
            [tuple(r) for r in s._conn.execute("SELECT * FROM call_source_usage ORDER BY call_id, source_id")])


def names_in(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}


def test_migrates_v6_db_to_v7(tmp_path, caplog):
    path = tmp_path / "digest.db"
    _v6_db(path)
    with caplog.at_level(logging.INFO):
        s = Store(path)
    with s:
        assert meta(s, "schema_version") == "7"
        assert "from v6 to v7 (6 enriched item(s) to be scored again)" in caplog.text
        assert "to v6" not in caplog.text
        cols = {r["name"]: r for r in s._conn.execute("PRAGMA table_info(item_enrichment)")}
        assert list(cols) == LEGACY_COLUMNS + ["group_id", "reason", "taxonomy_version"]
        assert (cols["taxonomy_version"]["notnull"], cols["taxonomy_version"]["dflt_value"]) == (1, "0")
        # pre-v7 rows: not scored against any taxonomy yet
        assert [tuple(r) for r in s._conn.execute(
            "SELECT DISTINCT group_id, reason, taxonomy_version FROM item_enrichment")] == [(None, None, 0)]
        assert {"item_topic_scores", "issues", "idx_issues_profile_period"} <= names_in(s._conn)
        # the legacy readers still see the old rows; the shared reader ignores them by default
        assert s.get_enrichment(V5_URLS)["https://e.com/b1"].topic == "Other"
        assert s.get_scores("tzuf", V5_URLS)["https://e.com/b1"].score == 2
        assert s.get_shared(V5_URLS) == {}
        assert s.get_shared(V5_URLS, min_taxonomy_version=0)["https://e.com/b1"] == SharedEnrichment(
            "https://e.com/b1", "A description.", "", "Other", "", {}, HAIKU, _from_db(R1), 0)
        assert {i.url for i in s.items_needing_enrichment(T0, 1)} == set(V5_URLS)
        assert len(call_rows(s)) == 1  # v6 data untouched
    caplog.clear()
    with caplog.at_level(logging.INFO):
        s = Store(path)
    with s:  # reopening is a no-op
        assert "migrated" not in caplog.text
        assert meta(s, "schema_version") == "7"
        assert s._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert s._conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v5_db_to_v7_backfills_like_v6_did(tmp_path, monkeypatch):
    _v5_db(tmp_path / "a.db")
    _v5_db(tmp_path / "b.db")
    monkeypatch.setattr(Store, "_migrate_v7", lambda self: 0)  # a: stop at v6, as the v6 code did
    with Store(tmp_path / "a.db") as s:
        assert meta(s, "schema_version") == "6"
        at_v6 = usage_dump(s)
    monkeypatch.undo()
    assert len(at_v6[0]) == 5 and at_v6[1]
    with Store(tmp_path / "b.db") as s:  # b: v5 -> v7 in one open
        assert meta(s, "schema_version") == "7"
        assert usage_dump(s) == at_v6
        assert len(s.items_needing_enrichment(T0, 1)) == 6
    with Store(tmp_path / "a.db") as s:  # a: v6 -> v7 later
        assert meta(s, "schema_version") == "7"
        assert usage_dump(s) == at_v6
    assert schema_of(tmp_path / "a.db") == schema_of(tmp_path / "b.db")


@pytest.mark.parametrize("build", [_v5_db, _v6_db], ids=["from-v5", "from-v6"])
def test_v7_migration_is_all_or_nothing(tmp_path, monkeypatch, build):
    from digest import store as store_mod

    path = tmp_path / "digest.db"
    build(path)
    # fails after every v7 statement has run
    monkeypatch.setattr(store_mod, "_V7", store_mod._V7 + ";\nINSERT INTO no_such_table VALUES (1)")
    with pytest.raises(sqlite3.OperationalError, match="no_such_table"):
        Store(path)
    conn = sqlite3.connect(path)
    try:
        # a v5 DB keeps its (separately committed) v6 step
        assert conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0] == "6"
        assert [r[1] for r in conn.execute("PRAGMA table_info(item_enrichment)")] == LEGACY_COLUMNS
        assert not {"item_topic_scores", "issues", "idx_issues_profile_period"} & names_in(conn)
        n_calls = conn.execute("SELECT COUNT(*) FROM claude_calls").fetchone()[0]
    finally:
        conn.close()
    assert n_calls == (5 if build is _v5_db else 1)
    monkeypatch.undo()
    with Store(path) as s:  # and the migration simply runs again
        assert meta(s, "schema_version") == "7"
        assert len(call_rows(s)) == n_calls  # the v6 backfill did not run twice
        assert len(s.items_needing_enrichment(T0, 1)) == 6


def shared(n: int, scores: dict | None = None, version: int = 1, **kw) -> SharedEnrichment:
    fields = dict(item_url=f"https://example.com/{n}", description=f"Desc {n}", group_id="ai-agents",
                  group_label="AI agents", reason=f"Why {n}",
                  scores={"sas-ram": 3, "mcp": 1} if scores is None else scores,
                  model=HAIKU, enriched_at=day(1), taxonomy_version=version)
    return SharedEnrichment(**(fields | kw))


def topic_rows(s: Store) -> list[tuple]:
    return [tuple(r) for r in s._conn.execute("SELECT item_url, topic_id, score FROM item_topic_scores ORDER BY 1, 2")]


def test_shared_enrichment_is_immutable_value():
    scores = {"mcp": 2}
    e = shared(1, scores=scores)
    scores["viya"] = 3
    assert e.scores == {"mcp": 2}  # a copy
    with pytest.raises(TypeError):
        e.scores["viya"] = 3  # type: ignore[index]
    assert e == shared(1, scores={"mcp": 2}) and e != shared(1, scores={"mcp": 3})
    assert hash(e) == hash(shared(1, scores={"mcp": 2}))


def test_items_needing_enrichment(store):
    r1 = store.start_run(day(0), dry_run=False)
    store.add_items(r1, [item(1, published_at=day(-1))], day(0))
    r2 = store.start_run(day(3), dry_run=False)
    store.add_items(r2, [item(2), item(3, published_at=day(2)), item(4, published_at=day(-2)),
                         item(5, published_at=day(1)), item(6)], day(3))
    # 1, 2: nothing yet; 3: a legacy (v0) row; 4: scored with v1; 5: with v2; 6: v1, no sub-topic scored
    store.save_enrichment([Enrichment(item(3).url, "D", "Other", "m", day(3))], [])
    store.save_shared_enrichment([shared(4), shared(5, version=2), shared(6, scores={})])

    def urls(since: datetime, version: int) -> list[int]:
        return [int(i.url.rsplit("/", 1)[1]) for i in store.items_needing_enrichment(since, version)]

    # newest published first, undated last; item 1 was first seen before the window
    assert urls(day(1), 1) == [3, 2]
    assert urls(day(1), 2) == [3, 4, 2, 6]
    assert urls(day(1), 3) == [3, 5, 4, 2, 6]
    assert urls(day(0), 1) == [3, 1, 2]
    assert urls(day(3), 1) == [3, 2] and urls(day(3) + timedelta(microseconds=1), 1) == []
    assert store.items_needing_enrichment(day(0), 1)[1] == item(1, published_at=day(-1))
    for bad in (0, -1, True, "1"):
        with pytest.raises(ValueError):
            store.items_needing_enrichment(day(0), bad)
    with pytest.raises(ValueError):
        store.items_needing_enrichment(datetime(2026, 3, 1), 1)


def test_shared_enrichment_round_trip_and_replace(store):
    r = store.start_run(T0, dry_run=False)
    store.add_items(r, [item(1), item(2), item(3)], T0)
    u1, u2, u3 = (item(n).url for n in (1, 2, 3))
    store.save_enrichment([Enrichment(u3, "Old", "Other", "m", day(0))], [])  # a legacy row, upserted below
    a = shared(1)
    b = shared(2, scores={}, group_id="other", group_label="Other", reason="")
    c = shared(3, scores={"viya": 2})
    store.save_shared_enrichment([a, b, c])
    got = store.get_shared([u1, u2, u3, u1, "https://example.com/unknown"])
    assert got == {u1: a, u2: b, u3: c}
    assert got[u1].enriched_at.tzinfo is not None
    assert got[u2].scores == {} and isinstance(got[u2].scores, Mapping)
    with pytest.raises(TypeError):
        got[u1].scores["mcp"] = 2  # type: ignore[index]
    # the legacy reader sees the group label as the topic
    assert store.get_enrichment([u1])[u1] == Enrichment(u1, "Desc 1", "AI agents", HAIKU, day(1))
    assert store.get_enrichment([u3])[u3].description == "Desc 3"
    assert store.get_shared([]) == {}

    # saving again replaces the scores (stale sub-topics are removed, not merged); others untouched
    store.save_shared_enrichment([shared(1, scores={"mcp": 2, "viya": 1}, description="New", version=2)])
    assert store.get_shared([u1])[u1] == shared(1, scores={"mcp": 2, "viya": 1}, description="New", version=2)
    assert topic_rows(store) == [(u1, "mcp", 2), (u1, "viya", 1), (u3, "viya", 2)]
    store.save_shared_enrichment([shared(1, scores={})])
    assert store.get_shared([u1])[u1].scores == {}
    assert topic_rows(store) == [(u3, "viya", 2)]
    # the same url twice in one call: the last row wins
    store.save_shared_enrichment([shared(3, scores={"a": 1}), shared(3, scores={"b": 2}, reason="Last")])
    assert (store.get_shared([u3])[u3].reason, topic_rows(store)) == ("Last", [(u3, "b", 2)])


@pytest.mark.parametrize("bad, error", [
    (dict(scores={"mcp": 4}), ValueError),
    (dict(scores={"mcp": 0}), ValueError),  # 0 is "no row", never stored
    (dict(scores={"mcp": True}), ValueError),
    (dict(scores={"mcp": 2.0}), ValueError),
    (dict(scores={"": 2}), ValueError),
    (dict(taxonomy_version=0), ValueError),
    (dict(group_id=""), ValueError),
    (dict(enriched_at=datetime(2026, 3, 2)), ValueError),
    (dict(item_url="https://example.com/never-stored"), sqlite3.IntegrityError),  # foreign key
], ids=["score-4", "score-0", "score-bool", "score-float", "empty-topic", "version-0", "empty-group",
        "naive-datetime", "unknown-item"])
def test_save_shared_enrichment_is_all_or_nothing(store, bad, error):
    r = store.start_run(T0, dry_run=False)
    store.add_items(r, [item(1), item(2), item(3)], T0)
    urls = [item(n).url for n in (1, 2, 3)]
    store.save_shared_enrichment([shared(1)])
    before = (store.get_shared(urls, min_taxonomy_version=0), topic_rows(store))
    with pytest.raises(error):
        store.save_shared_enrichment([shared(1, scores={"viya": 3}, description="Changed"), shared(2), shared(3, **bad)])
    assert (store.get_shared(urls, min_taxonomy_version=0), topic_rows(store)) == before


def test_get_shared_filters_by_taxonomy_version(store):
    r = store.start_run(T0, dry_run=False)
    store.add_items(r, [item(1), item(2), item(3)], T0)
    u1, u2, u3 = (item(n).url for n in (1, 2, 3))
    store.save_enrichment([Enrichment(u1, "Old", "Other", "m", day(1))], [])  # legacy: version 0
    store.save_shared_enrichment([shared(2), shared(3, version=2)])
    assert set(store.get_shared([u1, u2, u3])) == {u2, u3}
    assert set(store.get_shared([u1, u2, u3], min_taxonomy_version=2)) == {u3}
    assert set(store.get_shared([u1, u2, u3], min_taxonomy_version=3)) == set()
    assert store.get_shared([u1, u2], min_taxonomy_version=0) == {
        u1: SharedEnrichment(u1, "Old", "", "Other", "", {}, "m", day(1), 0), u2: shared(2)}


def test_get_shared_batches_urls_and_scores(store):
    r = store.start_run(T0, dry_run=False)
    items = [item(n) for n in range(1200)]
    store.add_items(r, items, T0)
    store.save_shared_enrichment([shared(n, scores={"mcp": n % 3 + 1, f"t{n % 7}": 1}) for n in range(1200)])
    statements: list[str] = []
    store._conn.set_trace_callback(statements.append)
    try:
        got = store.get_shared([i.url for i in items] + ["https://example.com/unknown"])
    finally:
        store._conn.set_trace_callback(None)
    assert len(got) == 1200
    assert all(got[i.url].scores == {"mcp": n % 3 + 1, f"t{n % 7}": 1} for n, i in enumerate(items))
    # 3 batches of item_enrichment and 3 of item_topic_scores, not one query per item
    assert len([q for q in statements if q.lstrip().upper().startswith("SELECT")]) == 6


def test_v7_table_constraints(store):
    r = store.start_run(T0, dry_run=False)
    store.add_items(r, [item(1)], T0)
    store.record_send(SendRecord(r, "me", "send", T0, "<m1>", 1, "Digest"))
    send_id = store._conn.execute("SELECT id FROM sends").fetchone()[0]
    q = store._conn.execute

    def issue(profile="me", kind="daily", period="d:2026-10-25", status="sent", send=send_id, run=r):
        q("INSERT INTO issues(run_id, profile_id, kind, period_key, status, send_id, decided_at) "
          "VALUES (?, ?, ?, ?, ?, ?, ?)", (run, profile, kind, period, status, send, "2026-10-25T04:10:00.000000+00:00"))

    issue()
    assert q("SELECT n_shown FROM issues").fetchone()[0] == 0  # default
    issue(profile="you", status="empty", send=None)  # same period, another subscriber
    issue(kind="weekly", period="w:2026-10-25", status="dry-run", send=None)
    issue(kind="welcome", period="welcome", status="empty", send=None)
    for bad in (
        dict(),  # the same subscriber and period again
        dict(kind="weekly", status="empty", send=None),  # ... even as another kind
        dict(period="d:2026-10-26", send=None),  # sent without its email
        dict(period="d:2026-10-26", status="empty"),  # an email for an empty issue
        dict(period="d:2026-10-26", status="dry-run"),
        dict(period="d:2026-10-26", status="bounced", send=None),
        dict(period="d:2026-10-26", kind="yearly"),
        dict(period="d:2026-10-26", send=999),  # unknown send (foreign key)
        dict(period="d:2026-10-26", run=999),  # unknown run (foreign key)
    ):
        with pytest.raises(sqlite3.IntegrityError):
            issue(**bad)
    assert q("SELECT COUNT(*) FROM issues").fetchone()[0] == 4

    u1 = item(1).url
    q("INSERT INTO item_topic_scores VALUES (?, 'mcp', 3)", (u1,))
    for row in ((u1, "mcp", 2), (u1, "viya", 0), (u1, "viya", 4), ("https://example.com/nope", "mcp", 1)):
        with pytest.raises(sqlite3.IntegrityError):
            q("INSERT INTO item_topic_scores VALUES (?, ?, ?)", row)
