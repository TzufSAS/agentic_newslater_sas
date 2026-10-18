"""
Scraper for SAS Communities Library (communities.sas.com).

Uses Playwright (headless Chromium) because the site uses deferred rendering
(returns HTTP 202 to standard requests) and requires JavaScript.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from bs4 import BeautifulSoup

from digest.dates import parse_legacy_date
from scrapers import Article, debug_dir, save_debug

logger = logging.getLogger(__name__)

# Fixed browser time zone and locale, so the rendered page is the same on a laptop in Israel and
# on a UTC GitHub runner. (Checked Oct 2026: the span.local-friendly-date title is rendered by the
# server as "MM-DD-YYYY hh:mm AM/PM" regardless of either; this only makes it deterministic.)
BROWSER_TIMEZONE = "UTC"
BROWSER_LOCALE = "en-US"


def _safe(fn, default=None):
    """Call ``fn()``; return ``default`` if it raises (for page metadata that is nice to have)."""
    try:
        return fn()
    except Exception:  # noqa: BLE001
        return default


def _parse_date(date_text: str) -> Optional[datetime]:
    return parse_legacy_date(date_text, datetime.now(timezone.utc))


def _is_recent_date(date_text: str, since: Optional[datetime] = None) -> bool:
    """
    Check if a relative date string like 'yesterday', '2 hours ago'
    falls within the last ~36 hours (generous window), or is >= ``since``.
    """
    if since is not None:
        dt = _parse_date(date_text)
        # A date that matched the pattern but can't be parsed is kept (published_at
        # unknown), like the RSS fetcher and the adapter keep undated items.
        return dt is None or dt >= since

    date_text = date_text.strip().lower()

    if any(kw in date_text for kw in ["yesterday", "just now", "a moment ago"]):
        return True
    if any(kw in date_text for kw in ["hour", "minute", "second"]):
        return True

    # "1 day ago"
    days_match = re.search(r"(\d+)\s*day", date_text)
    if days_match and int(days_match.group(1)) <= 1:
        return True

    return False


def _is_too_old(date_text: str, since: Optional[datetime] = None) -> bool:
    """Check if content is definitely older than 2 days (or than ``since``).

    Behavior change vs. the original scraper: it built the absolute date as
    datetime(month, day, year), which always raised ValueError, so absolute dates
    like "12-15-2025" were never "too old" and pagination never stopped on them.
    Now they are parsed as MM-DD-YYYY and an old absolute date stops pagination as
    intended. In ``since`` mode an unparseable date is never "too old".
    """
    if since is not None:
        dt = _parse_date(date_text)
        return dt is not None and dt < since

    date_text = date_text.strip().lower()

    # "X weeks/months/years ago"
    if any(kw in date_text for kw in ["week", "month", "year"]):
        return True

    # "X days ago" where X > 2
    days_match = re.search(r"(\d+)\s*day", date_text)
    if days_match and int(days_match.group(1)) > 2:
        return True

    # Absolute date like "12-15-2025"
    abs_match = re.search(r"(\d{1,2})-(\d{1,2})-(\d{4})", date_text)
    if abs_match:
        try:
            # MM-DD-YYYY -> datetime(year, month, day)
            dt = datetime(
                int(abs_match.group(3)),
                int(abs_match.group(1)),
                int(abs_match.group(2)),
            )
            if dt.date() < (datetime.now() - timedelta(days=2)).date():
                return True
        except ValueError:
            pass

    return False


def scrape_communities(
    since: Optional[datetime] = None,
    max_pages: int = 3,
    strict: bool = False,
) -> List[Article]:
    """
    Scrape SAS Communities Library for articles from the last 24 hours
    (or published at/after ``since``, a tz-aware datetime, when given).
    Uses Playwright headless browser because the site requires JS rendering.
    With ``strict=True``, raises if Playwright is missing, the browser fails,
    or every page load failed, and also when page 1 loads but has no article links (layout
    change, bot challenge or consent page) or has article links none of which carries a
    parseable date: such a page must not pass for "nothing new". Zero articles inside the
    window while dated articles exist is fine (a quiet day).

    With $DIGEST_DEBUG_DIR set, each rendered page is saved there as communities_p{n}.html,
    plus communities_meta.json (URL, title, HTTP status, link count, first dates, browser
    time zone and locale).
    """
    logger.info("Starting SAS Communities scraping with Playwright...")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.error(
            "Playwright not installed. Install with: "
            "pip install playwright && python -m playwright install chromium"
        )
        if strict:
            raise RuntimeError("SAS Communities: Playwright is not installed")
        return []

    articles: List[Article] = []
    seen_urls: set = set()
    pages_attempted = 0
    pages_failed = 0

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 720},
                timezone_id=BROWSER_TIMEZONE,
                locale=BROWSER_LOCALE,
            )
            page = context.new_page()
            debug = debug_dir() is not None
            debug_meta: dict = {"pages": []}

            base_url = "https://communities.sas.com/t5/SAS-Communities-Library/tkb-p/library"

            for page_num in range(1, max_pages + 1):
                url = base_url if page_num == 1 else f"{base_url}/page/{page_num}"
                logger.info(f"  Loading page {page_num}: {url}")

                pages_attempted += 1
                http_status = None
                try:
                    response = page.goto(url, wait_until="load", timeout=45000)
                    http_status = _safe(lambda: response.status) if response is not None else None
                    # Wait for JS to render the article list
                    page.wait_for_timeout(8000)
                except Exception as e:
                    pages_failed += 1
                    logger.warning(f"  Failed to load page {page_num}: {e}")
                    break

                # Try to close cookie banner if present
                try:
                    for selector in [
                        "button:has-text('Accept')",
                        "button:has-text('accept')",
                        "#onetrust-accept-btn-handler",
                    ]:
                        btn = page.query_selector(selector)
                        if btn:
                            btn.click()
                            page.wait_for_timeout(500)
                            break
                except Exception:
                    pass

                # Parse the rendered HTML
                content = page.content()
                soup = BeautifulSoup(content, "html.parser")

                # Find all article links (they contain /ta-p/NNNN)
                article_links = soup.find_all("a", href=re.compile(r"/ta-p/\d+"))

                found_old = False
                page_article_count = 0
                dated_links = 0  # article links whose date string parses
                matched_dates: List[str] = []

                for link in article_links:
                    try:
                        title = link.get_text(strip=True)
                        href = link.get("href", "")

                        # Skip short titles (navigation links, "Read more", etc.)
                        if not title or len(title) < 10:
                            continue

                        # Make URL absolute
                        if href.startswith("/"):
                            href = f"https://communities.sas.com{href}"

                        if href in seen_urls:
                            continue

                        # Walk up the DOM to find the container with date info
                        container = link
                        date_text = ""
                        for _ in range(8):
                            if container.parent:
                                container = container.parent
                                # The listing shows weekday names ("Monday", "a week ago"); the
                                # exact post date is only in the title attribute of
                                # <span class="local-friendly-date" title="10-12-2026 04:01 PM">.
                                # It goes first: the visible text can also hold the date of the
                                # latest comment ("Latest post on 05-01-2026"), which is not ours.
                                container_text = " ".join(
                                    el["title"]
                                    for el in container.find_all(
                                        "span", class_="local-friendly-date", title=True
                                    )
                                ) + " " + container.get_text(separator=" ")
                                # Look for date indicators
                                date_match = re.search(
                                    r"(yesterday|just now|\d+\s*(?:minute|hour|second)s?\s*ago|\d+\s*(?:day|week|month|year)s?\s*ago|‎?\d{1,2}-\d{1,2}-\d{4})",
                                    container_text,
                                    re.IGNORECASE,
                                )
                                if date_match:
                                    date_text = date_match.group(1).strip("‎ ")
                                    break

                        if date_text:
                            if len(matched_dates) < 5:
                                matched_dates.append(date_text)
                            if _parse_date(date_text) is not None:
                                dated_links += 1

                        # Check if article is recent
                        if date_text:
                            if _is_too_old(date_text, since):
                                found_old = True
                                continue
                            if not _is_recent_date(date_text, since):
                                continue
                        else:
                            # No date found — skip (can't determine recency)
                            continue

                        seen_urls.add(href)

                        # Extract author
                        author = ""
                        if container:
                            author_link = container.find(
                                "a", href=re.compile(r"/user(profile)?/")
                            )
                            if author_link:
                                author = author_link.get_text(strip=True)

                        # Extract labels/tags
                        topics = []
                        if container:
                            for label_link in container.find_all(
                                "a", href=re.compile(r"/label-name/")
                            ):
                                text = label_link.get_text(strip=True)
                                if text and text not in topics:
                                    topics.append(text)

                        articles.append(
                            Article(
                                title=title,
                                url=href,
                                date=date_text,
                                author=author,
                                excerpt="",
                                source="SAS Communities",
                                topics=topics,
                            )
                        )
                        page_article_count += 1
                        logger.info(f"    ✅ Found: {title}")

                    except Exception as e:
                        logger.warning(f"  Failed to parse community article: {e}")
                        continue

                logger.info(
                    f"  Page {page_num}: {page_article_count} recent articles found "
                    f"({len(article_links)} article links, {dated_links} dated)"
                )

                page_title = _safe(lambda: page.title(), "") or ""
                if debug:
                    save_debug(f"communities_p{page_num}.html", content)
                    if "browser" not in debug_meta:
                        debug_meta["browser"] = _safe(lambda: page.evaluate(
                            "() => ({timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,"
                            " locale: navigator.language, languages: navigator.languages,"
                            " userAgent: navigator.userAgent})"
                        ))
                        debug_meta["context"] = {"timezone_id": BROWSER_TIMEZONE, "locale": BROWSER_LOCALE}
                    debug_meta["pages"].append({
                        "page": page_num,
                        "requested_url": url,
                        "final_url": _safe(lambda: page.url),
                        "title": page_title,
                        "http_status": http_status,
                        "ta_p_links": len(article_links),
                        "dated_links": dated_links,
                        "recent_articles": page_article_count,
                        "date_spans": [
                            {"title": el.get("title"), "text": el.get_text(" ", strip=True)}
                            for el in soup.find_all("span", class_="local-friendly-date")[:5]
                        ],
                        "matched_dates": matched_dates,
                    })
                    save_debug("communities_meta.json", debug_meta)

                if strict and page_num == 1:
                    if not article_links:
                        raise RuntimeError(
                            "Communities: page loaded but no articles found "
                            f"(layout change or bot/consent page?) title={page_title!r}"
                        )
                    if dated_links == 0:
                        raise RuntimeError(
                            f"Communities: page loaded with {len(article_links)} article links but no dated "
                            f"articles (date format or layout change?) title={page_title!r}"
                        )

                # Stop if we've hit old articles or found nothing
                if found_old or page_article_count == 0:
                    break

            browser.close()

    except Exception as e:
        logger.error(f"Playwright scraping failed: {e}")
        if strict:
            raise
        return []

    if strict and pages_attempted and pages_failed == pages_attempted:
        raise RuntimeError(
            f"SAS Communities: all {pages_attempted} page loads failed"
        )

    logger.info(
        f"SAS Communities scraping complete. Found {len(articles)} articles."
    )
    return articles


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    articles = scrape_communities()
    for a in articles:
        print(f"[{a.date}] {a.title}")
        print(f"  URL: {a.url}")
        print(f"  Author: {a.author}")
        print(f"  Topics: {', '.join(a.topics)}")
        print()
