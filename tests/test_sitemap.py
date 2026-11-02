from __future__ import annotations

import gzip
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from digest.sources import base
from digest.sources.base import SourceConfig, run_fetcher
from digest.sources.sitemap import SitemapFetcher, title_from_slug

FIX = Path(__file__).parent / "fixtures" / "sitemap"
BASE = "https://communities.sas.com"
LIB = f"{BASE}/t5/SAS-Communities-Library"
PATTERN = r"^https://communities\.sas\.com/t5/SAS-Communities-Library/.+/ta-p/\d+$"
SINCE = datetime(2026, 10, 16, tzinfo=timezone.utc)
NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


def src(**extra) -> SourceConfig:
    extra.setdefault("url", f"{BASE}/sitemap_library.xml.gz")
    extra.setdefault("url_pattern", PATTERN)
    return SourceConfig(id="t", name="T", type="sitemap", **extra)


class FakeResp:
    def __init__(self, content: bytes, status=200, content_type="text/xml;charset=UTF-8"):
        self.content = content
        self.status_code = status
        self.headers = {"content-type": content_type}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Server Error", response=self)


def urlset(*entries: tuple[str, str | None]) -> bytes:
    rows = []
    for loc, lastmod in entries:
        lm = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
        rows.append(f"<url><loc>{loc}</loc><changefreq>hourly</changefreq>{lm}</url>")
    return f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="{NS}">{"".join(rows)}</urlset>'.encode()


def art(slug: str, n: int = 1) -> str:
    return f"{LIB}/{slug}/ta-p/{n}"


@pytest.fixture
def get(monkeypatch):
    """requests.get returns / raises the queued items in order (or by URL); sleeps are recorded."""
    from digest.sources import rss

    calls: list[tuple[str, dict]] = []
    sleeps: list[float] = []
    queue: list = []
    by_url: dict = {}

    def _get(url, **kw):
        calls.append((url, kw))
        r = by_url[url] if url in by_url else queue.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(requests, "get", _get)
    monkeypatch.setattr(rss, "_sleep", sleeps.append)

    def install(*responses, **urls):
        queue[:] = list(responses)
        by_url.clear()
        by_url.update({k.replace("__", "/"): v for k, v in urls.items()})
        calls.clear()
        sleeps.clear()
        return calls, sleeps

    install.by_url = by_url
    return install


def fetch(source=None, since=SINCE):
    return run_fetcher(source or src(), since)


# ---------- parsing real data ----------

def test_real_fixture_plain_and_gzip(get):
    raw = (FIX / "sas_communities_library.xml").read_bytes()
    for body in (raw, gzip.compress(raw)):  # served as plain XML despite the .gz name; or really gzipped
        calls, _ = get(FakeResp(body))
        res = fetch()
        assert res.ok, res.error
        assert [i.title for i in res.items] == [
            "Educators Discover Flexible Ways to Make the Curiosity Cup Work",
            "SASVoice From Ad Hoc Training to continuous skills development",
            "Switching from ingress nginx to Contour Understanding Hostname",
        ]
        first = res.items[0]
        assert first.url == f"{LIB}/Educators-Discover-Flexible-Ways-to-Make-the-Curiosity-Cup-Work/ta-p/994885"
        assert first.published_at == datetime(2026, 10, 16, 19, 43, 31, tzinfo=timezone.utc)
        assert (first.author, first.snippet, first.tags, first.source_id) == ("", "", ("communities",), "t")
        url, kw = calls[0]
        assert url == f"{BASE}/sitemap_library.xml.gz"
        assert kw["timeout"] == 60 and kw["headers"]["User-Agent"].startswith("digest-bot/")


def test_real_fixture_all_entries_and_pattern():
    from digest.sources import sitemap

    kind, entries = sitemap._parse_sitemap((FIX / "sas_communities_library.xml").read_bytes(), "text/xml", "u")
    assert kind == "urlset" and len(entries) == 30
    assert all(lm for _, lm in entries)


# ---------- not a sitemap ----------

CHALLENGE = b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>Enable JavaScript</body></html>"


@pytest.mark.parametrize(
    "resp",
    [
        FakeResp(CHALLENGE, content_type="text/html; charset=UTF-8"),
        FakeResp(CHALLENGE, content_type="text/xml"),  # lying content-type
        FakeResp(b"<html><body>hi</body></html>", content_type="application/xml"),
        FakeResp(b"<?xml version='1.0'?><rss version='2.0'><channel/></rss>"),
        FakeResp(b"not xml at all"),
        FakeResp(b"<urlset xmlns='%s'><url>" % NS.encode()),  # truncated
    ],
    ids=["challenge-html", "challenge-xml-ct", "html-no-doctype", "rss", "garbage", "truncated"],
)
def test_not_a_sitemap_raises(get, resp):
    get(resp)
    res = fetch()
    assert not res.ok and res.items == []
    assert "RuntimeError: sitemap: not a sitemap (bot challenge?)" in res.error


def test_challenge_403_is_an_error_without_retry(get):
    calls, sleeps = get(FakeResp(CHALLENGE, status=403, content_type="text/html"), FakeResp(urlset((art("A"), "2026-10-17"))))
    res = fetch()
    assert not res.ok and "403" in res.error
    assert len(calls) == 1 and sleeps == []


@pytest.mark.parametrize(
    "body",
    [
        b'<?xml version="1.0"?><!DOCTYPE urlset [<!ENTITY x "y">]><urlset xmlns="%s"></urlset>' % NS.encode(),
        b'<?xml version="1.0"?><!doctype urlset><urlset xmlns="%s"></urlset>' % NS.encode(),
        b'<urlset xmlns="%s"><!ENTITY x "y"></urlset>' % NS.encode(),
        b"<?xml version='1.0'?>" + b"<!-- pad -->" * 400 + b'<!DOCTYPE urlset [<!ENTITY a "aaaa">]><urlset xmlns="%s"/>' % NS.encode(),
    ],
    ids=["doctype-entity", "doctype-lowercase", "entity-only", "doctype-after-2kb"],
)
def test_doctype_and_entity_rejected(get, body):
    get(FakeResp(body), FakeResp(gzip.compress(body)))
    for _ in range(2):
        res = fetch()
        assert not res.ok and "DOCTYPE/ENTITY" in res.error


def test_corrupt_gzip(get):
    get(FakeResp(b"\x1f\x8b\x08garbage"))
    res = fetch()
    assert not res.ok and "gzip" in res.error


# ---------- windowing, filtering ----------

def test_since_uses_lastmod_with_offset(get):
    # 2026-10-15T17:26:52-07:00 == 2026-10-16T00:26:52Z, 2026-10-15T16:59:59-07:00 == 23:59:59Z (before)
    get(FakeResp(urlset(
        (art("In", 1), "2026-10-15T17:26:52-07:00"),
        (art("Out", 2), "2026-10-15T16:59:59-07:00"),
        (art("Exact", 3), "2026-10-16T00:00:00Z"),
        (art("Plus", 4), "2026-10-16T02:30:00+02:00"),  # 00:30Z
        (art("Naive", 5), "2026-10-16T01:00:00"),  # no offset: UTC
    )))
    res = fetch()
    assert {i.title for i in res.items} == {"In", "Exact", "Plus", "Naive"}
    assert all(i.published_at.utcoffset() == timedelta(0) for i in res.items)


def test_date_only_lastmod_is_noon_utc(get):
    get(FakeResp(urlset((art("Day", 1), "2026-10-16"), (art("Before", 2), "2026-10-15"))))
    res = fetch(since=datetime(2026, 10, 16, 11, 59, tzinfo=timezone.utc))
    assert [i.title for i in res.items] == ["Day"]
    assert res.items[0].published_at == datetime(2026, 10, 16, 12, tzinfo=timezone.utc)
    get(FakeResp(urlset((art("Day", 1), "2026-10-16"))))
    assert fetch(since=datetime(2026, 10, 16, 12, 1, tzinfo=timezone.utc)).items == []


def test_no_lastmod_or_bad_lastmod_skipped(get):
    get(FakeResp(urlset((art("Has", 1), "2026-10-17T00:00:00Z"), (art("None", 2), None), (art("Bad", 3), "yesterday"))))
    res = fetch()
    assert res.ok and [i.title for i in res.items] == ["Has"]


def test_url_pattern_filter(get):
    get(FakeResp(urlset(
        (art("Good", 10), "2026-10-17"),
        (f"{BASE}/t5/SAS-Communities-Library/tkb-p/library", "2026-10-17"),
        (f"{BASE}/t5/Other-Board/Thing/ta-p/11", "2026-10-17"),
        (f"{LIB}/Odd/ta-p/abc", "2026-10-17"),
    )))
    res = fetch()
    assert [i.url for i in res.items] == [art("Good", 10)]


def test_pattern_matching_nothing_at_all_raises(get):
    get(FakeResp(urlset((f"{BASE}/other/page", "2026-10-17"), (f"{BASE}/x/y", "2026-10-17"))))
    res = fetch()
    assert not res.ok and "none match url_pattern" in res.error
    # same when the matching entries have no lastmod: the pattern did match, so that is not an error
    get(FakeResp(urlset((art("A"), None))))
    res = fetch()
    assert res.ok and res.items == []


def test_empty_sitemap_raises(get):
    get(FakeResp(urlset()))
    assert not fetch().ok


def test_quiet_window_is_ok(get):
    get(FakeResp(urlset((art("Old", 1), "2026-09-01T10:00:00-07:00"))))
    res = fetch()
    assert res.ok and res.items == [] and res.error is None


def test_no_url_pattern_means_everything(get):
    get(FakeResp(urlset((f"{BASE}/a/b-c", "2026-10-17"))))
    s = SourceConfig(id="t", name="T", type="sitemap", url=f"{BASE}/sitemap.xml")
    res = fetch(s)
    assert res.ok and [i.title for i in res.items] == ["b c"]


# ---------- titles ----------

@pytest.mark.parametrize(
    "url, title",
    [
        (f"{LIB}/Switching-from-ingress-nginx/ta-p/994946", "Switching from ingress nginx"),
        (f"{LIB}/10-choses-que-les-d%C3%A9cideurs-en-assurance/ta-p/958652", "10 choses que les décideurs en assurance"),
        (f"{LIB}/H%C3%A9l%C3%A8ne-s-journey--From-A--B/ta-p/912640", "Hélène s journey From A B"),
        (f"{LIB}/Keep-CASING-As_Is/ta-p/1", "Keep CASING As_Is"),
        (f"{BASE}/blog/2026/my-post-title", "my post title"),
        (f"{BASE}/blog/my-post-title/", "my post title"),
        (f"{BASE}/kb/my-post/ta-p/12345/", "my post"),  # generic rule: 2nd-to-last non-numeric segment
        (f"{BASE}/12345", ""),
        (f"{BASE}/%E2%9C%93-done", "✓ done"),
        (f"{BASE}/", ""),
    ],
)
def test_title_from_slug(url, title):
    assert title_from_slug(url) == title


def test_bad_title_from_rejected(get):
    get(FakeResp(urlset((art("A"), "2026-10-17"))))
    res = fetch(src(title_from="page"))
    assert not res.ok and "title_from" in res.error


# ---------- max_items, ordering, dedupe ----------

def test_newest_first_and_max_items(get):
    entries = [(art(f"Post-{n}", n), f"2026-10-{10 + n:02d}T08:00:00Z") for n in range(1, 8)]
    entries.insert(3, entries[0])  # exact duplicate entry
    get(FakeResp(urlset(*entries)), FakeResp(urlset(*entries)))
    res = fetch(since=datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert [i.title for i in res.items][:3] == ["Post 7", "Post 6", "Post 5"]
    assert len(res.items) == 7 and len({i.url for i in res.items}) == 7
    res = fetch(src(max_items=3), since=datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert [i.title for i in res.items] == ["Post 7", "Post 6", "Post 5"]


def test_unsorted_input_is_sorted(get):
    get(FakeResp(urlset((art("Old", 1), "2026-10-16T01:00:00Z"), (art("New", 2), "2026-10-17T01:00:00Z"))))
    assert [i.title for i in fetch().items] == ["New", "Old"]


@pytest.mark.parametrize("bad", [0, -1, "5", True])
def test_invalid_max_items(get, bad):
    get(FakeResp(urlset((art("A"), "2026-10-17"))))
    res = fetch(src(max_items=bad))
    assert not res.ok and "max_items" in res.error


def test_invalid_regex(get):
    get(FakeResp(urlset((art("A"), "2026-10-17"))))
    res = fetch(src(url_pattern="(["))
    assert not res.ok and "url_pattern" in res.error


def test_tags_override(get):
    get(FakeResp(urlset((art("A"), "2026-10-17"))))
    assert fetch(src(tags=["x", "y"])).items[0].tags == ("x", "y")


# ---------- sitemap index ----------

def index(*locs: str) -> bytes:
    rows = "".join(f"<sitemap><loc>{loc}</loc><lastmod>2026-10-17</lastmod></sitemap>" for loc in locs)
    return f'<?xml version="1.0"?><sitemapindex xmlns="{NS}">{rows}</sitemapindex>'.encode()


def test_sitemap_index_with_include_sitemaps(get):
    root = f"{BASE}/sitemap.xml"
    lib, blog, other = f"{BASE}/sitemap_library.xml.gz", f"{BASE}/sitemap_blog.xml", f"{BASE}/sitemap_forum.xml"
    calls, _ = get(
        FakeResp(index(lib, blog, other)),
        FakeResp(urlset((art("From-Lib", 1), "2026-10-17T10:00:00Z"))),
        FakeResp(gzip.compress(urlset((art("From-Blog", 2), "2026-10-18T10:00:00Z")))),
    )
    res = fetch(src(url=root, include_sitemaps=[r"sitemap_library", r"sitemap_blog\.xml$"]))
    assert res.ok, res.error
    assert [c[0] for c in calls] == [root, lib, blog]
    assert [i.title for i in res.items] == ["From Blog", "From Lib"]


def test_sitemap_index_requires_include_sitemaps(get):
    calls, _ = get(FakeResp(index(f"{BASE}/a.xml")))
    res = fetch(src(url=f"{BASE}/sitemap.xml"))
    assert not res.ok and "include_sitemaps" in res.error and len(calls) == 1


def test_sitemap_index_no_child_matches(get):
    get(FakeResp(index(f"{BASE}/a.xml")))
    res = fetch(src(url=f"{BASE}/sitemap.xml", include_sitemaps=["library"]))
    assert not res.ok and "no child sitemap" in res.error


def test_sitemap_index_nested_index_rejected(get):
    get(FakeResp(index(f"{BASE}/a.xml")), FakeResp(index(f"{BASE}/b.xml")))
    res = fetch(src(url=f"{BASE}/sitemap.xml", include_sitemaps=["a"]))
    assert not res.ok and "one level" in res.error


def test_sitemap_index_too_many_children(get):
    get(FakeResp(index(*(f"{BASE}/s{n}.xml" for n in range(25)))))
    res = fetch(src(url=f"{BASE}/sitemap.xml", include_sitemaps=["s"]))
    assert not res.ok and "narrow" in res.error


def test_include_sitemaps_must_be_a_list(get):
    get(FakeResp(urlset((art("A"), "2026-10-17"))))
    assert not fetch(src(include_sitemaps="library")).ok


def test_urlset_ignores_include_sitemaps(get):
    get(FakeResp(urlset((art("A"), "2026-10-17"))))
    assert len(fetch(src(include_sitemaps=["whatever"])).items) == 1


# ---------- retries ----------

@pytest.mark.parametrize(
    "first",
    [FakeResp(b"slow", status=429), FakeResp(b"boom", status=503), requests.ConnectionError("reset"), requests.Timeout("slow")],
    ids=["429", "503", "connection", "timeout"],
)
def test_retry_succeeds_on_second_attempt(get, first):
    calls, sleeps = get(first, FakeResp(urlset((art("A"), "2026-10-17"))))
    res = fetch()
    assert res.ok and len(res.items) == 1
    assert len(calls) == 2 and sleeps == [2.0]


def test_retry_gives_up_after_three_attempts(get):
    calls, sleeps = get(*(FakeResp(b"x", status=503) for _ in range(3)))
    res = fetch()
    assert not res.ok and "503" in res.error and "after 3 attempts" in res.error
    assert len(calls) == 3 and sleeps == [2.0, 5.0]


@pytest.mark.parametrize("status", [403, 404, 410])
def test_no_retry_on_403_and_other_4xx(get, status):
    calls, sleeps = get(FakeResp(b"no", status=status), FakeResp(urlset((art("A"), "2026-10-17"))))
    res = fetch()
    assert not res.ok and str(status) in res.error
    assert len(calls) == 1 and sleeps == []


def test_not_a_sitemap_is_not_retried(get):
    calls, _ = get(FakeResp(CHALLENGE, content_type="text/html"), FakeResp(urlset((art("A"), "2026-10-17"))))
    assert not fetch().ok and len(calls) == 1


# ---------- registry / fallback ----------

def test_registered_and_missing_url():
    assert base.FETCHERS["sitemap"].__class__ is SitemapFetcher
    with pytest.raises(ValueError, match="no url"):
        SitemapFetcher().fetch(SourceConfig(id="t", name="T", type="sitemap"), SINCE)


def test_fallback_used_when_sitemap_fails(get, monkeypatch):
    get(FakeResp(CHALLENGE, content_type="text/html"))
    from digest.sources.base import FetchResult, RawItem

    class FakeScraper:
        type = "scraper"

        def fetch(self, source, since):
            it = RawItem(url=art("S"), title="S", source_id=source.id, published_at=SINCE)
            return FetchResult(source_id=source.id, items=[it], ok=True)

    monkeypatch.setitem(base.FETCHERS, "scraper", FakeScraper())
    s = src(fallback={"type": "scraper", "scraper": "sas_communities", "url": f"{LIB}/tkb-p/library"})
    res = run_fetcher(s, SINCE)
    assert res.ok and res.fallback_used and res.primary_ok is False
    assert "not a sitemap" in res.primary_error


def _shipped_communities():
    from digest.registry import load_registry

    return next(s for s in load_registry(Path(__file__).parent.parent / "sources.yaml") if s.id == "sas-communities")


def test_shipped_sas_communities_config_reads_the_rss_feed(get):
    cfg = _shipped_communities()
    assert cfg.type == "rss" and cfg.silent_after_days == 7 and cfg.fallback["type"] == "sitemap"
    feed = Path(__file__).parent / "fixtures" / "rss" / "sas_communities_library.xml"
    get(FakeResp(feed.read_bytes()))
    res = run_fetcher(cfg, datetime(2026, 10, 20, tzinfo=timezone.utc))
    assert res.ok and not res.fallback_used and len(res.items) == 2
    first = res.items[0]
    # the full title (not the slug, which the site cuts at ~64 characters), the author and the text
    assert first.title == ("From Risk Measurement to Risk Decisions: How SAS Connects the Models to the "
                           "Business Choices They Inform")
    assert first.url == art("From-Risk-Measurement-to-Risk-Decisions-How-SAS-Connects-the", 995001)
    assert first.author == "ExampleAuthor"
    assert first.snippet == "Risk models are only useful when their numbers change a decision . This article walks through the steps."
    assert res.items[1].title == "SAS Viya Migration: What’s Changed with Mappings"


def test_shipped_sas_communities_config_falls_back_to_the_sitemap(get):
    cfg = _shipped_communities()
    get(FakeResp(b"<html>Just a moment...</html>", status=403, content_type="text/html"),
        FakeResp((FIX / "sas_communities_library.xml").read_bytes()))
    res = run_fetcher(cfg, datetime(2026, 10, 1, tzinfo=timezone.utc))
    assert res.ok and res.fallback_used and res.primary_ok is False and len(res.items) == 30
