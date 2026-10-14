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
