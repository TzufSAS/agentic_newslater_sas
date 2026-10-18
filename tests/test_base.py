from datetime import datetime, timezone

import pytest

from digest.sources import base
from digest.sources.base import (
    FETCHERS,
    SNIPPET_MAX,
    FetchResult,
    RawItem,
    SourceConfig,
    register,
    run_fetcher,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _src(type_="fake", id_="s1"):
    return SourceConfig(id=id_, name="S", type=type_)


def test_naive_datetime_rejected():
    with pytest.raises(ValueError):
        RawItem(url="u", title="t", source_id="s", published_at=datetime(2026, 1, 1))


def test_none_and_aware_datetime_ok():
    assert RawItem(url="u", title="t", source_id="s", published_at=None).published_at is None
    assert RawItem(url="u", title="t", source_id="s", published_at=NOW).published_at == NOW


def test_snippet_truncated():
    item = RawItem(url="u", title="t", source_id="s", published_at=None, snippet="x" * 5000)
    assert len(item.snippet) == SNIPPET_MAX


def test_source_config_extra_keys_and_id_pattern():
    s = SourceConfig(id="a-1", name="n", type="rss", scraper="foo", repo="o/r")
    assert s.scraper == "foo" and s.repo == "o/r"
    assert s.enabled and s.lookback_days == 1 and s.silent_after_days == 14
    with pytest.raises(ValueError):
        SourceConfig(id="Bad_ID", name="n", type="rss")


@pytest.fixture
def clean_fetchers():
    saved = dict(FETCHERS)
    yield
    FETCHERS.clear()
    FETCHERS.update(saved)


def test_register_and_run_ok(clean_fetchers):
    @register
    class Good:
        type = "fake"

        def fetch(self, source, since):
            return FetchResult(source_id=source.id, items=[], ok=True)

    assert isinstance(FETCHERS["fake"], Good)
    res = run_fetcher(_src(), NOW)
    assert res.ok and res.error is None and res.duration_s >= 0


def test_run_fetcher_catches_exceptions(clean_fetchers):
    @register
    class Boom:
        type = "boom"

        def fetch(self, source, since):
            raise RuntimeError("kaput")

    res = run_fetcher(_src("boom"), NOW)
    assert not res.ok and res.items == []
    assert res.error == "RuntimeError: kaput"
    assert res.source_id == "s1"


def test_run_fetcher_unknown_type(clean_fetchers):
    res = run_fetcher(_src("nope"), NOW)
    assert not res.ok and res.items == [] and "nope" in res.error


# ---------------------------------------------------------------- fallback

PRIMARY_CALL = {"model": "p", "cost_usd": 0.01}
FALLBACK_CALL = {"model": "f", "cost_usd": 0.02}


def _item(source_id="s1", url="https://example.com/a"):
    return RawItem(url=url, title="T", source_id=source_id, published_at=None)


@pytest.fixture
def fb_fetchers(clean_fetchers):
    """Fake 'prim' (behaviour set per test) and 'fbk' fetchers that record how they were called."""
    log = {"prim": [], "fbk": []}
    behaviour = {"prim": "ok", "fbk": "ok"}

    def make(name):
        @register
        class F:
            type = name

            def fetch(self, source, since):
                log[name].append(source)
                mode = behaviour[name]
                if mode == "raise":
                    err = RuntimeError(f"{name} exploded")
                    err.calls = [PRIMARY_CALL] if name == "prim" else [FALLBACK_CALL]
                    raise err
                if mode == "notok":
                    return FetchResult(source_id=source.id, items=[], ok=False, error=f"{name} said no",
                                       calls=[PRIMARY_CALL] if name == "prim" else [FALLBACK_CALL])
                return FetchResult(
                    source_id=source.id, items=[_item(source.id, f"https://example.com/{name}")], ok=True,
                    warnings=[f"{name} minor"] if name == "fbk" else [],
                    calls=[PRIMARY_CALL] if name == "prim" else [FALLBACK_CALL],
                )

    make("prim")
    make("fbk")
    return log, behaviour


def _fb_src(**extra):
    return SourceConfig(
        id="s1", name="S", type="prim", url="https://primary", lookback_days=3, silent_after_days=9,
        topics=["t"], fallback={"type": "fbk", "scraper": "page", "url": "https://fallback", "x": 1}, **extra,
    )


def test_fallback_not_used_when_primary_ok(fb_fetchers):
    log, _ = fb_fetchers
    res = run_fetcher(_fb_src(), NOW)
    assert res.ok and res.warnings == [] and len(log["fbk"]) == 0
    assert res.primary_ok is True and res.fallback_used is False and res.primary_error is None
    assert [i.url for i in res.items] == ["https://example.com/prim"]


@pytest.mark.parametrize("mode,expected_err", [("raise", "RuntimeError: prim exploded"), ("notok", "prim said no")])
def test_fallback_used_when_primary_fails(fb_fetchers, mode, expected_err):
    log, behaviour = fb_fetchers
    behaviour["prim"] = mode
    res = run_fetcher(_fb_src(), NOW)

    assert res.ok and res.error is None and res.source_id == "s1"
    assert [i.url for i in res.items] == ["https://example.com/fbk"]
    # Quiet: only the fallback's own warnings; the primary failure is carried separately.
    assert res.warnings == ["fbk minor"]
    assert res.fallback_used is True and res.primary_ok is False
    assert res.primary_error == expected_err
    assert res.calls == [PRIMARY_CALL, FALLBACK_CALL]
    assert res.duration_s >= 0
    # The fallback runs as its own SourceConfig: same id/name/windows, its own type + keys, not the primary's url.
    (fb_src,) = log["fbk"]
    assert (fb_src.id, fb_src.name, fb_src.type, fb_src.lookback_days, fb_src.silent_after_days) == ("s1", "S", "fbk", 3, 9)
    assert fb_src.url == "https://fallback" and fb_src.scraper == "page" and fb_src.x == 1
    assert fb_src.fallback is None


def test_fallback_duration_is_total(clean_fetchers):
    import time

    for name in ("slow1", "slow2"):
        @register
        class Slow:
            type = name

            def fetch(self, source, since, _n=name):
                time.sleep(0.05)
                if _n == "slow1":
                    raise RuntimeError("no")
                return FetchResult(source_id=source.id, items=[], ok=True)

    res = run_fetcher(SourceConfig(id="s1", name="S", type="slow1", fallback={"type": "slow2"}), NOW)
    assert res.ok and res.duration_s >= 0.1


def test_both_fail_reports_both_errors(fb_fetchers):
    _, behaviour = fb_fetchers
    behaviour["prim"] = "raise"
    behaviour["fbk"] = "notok"
    res = run_fetcher(_fb_src(), NOW)
    assert not res.ok and res.items == [] and res.source_id == "s1"
    assert res.error == "primary (prim) failed: RuntimeError: prim exploded; fallback (fbk/page) failed: fbk said no"
    assert res.primary_ok is False and res.fallback_used is False
    assert res.calls == [PRIMARY_CALL, FALLBACK_CALL]


def test_fallback_raising_also_counts_as_failed(fb_fetchers):
    _, behaviour = fb_fetchers
    behaviour["prim"] = "notok"
    behaviour["fbk"] = "raise"
    res = run_fetcher(_fb_src(), NOW)
    assert not res.ok
    assert "prim said no" in res.error and "RuntimeError: fbk exploded" in res.error


def test_no_fallback_configured_unchanged(fb_fetchers):
    log, behaviour = fb_fetchers
    behaviour["prim"] = "raise"
    res = run_fetcher(SourceConfig(id="s1", name="S", type="prim"), NOW)
    assert not res.ok and res.error == "RuntimeError: prim exploded" and res.warnings == []
    assert res.calls == [PRIMARY_CALL] and log["fbk"] == []


def test_fallback_with_unknown_type_fails_cleanly(fb_fetchers):
    _, behaviour = fb_fetchers
    behaviour["prim"] = "raise"
    src = SourceConfig(id="s1", name="S", type="prim", fallback={"type": "nope"})
    res = run_fetcher(src, NOW)
    assert not res.ok and "primary (prim) failed" in res.error and "UnknownSourceType" in res.error


def test_fallback_has_no_chained_fallback():
    with pytest.raises(ValueError, match="one level"):
        SourceConfig(id="s1", name="S", type="rss", fallback={"type": "scraper", "fallback": {"type": "rss"}})
    with pytest.raises(ValueError, match="type"):
        SourceConfig(id="s1", name="S", type="rss", fallback={"url": "x"})


def test_fallback_unavailable_message():
    from digest.sources.base import fallback_unavailable_message

    yt = SourceConfig(id="yt", name="YT", type="rss",
                      fallback={"type": "scraper", "scraper": "youtube_page", "url": "https://x"})
    assert fallback_unavailable_message(yt, 7) == "Feed unavailable for 7 days; using the channel-page fallback"
    other = SourceConfig(id="o", name="O", type="prim", fallback={"type": "fbk", "scraper": "page"})
    assert fallback_unavailable_message(other, 1) == "Prim unavailable for 1 day; using the fbk/page fallback"


def test_fallback_alert_after_days_config():
    assert SourceConfig(id="s1", name="S", type="rss").fallback_alert_after_days == 7
    assert SourceConfig(id="s1", name="S", type="rss", fallback_alert_after_days=3).fallback_alert_after_days == 3
    with pytest.raises(ValueError):
        SourceConfig(id="s1", name="S", type="rss", fallback_alert_after_days=0)
