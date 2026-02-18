"""
Scraper for SAS Communities Library (communities.sas.com).

Uses Playwright (headless Chromium) because the site uses deferred rendering
(returns HTTP 202 to standard requests) and requires JavaScript.
"""

import logging
import re
from datetime import datetime, timedelta
from typing import List

from bs4 import BeautifulSoup

from scrapers import Article

logger = logging.getLogger(__name__)


def _is_recent_date(date_text: str) -> bool:
    """
    Check if a relative date string like 'yesterday', '2 hours ago'
    falls within the last ~36 hours (generous window).
    """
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


def _is_too_old(date_text: str) -> bool:
    """Check if content is definitely older than 2 days."""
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
            dt = datetime(
                int(abs_match.group(1)),
                int(abs_match.group(2)),
                int(abs_match.group(3)),
            )
            if dt.date() < (datetime.now() - timedelta(days=2)).date():
                return True
        except ValueError:
            pass

    return False


def scrape_communities() -> List[Article]:
    """
    Scrape SAS Communities Library for articles from the last 24 hours.
    Uses Playwright headless browser because the site requires JS rendering.
    """
    logger.info("Starting SAS Communities scraping with Playwright...")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        logger.error(
            "Playwright not installed. Install with: "
            "pip install playwright && python -m playwright install chromium"
        )
        return []

    articles: List[Article] = []
    seen_urls: set = set()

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
            )
            page = context.new_page()

            base_url = "https://communities.sas.com/t5/SAS-Communities-Library/tkb-p/library"
            max_pages = 3

            for page_num in range(1, max_pages + 1):
                url = base_url if page_num == 1 else f"{base_url}/page/{page_num}"
                logger.info(f"  Loading page {page_num}: {url}")

                try:
                    page.goto(url, wait_until="load", timeout=45000)
                    # Wait for JS to render the article list
                    page.wait_for_timeout(8000)
                except Exception as e:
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
                                container_text = container.get_text(separator=" ")
                                # Look for date indicators
                                date_match = re.search(
                                    r"(yesterday|just now|\d+\s*(?:minute|hour|second)s?\s*ago|\d+\s*(?:day|week|month|year)s?\s*ago|‎?\d{1,2}-\d{1,2}-\d{4})",
                                    container_text,
                                    re.IGNORECASE,
                                )
                                if date_match:
                                    date_text = date_match.group(1).strip("‎ ")
                                    break

                        # Check if article is recent
                        if date_text:
                            if _is_too_old(date_text):
                                found_old = True
                                continue
                            if not _is_recent_date(date_text):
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
                    f"  Page {page_num}: {page_article_count} recent articles found"
                )

                # Stop if we've hit old articles or found nothing
                if found_old or page_article_count == 0:
                    break

            browser.close()

    except Exception as e:
        logger.error(f"Playwright scraping failed: {e}")
        return []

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
