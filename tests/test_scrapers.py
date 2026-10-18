"""Offline tests for the legacy scrapers (no network, no Playwright)."""

import sys
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests

from scrapers import blogs_scraper, communities_scraper, youtube_scraper

FIXTURES = Path(__file__).parent / "fixtures" / "legacy"
BLOGS_HTML = (FIXTURES / "blogs_topic.html").read_text(encoding="utf-8")
COMMUNITIES_HTML = (FIXTURES / "communities_page.html").read_text(encoding="utf-8")
FIXTURE_DATES = ("September 8, 2026", "August 13, 2026", "August 7, 2026")
UTC = timezone.utc


def blogs_page(*dates: str) -> str:
    """The fixture topic page with its three visible post dates replaced."""
    html = BLOGS_HTML
    for old, new in zip(FIXTURE_DATES, dates):
        html = html.replace(f">{old}<", f">{new}<")
    return html


class FakeResponse:
    def __init__(self, text="", status=200):
        self.text = text
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")


@pytest.fixture
def fake_get(monkeypatch):
    """Route blogs_scraper's requests.get to a dict of url -> FakeResponse | Exception."""
    routes: dict = {}
    calls: list[str] = []

    def get(url, headers=None, timeout=None):
        calls.append(url)
        resp = routes.get(url, FakeResponse(status=404))
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr(blogs_scraper.requests, "get", get)
    monkeypatch.setattr(blogs_scraper, "REQUEST_DELAY", 0)
    return routes, calls


def topic_url(slug, page=1):
    if page == 1:
        return f"https://blogs.sas.com/content/topic/{slug}/"
    return f"https://blogs.sas.com/content/topic/{slug}/page/{page}/"


# ---------------------------------------------------------------- blogs


def test_blogs_fixture_parses():
    arts = blogs_scraper._parse_blog_page(BLOGS_HTML, "Cloud")
    assert [a.date for a in arts] == list(FIXTURE_DATES)
    assert arts[0].title == "What comes after the AI investment?"
    assert arts[0].author == "Smriti Rao"
    assert arts[0].url.startswith("https://blogs.sas.com/content/sascom/2026/09/08/")


def test_blogs_since_filters_and_stops_paginating(fake_get):
    routes, calls = fake_get
    routes[topic_url("cloud")] = FakeResponse(BLOGS_HTML)
    routes[topic_url("cloud", 2)] = FakeResponse(BLOGS_HTML)

    since = datetime(2026, 8, 13, 18, 0, tzinfo=UTC)  # date-level comparison: Aug 13 kept
    arts = blogs_scraper.scrape_blogs(since=since, topics={"cloud": "Cloud"})

    assert [a.date for a in arts] == ["September 8, 2026", "August 13, 2026"]
    assert calls == [topic_url("cloud")]  # page 1 had an older post -> no page 2


def test_blogs_paginates_while_all_posts_are_recent(fake_get):
    routes, calls = fake_get
    routes[topic_url("cloud")] = FakeResponse(
        blogs_page("October 13, 2026", "October 12, 2026", "October 11, 2026")
    )
    routes[topic_url("cloud", 2)] = FakeResponse(BLOGS_HTML)  # Sep/Aug -> older
    since = datetime(2026, 10, 1, tzinfo=UTC)

    arts = blogs_scraper.scrape_blogs(since=since, topics={"cloud": "Cloud"})

    assert len(arts) == 3  # page 2 posts share URLs with page 1 -> deduped / too old
    assert calls == [topic_url("cloud"), topic_url("cloud", 2)]


def test_blogs_max_pages_respected(fake_get):
    routes, calls = fake_get
    recent = blogs_page("October 13, 2026", "October 13, 2026", "October 13, 2026")
    for p in (1, 2, 3):
        routes[topic_url("cloud", p)] = FakeResponse(recent)
    blogs_scraper.scrape_blogs(
        since=datetime(2026, 10, 1, tzinfo=UTC), topics={"cloud": "Cloud"}, max_pages=2
    )
    assert calls == [topic_url("cloud"), topic_url("cloud", 2)]


def test_blogs_default_keeps_only_yesterday(fake_get, monkeypatch):
    routes, calls = fake_get
    routes[topic_url("cloud")] = FakeResponse(BLOGS_HTML)
    monkeypatch.setattr(blogs_scraper, "_get_yesterday_date", lambda: datetime(2026, 8, 13, 9))

    arts = blogs_scraper.scrape_blogs(topics={"cloud": "Cloud"})

    assert [a.date for a in arts] == ["August 13, 2026"]  # Sep 8 is newer than yesterday
    assert calls == [topic_url("cloud")]


def test_blogs_default_topics_is_config(fake_get):
    routes, calls = fake_get
    blogs_scraper.scrape_blogs()  # every URL 404s
    assert len(calls) == len(blogs_scraper.BLOG_TOPICS)


def test_blogs_dedupes_across_topics(fake_get):
    routes, _ = fake_get
    routes[topic_url("cloud")] = FakeResponse(BLOGS_HTML)
    routes[topic_url("analytics")] = FakeResponse(BLOGS_HTML)
    arts = blogs_scraper.scrape_blogs(
        since=datetime(2026, 1, 1, tzinfo=UTC), topics={"cloud": "Cloud", "analytics": "Analytics"}
    )
    assert len(arts) == 3


@pytest.mark.parametrize(
    "failure", [requests.ConnectionError("down"), FakeResponse(status=503)]
)
def test_blogs_strict_raises_when_every_request_fails(fake_get, failure):
    routes, _ = fake_get
    for slug in ("cloud", "analytics"):
        routes[topic_url(slug)] = failure
    topics = {"cloud": "Cloud", "analytics": "Analytics"}

    assert blogs_scraper.scrape_blogs(since=datetime(2026, 1, 1, tzinfo=UTC), topics=topics) == []
    with pytest.raises(RuntimeError, match="all 2 HTTP requests failed"):
        blogs_scraper.scrape_blogs(since=datetime(2026, 1, 1, tzinfo=UTC), topics=topics, strict=True)


def test_blogs_strict_ok_on_partial_failure(fake_get):
    """Partial failure does not raise; the report says what went wrong."""
    routes, _ = fake_get
    routes[topic_url("cloud")] = FakeResponse(BLOGS_HTML)
    routes[topic_url("analytics")] = requests.ConnectionError("down")
    report: dict = {}
    arts = blogs_scraper.scrape_blogs(
        since=datetime(2026, 9, 1, tzinfo=UTC),
        topics={"cloud": "Cloud", "analytics": "Analytics"},
        strict=True,
        report=report,
    )
    assert [a.date for a in arts] == ["September 8, 2026"]
    assert report == {
        "requests_made": 2,
        "requests_failed": 1,
        "failed_urls": [topic_url("analytics")],
        "empty_first_pages": [],
    }


def test_blogs_report_empty_first_pages_and_url_cap(fake_get):
    routes, _ = fake_get
    routes[topic_url("cloud")] = FakeResponse("<html><body>redesigned page</body></html>")
    routes[topic_url("iot")] = FakeResponse("<html><body></body></html>")
    routes[topic_url("analytics")] = FakeResponse(BLOGS_HTML)
    topics = {s: s.title() for s in ("cloud", "iot", "analytics", "f1", "f2", "f3", "f4", "f5", "f6")}
    report: dict = {}
    blogs_scraper.scrape_blogs(since=datetime(2026, 9, 1, tzinfo=UTC), topics=topics, report=report)
    assert report["requests_made"] == 9
    assert report["requests_failed"] == 6  # f1..f6 hit the default 404
    assert report["failed_urls"] == [topic_url(f"f{n}") for n in range(1, 6)]
    assert report["empty_first_pages"] == ["cloud", "iot"]


def test_blogs_report_filled_before_strict_raise(fake_get):
    report: dict = {}
    with pytest.raises(RuntimeError):
        blogs_scraper.scrape_blogs(topics={"cloud": "Cloud"}, strict=True, report=report)
    assert report["requests_failed"] == report["requests_made"] == 1


# ---------------------------------------------------------- communities


def test_is_too_old_absolute_date_fixed():
    # Used to call datetime(12, 15, 2025) -> ValueError -> never "too old".
    assert communities_scraper._is_too_old("12-15-2025") is True
    assert communities_scraper._is_too_old("‎12-15-2025") is True
    today = datetime.now().strftime("%m-%d-%Y")
    assert communities_scraper._is_too_old(today) is False


def test_is_too_old_default_relative_unchanged():
    assert communities_scraper._is_too_old("3 weeks ago") is True
    assert communities_scraper._is_too_old("5 days ago") is True
    assert communities_scraper._is_too_old("2 days ago") is False
    assert communities_scraper._is_too_old("yesterday") is False


def test_recency_with_since():
    since = datetime.now(UTC) - timedelta(days=3)
    assert communities_scraper._is_recent_date("2 days ago", since) is True
    assert communities_scraper._is_too_old("2 days ago", since) is False
    assert communities_scraper._is_recent_date("5 days ago", since) is False
    assert communities_scraper._is_too_old("5 days ago", since) is True
    assert communities_scraper._is_too_old("12-15-2025", since) is True
    # Matched but unparseable (month 13): kept, like undated RSS items, and never too old
    assert communities_scraper._is_recent_date("13-45-2025", since) is True
    assert communities_scraper._is_too_old("13-45-2025", since) is False
    assert communities_scraper._is_recent_date("sometime", since) is True
    assert communities_scraper._is_too_old("sometime", since) is False
    # Without since, "2 days ago" is not in the default ~36h window
    assert communities_scraper._is_recent_date("2 days ago") is False


def install_fake_playwright(monkeypatch, pages: dict, fail=False, title="SAS Support Communities"):
    visited = _Visited()
    contexts: list[dict] = []

    class Page:
        def goto(self, url, wait_until=None, timeout=None):
            visited.append(url)
            if fail:
                raise TimeoutError("navigation timeout")
            return types.SimpleNamespace(status=200)

        @property
        def url(self):
            return visited[-1]

        def title(self):
            return title

        def evaluate(self, script):
            return {"timezone": "UTC", "locale": "en-US"}

        def wait_for_timeout(self, ms):
            pass

        def query_selector(self, selector):
            return None

        def content(self):
            return pages.get(visited[-1], "<html><body></body></html>")

    class Browser:
        def new_context(self, **kw):
            contexts.append(kw)
            return types.SimpleNamespace(new_page=Page)

        def close(self):
            pass

    @contextmanager
    def sync_playwright():
        yield types.SimpleNamespace(
            chromium=types.SimpleNamespace(launch=lambda headless=True: Browser())
        )

    mod = types.ModuleType("playwright.sync_api")
    mod.sync_playwright = sync_playwright
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", mod)
    visited.contexts = contexts
    return visited


class _Visited(list):
    """Visited URLs, plus ``contexts``: the kwargs of each browser.new_context call."""

    contexts: list


BASE = "https://communities.sas.com/t5/SAS-Communities-Library/tkb-p/library"


@pytest.mark.parametrize("since", [None, "2d"])
def test_communities_scrape_filters_and_stops(monkeypatch, since):
    visited = install_fake_playwright(monkeypatch, {BASE: COMMUNITIES_HTML})
    since_dt = datetime.now(UTC) - timedelta(days=2) if since else None

    arts = communities_scraper.scrape_communities(since=since_dt)

    assert [a.title for a in arts] == [
        "Agentic AI workflows with SAS Viya",
        "Deploying models to Azure from Model Manager",
    ]
    assert arts[0].url == f"https://communities.sas.com/t5/SAS-Communities-Library/Agentic-AI-workflows-with-SAS-Viya/ta-p/950001"
    assert arts[0].author == "alice_sas"
    assert arts[0].topics == ["SAS Viya", "AI Agents"]
    assert arts[1].date == "yesterday"
    assert visited == [BASE]  # old posts on page 1 -> stop


def test_communities_paginates_when_page_all_recent(monkeypatch):
    recent_only = COMMUNITIES_HTML.split('<div class="lia-row">')
    page1 = '<div class="lia-row">'.join(recent_only[:3]) + "</div></body></html>"
    visited = install_fake_playwright(monkeypatch, {BASE: page1, f"{BASE}/page/2": COMMUNITIES_HTML})
    arts = communities_scraper.scrape_communities(
        since=datetime.now(UTC) - timedelta(days=2), max_pages=3
    )
    assert visited == [BASE, f"{BASE}/page/2"]
    assert len(arts) == 2  # page 2 repeats the same URLs


COMMUNITIES_RENDERED = (FIXTURES / "communities_page_rendered.html").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "since, titles",
    [
        (
            datetime(2026, 10, 11, tzinfo=UTC),
            [
                "CAS State Transfer considerations",
                # visible "Latest post on 05-01-2026" (a comment date) must not win
                "Request Federated Single Sign-On for SAS Customer Intelligence 360",
            ],
        ),
        (
            datetime(2026, 10, 1, tzinfo=UTC),
            [
                "CAS State Transfer considerations",
                "Request Federated Single Sign-On for SAS Customer Intelligence 360",
                "Validating Large Datasets in SAS Viya: PROC SQL vs. Visual Analytics",
                "Configuring a CTR Template",
            ],
        ),
    ],
)
def test_communities_weekday_dates_use_title_attribute(monkeypatch, since, titles):
    """Oct 2026 layout: visible text is "Monday"/"a week ago"; the date is in span[title]."""
    install_fake_playwright(monkeypatch, {BASE: COMMUNITIES_RENDERED})
    arts = communities_scraper.scrape_communities(since=since, max_pages=1)
    assert [a.title for a in arts] == titles  # the undated sidebar row is skipped
    first = arts[0]
    assert first.date == "10-12-2026"
    assert first.author == "EdoardoRiva"
    assert first.topics == ["Administration and Deployment", "SAS Viya"]
    assert first.url.endswith("/CAS-State-Transfer-considerations/ta-p/994788")


def test_communities_strict_when_all_loads_fail(monkeypatch):
    install_fake_playwright(monkeypatch, {}, fail=True)
    assert communities_scraper.scrape_communities() == []
    with pytest.raises(RuntimeError, match="page loads failed"):
        communities_scraper.scrape_communities(strict=True)


def test_communities_strict_when_playwright_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    assert communities_scraper.scrape_communities() == []
    with pytest.raises(RuntimeError, match="Playwright is not installed"):
        communities_scraper.scrape_communities(strict=True)


def test_communities_browser_context_has_fixed_timezone_and_locale(monkeypatch):
    visited = install_fake_playwright(monkeypatch, {BASE: COMMUNITIES_RENDERED})
    communities_scraper.scrape_communities(since=datetime(2026, 10, 1, tzinfo=UTC), max_pages=1)
    (ctx,) = visited.contexts
    assert ctx["timezone_id"] == "UTC" and ctx["locale"] == "en-US"


BOT_PAGE = "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>"


def test_communities_strict_raises_when_page_has_no_article_links(monkeypatch):
    install_fake_playwright(monkeypatch, {BASE: BOT_PAGE}, title="Just a moment...")
    assert communities_scraper.scrape_communities(since=datetime(2026, 10, 1, tzinfo=UTC)) == []  # legacy: silent
    with pytest.raises(RuntimeError, match=r"page loaded but no articles found .*title='Just a moment\.\.\.'"):
        communities_scraper.scrape_communities(since=datetime(2026, 10, 1, tzinfo=UTC), strict=True)


def test_communities_strict_raises_when_no_article_is_dated(monkeypatch):
    import re as _re

    # The Oct 2026 layout with the date spans removed / reworded: links exist, no date parses.
    undated = _re.sub(r'<span class="local-friendly-date"[^>]*>.*?</span>', "<span>sometime</span>",
                      COMMUNITIES_RENDERED, flags=_re.S)
    undated = _re.sub(r"\d{1,2}-\d{1,2}-\d{4}", "soon", undated)
    install_fake_playwright(monkeypatch, {BASE: undated})
    assert communities_scraper.scrape_communities(since=datetime(2026, 10, 1, tzinfo=UTC)) == []
    with pytest.raises(RuntimeError, match=r"article links but no dated articles .*title='SAS Support Communities'"):
        communities_scraper.scrape_communities(since=datetime(2026, 10, 1, tzinfo=UTC), strict=True)


def test_communities_strict_dated_but_out_of_window_is_ok(monkeypatch):
    visited = install_fake_playwright(monkeypatch, {BASE: COMMUNITIES_RENDERED})
    # every post in the fixture is from Oct 2026; a window starting in November is a quiet day
    arts = communities_scraper.scrape_communities(since=datetime(2026, 11, 1, tzinfo=UTC), strict=True)
    assert arts == [] and visited == [BASE]


def test_communities_strict_ok_page_still_returns_articles(monkeypatch):
    install_fake_playwright(monkeypatch, {BASE: COMMUNITIES_RENDERED})
    arts = communities_scraper.scrape_communities(since=datetime(2026, 10, 11, tzinfo=UTC), strict=True)
    assert len(arts) == 2


# --------------------------------------------------------------- debug capture


def test_communities_debug_capture_only_when_env_set(monkeypatch, tmp_path):
    import json

    debug = tmp_path / "debug"
    install_fake_playwright(monkeypatch, {BASE: COMMUNITIES_RENDERED})
    communities_scraper.scrape_communities(since=datetime(2026, 10, 1, tzinfo=UTC), max_pages=1, strict=True)
    assert not debug.exists()

    monkeypatch.setenv("DIGEST_DEBUG_DIR", str(debug))
    communities_scraper.scrape_communities(since=datetime(2026, 10, 1, tzinfo=UTC), max_pages=1, strict=True)
    assert sorted(p.name for p in debug.iterdir()) == ["communities_meta.json", "communities_p1.html"]
    assert (debug / "communities_p1.html").read_text(encoding="utf-8") == COMMUNITIES_RENDERED
    meta = json.loads((debug / "communities_meta.json").read_text(encoding="utf-8"))
    (pg,) = meta["pages"]
    assert pg["final_url"] == BASE and pg["title"] == "SAS Support Communities" and pg["http_status"] == 200
    assert pg["ta_p_links"] > 0 and pg["dated_links"] > 0
    assert pg["date_spans"][0]["title"].strip("\u200e") == "10-12-2026 04:01 PM"
    assert len(pg["date_spans"]) <= 5 and pg["matched_dates"][0] == "10-12-2026"
    assert meta["browser"] == {"timezone": "UTC", "locale": "en-US"}
    assert meta["context"] == {"timezone_id": "UTC", "locale": "en-US"}


def test_communities_debug_capture_written_before_strict_raise(monkeypatch, tmp_path):
    import json

    monkeypatch.setenv("DIGEST_DEBUG_DIR", str(tmp_path))
    install_fake_playwright(monkeypatch, {BASE: BOT_PAGE}, title="Just a moment...")
    with pytest.raises(RuntimeError, match="no articles found"):
        communities_scraper.scrape_communities(strict=True)
    assert (tmp_path / "communities_p1.html").read_text(encoding="utf-8") == BOT_PAGE
    meta = json.loads((tmp_path / "communities_meta.json").read_text(encoding="utf-8"))
    assert meta["pages"][0]["ta_p_links"] == 0 and meta["pages"][0]["title"] == "Just a moment..."


def test_save_debug_never_raises(monkeypatch, tmp_path):
    import scrapers

    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("DIGEST_DEBUG_DIR", str(blocker / "sub"))  # parent is a file: mkdir fails
    scrapers.save_debug("x.html", "content")  # logged, not raised
    monkeypatch.setenv("DIGEST_DEBUG_DIR", "  ")
    assert scrapers.debug_dir() is None
    monkeypatch.setenv("DIGEST_DEBUG_DIR", str(tmp_path / "d"))
    scrapers.save_debug("../../escape.html", "c")
    assert [p.name for p in (tmp_path / "d").iterdir()] == ["_.._escape.html"]


# --------------------------------------------------------------- youtube


@pytest.mark.parametrize(
    "text,days",
    [
        ("1 month ago", 30),
        ("3 months ago", 90),
        ("1 year ago", 365),
        ("2 years ago", 730),
        ("Streamed 3 days ago", 3),
        ("2 weeks ago", 14),
        ("5 hours ago", 0),
        ("yesterday", 1),
        ("לפני יומיים", 2),
        ("", None),
        ("garbage", None),
    ],
)
def test_youtube_relative_days(text, days):
    assert youtube_scraper._parse_relative_days(text) == days


YT_LOCKUP_HTML = (FIXTURES / "youtube_channel_lockup.html").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "text,days",
    [("21h ago", 0), ("1d ago", 1), ("6d ago", 6), ("2w ago", 14), ("1mo ago", 30), ("2y ago", 730), ("5m ago", 0)],
)
def test_youtube_relative_days_abbreviated(text, days):
    assert youtube_scraper._parse_relative_days(text) == days


def test_youtube_lockup_layout_parsed():
    videos = youtube_scraper._extract_videos_from_channel_html(YT_LOCKUP_HTML)
    assert [v["video_id"] for v in videos] == ["lH0SV5k5Cc0", "E64EGYVBSK0", "rh2bilZUNWg", "5pcUUIXmpmg"]
    assert videos[0]["title"] == "E105 | Practicing Judgment with Colin Levy | Pondering AI"
    assert [v["published_text"] for v in videos] == ["21 hours ago", "1 day ago", "6 days ago", "1 month ago"]
    assert [youtube_scraper._parse_relative_days(v["published_text"]) for v in videos] == [0, 1, 6, 30]


@pytest.fixture
def yt_get(monkeypatch):
    routes: dict = {}
    calls: list[str] = []

    def get(url, headers=None, timeout=None):
        calls.append(url)
        resp = routes.get(url, FakeResponse(status=404))
        if isinstance(resp, Exception):
            raise resp
        return resp

    monkeypatch.setattr(youtube_scraper.requests, "get", get)
    monkeypatch.setattr(youtube_scraper, "REQUEST_DELAY", 0)
    return routes, calls


CHANNEL = {"name": "SAS Software", "url": "https://www.youtube.com/@SASSoftware/videos", "source": "SAS Software"}


def _video_page(title="T", author="SAS"):
    import json

    pr = {"videoDetails": {"title": title, "author": author, "shortDescription": "desc"},
          "microformat": {"playerMicroformatRenderer": {"uploadDate": "2026-10-14"}}}
    return FakeResponse(f"<script>var ytInitialPlayerResponse = {json.dumps(pr)};</script>")


def test_youtube_scrape_lockup_fixture_window(yt_get):
    routes, calls = yt_get
    routes[CHANNEL["url"]] = FakeResponse(YT_LOCKUP_HTML)
    routes["https://www.youtube.com/watch?v=lH0SV5k5Cc0"] = _video_page("E105")
    routes["https://www.youtube.com/watch?v=E64EGYVBSK0"] = _video_page("Nevada")
    arts = youtube_scraper._scrape_channel_videos(CHANNEL, 2, strict=True)
    assert [a.url for a in arts] == [
        "https://www.youtube.com/watch?v=lH0SV5k5Cc0",
        "https://www.youtube.com/watch?v=E64EGYVBSK0",
    ]
    assert len(calls) == 3  # channel page + the two in-window videos only


def test_youtube_strict_raises_on_page_failure(yt_get):
    routes, _ = yt_get
    # not strict: silent, legacy behaviour
    assert youtube_scraper._scrape_channel_videos(CHANNEL, 2) == []
    with pytest.raises(RuntimeError, match="channel page request failed"):
        youtube_scraper._scrape_channel_videos(CHANNEL, 2, strict=True)
    routes[CHANNEL["url"]] = requests.ConnectionError("down")
    assert youtube_scraper._scrape_channel_videos(CHANNEL, 2) == []
    with pytest.raises(RuntimeError, match="channel page request failed"):
        youtube_scraper._scrape_channel_videos(CHANNEL, 2, strict=True)


@pytest.mark.parametrize(
    "body", ["<html>consent wall</html>", "<script>var ytInitialData = {broken;</script>"]
)
def test_youtube_strict_raises_without_parseable_initial_data(yt_get, body):
    routes, _ = yt_get
    routes[CHANNEL["url"]] = FakeResponse(body)
    assert youtube_scraper._scrape_channel_videos(CHANNEL, 2) == []
    with pytest.raises(RuntimeError, match="ytInitialData"):
        youtube_scraper._scrape_channel_videos(CHANNEL, 2, strict=True)


def test_youtube_strict_raises_when_page_has_no_videos(yt_get):
    routes, _ = yt_get
    routes[CHANNEL["url"]] = FakeResponse("<script>var ytInitialData = {\"contents\": {}};</script>")
    assert youtube_scraper._scrape_channel_videos(CHANNEL, 2) == []
    with pytest.raises(RuntimeError, match="no videos found"):
        youtube_scraper._scrape_channel_videos(CHANNEL, 2, strict=True)


def test_youtube_strict_zero_videos_in_window_is_ok(yt_get):
    routes, calls = yt_get
    # only older videos in the fixture once the window is a day shorter than the newest... use lookback 0
    html = YT_LOCKUP_HTML.replace("21h ago", "3w ago").replace("21 hours ago", "3 weeks ago") \
        .replace("1d ago", "3w ago").replace("1 day ago", "3 weeks ago") \
        .replace("6d ago", "3w ago").replace("6 days ago", "3 weeks ago")
    routes[CHANNEL["url"]] = FakeResponse(html)
    assert youtube_scraper._scrape_channel_videos(CHANNEL, 2, strict=True) == []
    assert len(calls) == 1


def test_youtube_strict_keeps_video_whose_page_failed(yt_get):
    routes, _ = yt_get
    routes[CHANNEL["url"]] = FakeResponse(YT_LOCKUP_HTML)  # video pages 404
    assert youtube_scraper._scrape_channel_videos(CHANNEL, 0) == []  # legacy: dropped silently
    (art,) = youtube_scraper._scrape_channel_videos(CHANNEL, 0, strict=True)
    assert art.url == "https://www.youtube.com/watch?v=lH0SV5k5Cc0"
    assert art.title.startswith("E105") and art.author == "SAS Software"


def test_youtube_debug_capture_only_when_env_set(yt_get, monkeypatch, tmp_path):
    routes, _ = yt_get
    routes[CHANNEL["url"]] = FakeResponse(YT_LOCKUP_HTML)
    youtube_scraper._scrape_channel_videos(CHANNEL, 0, strict=True)
    assert list(tmp_path.iterdir()) == []

    monkeypatch.setenv("DIGEST_DEBUG_DIR", str(tmp_path / "dbg"))
    youtube_scraper._scrape_channel_videos(CHANNEL, 0, strict=True)
    assert [p.name for p in (tmp_path / "dbg").iterdir()] == ["youtube_SASSoftware.html"]
    assert (tmp_path / "dbg" / "youtube_SASSoftware.html").read_text(encoding="utf-8") == YT_LOCKUP_HTML


def test_youtube_debug_capture_keeps_error_page(yt_get, monkeypatch, tmp_path):
    monkeypatch.setenv("DIGEST_DEBUG_DIR", str(tmp_path))
    routes, _ = yt_get
    routes[CHANNEL["url"]] = FakeResponse("<html>consent wall</html>", status=403)
    with pytest.raises(RuntimeError, match="channel page request failed"):
        youtube_scraper._scrape_channel_videos(CHANNEL, 2, strict=True)
    assert (tmp_path / "youtube_SASSoftware.html").read_text(encoding="utf-8") == "<html>consent wall</html>"


@pytest.mark.parametrize("url, handle", [
    ("https://www.youtube.com/@DavidWeik/videos", "DavidWeik"),
    ("https://www.youtube.com/channel/UCnWSs3FDzdvJF8G4HuiteAw/videos", "UCnWSs3FDzdvJF8G4HuiteAw"),
    ("https://example.com/x", "Fallback"),
])
def test_youtube_channel_handle(url, handle):
    assert youtube_scraper._channel_handle(url, "Fallback") == handle
