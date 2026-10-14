from datetime import UTC, datetime, timedelta, timezone

import pytest

from digest.sources.base import FetchResult, RawItem
from digest.store import SCHEMA_VERSION, SourceHealth, Store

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
        assert s.last_successful_run_start() == day(0)
        r2 = s.start_run(day(1), dry_run=False)
        assert r2 > r1
        assert s.add_items(r2, [item(1), item(2), item(3)], day(1)) == [item(3)]
        assert s.source_health("s1").last_ok_at == day(0)


def test_last_successful_run_start_ignores_failed_and_unfinished(store):
    assert store.last_successful_run_start() is None
    r1 = store.start_run(day(0), dry_run=False)
    store.finish_run(r1, day(0), "ok", {})
    r2 = store.start_run(day(1), dry_run=False)
    store.finish_run(r2, day(1), "partial", {})
    r3 = store.start_run(day(2), dry_run=False)
    store.finish_run(r3, day(2), "failed", {})
    store.start_run(day(3), dry_run=False)  # unfinished
    assert store.last_successful_run_start() == day(1)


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
    got = store.last_successful_run_start()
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
