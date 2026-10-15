"""Offline tests for the legacy scraper adapter (digest.sources.legacy)."""

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from config import BLOG_TOPICS
from digest.sources import legacy
from digest.sources.base import FETCHERS, SourceConfig, run_fetcher
from scrapers import Article, blogs_scraper, communities_scraper, youtube_scraper

UTC = timezone.utc
FIXTURES = Path(__file__).parent / "fixtures" / "legacy"
FETCHER = legacy.LegacyScraperFetcher()


def src(scraper="sas_blogs", **extra):
    return SourceConfig(id="sas-blogs", name="SAS Blogs", type="scraper", scraper=scraper, **extra)


def art(url, date="October 13, 2026", title=" A title ", topics=("Cloud",), excerpt="x"):
    return Article(
        title=title, url=url, date=date, author="Jane", excerpt=excerpt,
        source="SAS Blogs", topics=list(topics),
    )


@pytest.fixture
def fake_blogs(monkeypatch):
    calls = []
    out: list[Article] = []

    def scrape_blogs(**kw):
        calls.append(kw)
        return list(out)

    monkeypatch.setattr(blogs_scraper, "scrape_blogs", scrape_blogs)
    return out, calls


def test_registered_under_scraper_type():
    assert isinstance(FETCHERS["scraper"], legacy.LegacyScraperFetcher)


def test_article_to_rawitem_mapping(fake_blogs):
    out, calls = fake_blogs
    out.append(
        art(
            "https://Blogs.SAS.com/content/sgf/2026/10/13/post/?utm_source=x#c",
            title="  Hello world \n",
            topics=("Cloud", "Analytics"),
            excerpt="untrusted " * 200,
        )
    )
    since = datetime(2026, 10, 12, 6, 0, tzinfo=UTC)

    res = FETCHER.fetch(src(), since)

    assert res.ok and res.source_id == "sas-blogs" and res.error is None
    (item,) = res.items
    assert item.url == "https://blogs.sas.com/content/sgf/2026/10/13/post"
    assert item.title == "Hello world"
    assert item.source_id == "sas-blogs"
    assert item.published_at == datetime(2026, 10, 13, 12, 0, tzinfo=UTC)
    assert item.author == "Jane"
    assert item.tags == ("Cloud", "Analytics")
    assert len(item.snippet) == 800  # truncated by RawItem


def test_since_filter_dedupe_and_unknown_dates(fake_blogs):
    out, _ = fake_blogs
    out.extend(
        [
            art("https://blogs.sas.com/content/a/", date="October 13, 2026"),
            art("https://blogs.sas.com/content/a?utm_medium=email", date="October 13, 2026"),  # dup
            art("https://blogs.sas.com/content/old/", date="October 10, 2026"),  # < since
            art("https://blogs.sas.com/content/nodate/", date="sometime"),  # kept, None
        ]
    )
    res = FETCHER.fetch(src(), datetime(2026, 10, 12, tzinfo=UTC))
    assert [(i.url, i.published_at) for i in res.items] == [
        ("https://blogs.sas.com/content/a", datetime(2026, 10, 13, 12, tzinfo=UTC)),
        ("https://blogs.sas.com/content/nodate", None),
    ]


def test_bad_url_skipped_with_warning(fake_blogs, caplog):
    out, _ = fake_blogs
    out.extend([art(""), art("https://blogs.sas.com/content/ok/")])
    with caplog.at_level(logging.WARNING, logger="digest.sources.legacy"):
        res = FETCHER.fetch(src(), datetime(2026, 10, 1, tzinfo=UTC))
    assert [i.url for i in res.items] == ["https://blogs.sas.com/content/ok"]
    assert "bad URL" in caplog.text


@pytest.mark.parametrize(
    "extra,expected",
    [
        ({}, BLOG_TOPICS),
        ({"blog_topics": {"cloud": "Cloud"}}, {"cloud": "Cloud"}),
        ({"blog_topics": ["cloud", "new-topic"]}, {"cloud": "Cloud", "new-topic": "New Topic"}),
    ],
)
def test_blogs_call_arguments(fake_blogs, extra, expected):
    _, calls = fake_blogs
    since = datetime(2026, 10, 12, tzinfo=UTC)
    FETCHER.fetch(src(**extra), since)
    assert calls == [{"since": since, "topics": expected, "strict": True, "report": {}}]


def test_communities_dispatch(monkeypatch):
    calls = []

    def scrape_communities(**kw):
        calls.append(kw)
        return [
            Article(title="T", url="https://communities.sas.com/t5/x/ta-p/1/", date="2 hours ago", author="a",
                    excerpt="", source="SAS Communities")
        ]

    monkeypatch.setattr(communities_scraper, "scrape_communities", scrape_communities)
    since = datetime.now(UTC) - timedelta(days=1)
    res = FETCHER.fetch(src("sas_communities"), since)
    assert calls == [{"since": since, "strict": True}]
    (item,) = res.items
    assert item.url == "https://communities.sas.com/t5/x/ta-p/1"
    assert since < item.published_at <= datetime.now(UTC)


def test_youtube_page_dispatch(monkeypatch):
    calls = []

    yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%B %d, %Y")

    def scrape(channel, lookback_days, strict=False):
        calls.append((channel, lookback_days, strict))
        return [
            Article(title="Video", url="https://youtu.be/abcdefghijk", date=yesterday,
                    author="SAS", excerpt="desc", source="SAS YouTube")
        ]

    monkeypatch.setattr(youtube_scraper, "_scrape_channel_videos", scrape)
    source = SourceConfig(
        id="yt-sas", name="SAS Software", type="scraper", scraper="youtube_page",
        url="https://www.youtube.com/@SASSoftware/videos",
    )
    since = datetime.now(UTC) - timedelta(days=2, hours=12)
    res = FETCHER.fetch(source, since)

    assert calls == [
        (
            {"name": "SAS Software", "url": "https://www.youtube.com/@SASSoftware/videos",
             "source": "SAS Software"},
            3,
            True,  # the digest path is strict: page failures must surface
        )
    ]
    assert [i.url for i in res.items] == ["https://www.youtube.com/watch?v=abcdefghijk"]


def test_youtube_page_failure_is_reported_as_failed_source(monkeypatch):
    import requests

    def boom(*a, **k):
        raise requests.ConnectionError("down")

    monkeypatch.setattr(youtube_scraper.requests, "get", boom)
    source = SourceConfig(
        id="yt-sas", name="SAS Software", type="scraper", scraper="youtube_page",
        url="https://www.youtube.com/@SASSoftware/videos",
    )
    res = run_fetcher(source, datetime.now(UTC) - timedelta(days=2))
    assert not res.ok and "channel page request failed" in res.error


def test_unknown_or_missing_scraper_raises():
    with pytest.raises(ValueError, match="unknown legacy scraper"):
        FETCHER.fetch(src("nope"), datetime(2026, 10, 1, tzinfo=UTC))
    bare = SourceConfig(id="x", name="X", type="scraper")
    with pytest.raises(ValueError):
        FETCHER.fetch(bare, datetime(2026, 10, 1, tzinfo=UTC))


def test_run_fetcher_reports_failures(monkeypatch):
    res = run_fetcher(src("nope"), datetime(2026, 10, 1, tzinfo=UTC))
    assert not res.ok and res.error.startswith("ValueError")

    def boom(**kw):
        raise RuntimeError("SAS Blogs: all 20 HTTP requests failed")

    monkeypatch.setattr(blogs_scraper, "scrape_blogs", boom)
    res = run_fetcher(src(), datetime(2026, 10, 1, tzinfo=UTC))
    assert not res.ok and "all 20 HTTP requests failed" in res.error


def test_end_to_end_with_fixture_page(monkeypatch):
    """Real scrape_blogs + parser over the saved page, requests.get patched."""
    html = (FIXTURES / "blogs_topic.html").read_text(encoding="utf-8")

    class Resp:
        text = html

        def raise_for_status(self):
            pass

    monkeypatch.setattr(blogs_scraper.requests, "get", lambda url, **kw: Resp())
    monkeypatch.setattr(blogs_scraper, "REQUEST_DELAY", 0)

    res = run_fetcher(
        src(blog_topics={"cloud": "Cloud"}), datetime(2026, 8, 10, tzinfo=UTC)
    )

    assert res.ok, res.error
    assert [(i.url, i.published_at, i.tags) for i in res.items] == [
        (
            "https://blogs.sas.com/content/sascom/2026/09/08/what-comes-after-the-ai-investment",
            datetime(2026, 9, 8, 12, tzinfo=UTC),
            ("Cloud",),
        ),
        (
            "https://blogs.sas.com/content/sgf/2026/08/13/python-your-way-6-ways-to-run-python-in-sas-viya",
            datetime(2026, 8, 13, 12, tzinfo=UTC),
            ("Cloud",),
        ),
    ]
    assert res.items[0].title == "What comes after the AI investment?"
    assert res.items[0].author == "Smriti Rao"


def test_no_warnings_when_report_clean(fake_blogs):
    out, _ = fake_blogs
    out.append(art("https://blogs.sas.com/content/a/"))
    res = FETCHER.fetch(src(), datetime(2026, 10, 1, tzinfo=UTC))
    assert res.ok and res.warnings == []


def test_report_becomes_warnings(monkeypatch):
    def scrape_blogs(*, report, **kw):
        report.update(
            requests_made=40,
            requests_failed=7,
            failed_urls=[f"https://blogs.sas.com/content/topic/t{n}/" for n in range(5)],
            empty_first_pages=["cloud", "iot"],
        )
        return [art("https://blogs.sas.com/content/a/")]

    monkeypatch.setattr(blogs_scraper, "scrape_blogs", scrape_blogs)
    res = run_fetcher(src(), datetime(2026, 10, 1, tzinfo=UTC))
    assert res.ok and len(res.items) == 1
    assert res.warnings == [
        "7 of 40 requests failed: "
        + ", ".join(f"https://blogs.sas.com/content/topic/t{n}/" for n in range(5))
        + ", …",
        "0 articles parsed on page 1 of topic(s): cloud, iot",
    ]


def test_partial_failure_end_to_end_gives_warning(monkeypatch):
    html = (FIXTURES / "blogs_topic.html").read_text(encoding="utf-8")

    class Resp:
        text = html

        def raise_for_status(self):
            pass

    def get(url, **kw):
        if "/analytics/" in url:
            raise blogs_scraper.requests.ConnectionError("down")
        return Resp()

    monkeypatch.setattr(blogs_scraper.requests, "get", get)
    monkeypatch.setattr(blogs_scraper, "REQUEST_DELAY", 0)
    res = run_fetcher(
        src(blog_topics={"cloud": "Cloud", "analytics": "Analytics"}), datetime(2026, 8, 10, tzinfo=UTC)
    )
    assert res.ok and len(res.items) == 2
    assert res.warnings == [
        "1 of 2 requests failed: https://blogs.sas.com/content/topic/analytics/"
    ]


def test_youtube_page_and_rss_share_canonical_url(monkeypatch):
    """A video seen via the page scraper must dedupe against the same video from the RSS feed."""
    from digest.sources.rss import parse_feed

    vid = "lH0SV5k5Cc0"
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:yt="http://www.youtube.com/xml/schemas/2015">
 <entry><id>yt:video:{vid}</id><yt:videoId>{vid}</yt:videoId><title>E105</title>
  <link rel="alternate" href="https://www.youtube.com/watch?v={vid}"/>
  <published>2026-10-15T08:00:00+00:00</published><updated>2026-10-15T09:00:00+00:00</updated></entry>
</feed>""".encode()
    (rss_item,) = parse_feed(feed, SourceConfig(id="yt-x", name="X", type="rss"), datetime(2026, 10, 1, tzinfo=UTC))

    page_url = f"https://www.youtube.com/watch?v={vid}"
    page_src = SourceConfig(
        id="yt-x", name="X", type="scraper", scraper="youtube_page", url="https://www.youtube.com/@X/videos"
    )
    today = datetime.now(UTC).strftime("%B %d, %Y")
    for variant in (page_url, page_url + "&feature=youtu.be", f"https://youtu.be/{vid}"):
        monkeypatch.setattr(
            youtube_scraper, "_scrape_channel_videos",
            lambda channel, lb, strict=False, v=variant: [art(v, date=today)],
        )
        (page_item,) = FETCHER.fetch(page_src, datetime.now(UTC) - timedelta(days=2)).items
        assert page_item.url == rss_item.url == page_url
