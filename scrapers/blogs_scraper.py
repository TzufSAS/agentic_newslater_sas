"""
Scraper for SAS Blogs (blogs.sas.com).

Fetches blog posts from topic pages, parses HTML with BeautifulSoup,
and filters for articles published yesterday.
"""

import logging
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

import requests
from bs4 import BeautifulSoup, Tag

from config import (
    BLOG_BASE_URL,
    BLOG_PAGE_URL,
    BLOG_TOPICS,
    MAX_PAGES_PER_TOPIC,
    REQUEST_DELAY,
    REQUEST_TIMEOUT,
)
from scrapers import Article

logger = logging.getLogger(__name__)

# Standard browser User-Agent to avoid blocks
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


def _get_yesterday_date() -> datetime:
    """Returns yesterday as a datetime object."""
    return datetime.now() - timedelta(days=1)


def _find_post_container(element: Tag) -> Optional[Tag]:
    """
    Walk up the DOM from any element to find the blog post container.
    The container is the nearest ancestor that holds the complete post card.
    """
    current = element
    for _ in range(10):
        if current.parent is None:
            return current
        current = current.parent
        # A good container has both a "Read More" link and a <time> tag
        if current.find("a", title="Read More") and current.find("time"):
            return current
    return current


def _parse_blog_page(html: str, topic_name: str) -> List[Article]:
    """
    Parse a single blog topic page and extract all article entries.
    Uses <time> tags as reliable anchors for finding post containers.
    """
    soup = BeautifulSoup(html, "html.parser")
    articles = []
    seen_urls_on_page = set()

    # Strategy: Find all <time> tags with dates, then navigate to their
    # post containers and extract the full information.
    time_tags = soup.find_all("time", itemprop="datePublished")
    if not time_tags:
        # Fallback: any <time> tag with a datetime attribute
        time_tags = soup.find_all("time", attrs={"datetime": True})

    for time_tag in time_tags:
        try:
            # Extract date
            date_str = time_tag.get_text(strip=True)
            if not date_str:
                # Try datetime attribute
                dt_attr = time_tag.get("datetime", "")
                if dt_attr:
                    try:
                        dt = datetime.fromisoformat(dt_attr.replace("Z", "+00:00"))
                        date_str = dt.strftime("%B %d, %Y")
                    except (ValueError, TypeError):
                        continue
                else:
                    continue

            # Find the post container by walking up the DOM
            container = _find_post_container(time_tag)
            if not container:
                continue

            # Find the "Read More" link to get the article URL
            read_more = container.find("a", title="Read More")
            if not read_more:
                # Try any link that looks like a blog post
                read_more = container.find(
                    "a", href=re.compile(r"blogs\.sas\.com/content/\w+/\d{4}/")
                )
            if not read_more:
                continue

            article_url = read_more.get("href", "")
            if not article_url or article_url in seen_urls_on_page:
                continue
            seen_urls_on_page.add(article_url)

            # Find the title — a link with the same href as Read More but with title text
            title = ""
            for a_tag in container.find_all("a"):
                href = a_tag.get("href", "")
                text = a_tag.get_text(strip=True)
                if href == article_url and text and text != "Read More":
                    title = text
                    break

            if not title:
                # Extract title from the URL slug as fallback
                slug = article_url.rstrip("/").split("/")[-1]
                title = slug.replace("-", " ").title()

            # Extract author
            author = ""
            author_link = container.find("a", href=re.compile(r"/author/"))
            if author_link:
                author = author_link.get_text(strip=True)

            # Extract topics/tags
            topics = []
            for topic_link in container.find_all("a", href=re.compile(r"/topic/")):
                topic_text = topic_link.get_text(strip=True)
                if topic_text and topic_text not in topics:
                    topics.append(topic_text)

            # Extract excerpt — look for substantial text blocks
            excerpt = ""
            # Get all text content and filter
            all_text_parts = []
            for child in container.descendants:
                if isinstance(child, str):
                    text = child.strip()
                    if len(text) > 30:
                        all_text_parts.append(text)

            # The excerpt is usually the longest text block
            if all_text_parts:
                excerpt = max(all_text_parts, key=len)
                # Clean up: remove title and other noise from excerpt
                if title in excerpt:
                    excerpt = excerpt.replace(title, "").strip()
                excerpt = excerpt[:400]

            articles.append(
                Article(
                    title=title,
                    url=article_url,
                    date=date_str,
                    author=author,
                    excerpt=excerpt,
                    source="SAS Blogs",
                    topics=topics if topics else [topic_name],
                )
            )

        except Exception as e:
            logger.warning(f"Failed to parse a blog post: {e}")
            continue

    return articles


def _is_yesterday(date_str: str) -> bool:
    """Check if a date string matches yesterday's date."""
    yesterday = _get_yesterday_date()
    try:
        # Parse "Month Day, Year" format (handles both "7" and "07")
        article_date = datetime.strptime(date_str.strip(), "%B %d, %Y")
        return article_date.date() == yesterday.date()
    except ValueError:
        pass

    # Fallback: string comparison
    try:
        yesterday_str_padded = yesterday.strftime("%B %d, %Y")  # "February 07, 2026"
        yesterday_str_nopd = yesterday.strftime("%B %-d, %Y")   # "February 7, 2026"
        return date_str.strip() in (yesterday_str_padded, yesterday_str_nopd)
    except ValueError:
        # %-d not supported on all platforms
        return date_str.strip() == yesterday.strftime("%B %d, %Y")


def _is_older_than_yesterday(date_str: str, cutoff: Optional[date] = None) -> bool:
    """Check if a date string is for a date older than yesterday (or than ``cutoff``)."""
    cutoff = cutoff or _get_yesterday_date().date()
    try:
        article_date = datetime.strptime(date_str.strip(), "%B %d, %Y")
        return article_date.date() < cutoff
    except ValueError:
        return False


def _is_on_or_after(date_str: str, cutoff: date) -> bool:
    """Check if a date string is for ``cutoff`` or a later date."""
    try:
        article_date = datetime.strptime(date_str.strip(), "%B %d, %Y")
        return article_date.date() >= cutoff
    except ValueError:
        return False


def _since_date(since: datetime) -> date:
    """Calendar date of ``since`` (in UTC when it is timezone-aware)."""
    if since.tzinfo is not None:
        since = since.astimezone(timezone.utc)
    return since.date()


def scrape_blogs(
    since: Optional[datetime] = None,
    topics: Optional[Dict[str, str]] = None,
    max_pages: Optional[int] = None,
    strict: bool = False,
    report: Optional[dict] = None,
) -> List[Article]:
    """
    Scrape SAS Blog topic pages for recent articles.

    By default keeps only articles published yesterday. With ``since``, keeps
    articles dated on or after ``since``'s date. ``topics`` maps topic slug to
    display name (default: BLOG_TOPICS). With ``strict=True``, raises
    RuntimeError if every HTTP request failed. If ``report`` is a dict, it is
    filled with ``requests_made``, ``requests_failed``, ``failed_urls`` (first 5)
    and ``empty_first_pages`` (topic slugs whose page 1 loaded but parsed to 0
    articles), so callers can spot a partly broken scrape.
    Returns a deduplicated list of Article objects.
    """
    logger.info("Starting SAS Blogs scraping...")
    all_articles: List[Article] = []
    seen_urls = set()
    cutoff = _since_date(since) if since is not None else None
    topics = BLOG_TOPICS if topics is None else topics
    max_pages = MAX_PAGES_PER_TOPIC if max_pages is None else max_pages
    requests_made = 0
    requests_failed = 0
    failed_urls: List[str] = []
    empty_first_pages: List[str] = []

    for topic_slug, topic_name in topics.items():
        logger.info(f"  Scraping topic: {topic_name}")

        for page_num in range(1, max_pages + 1):
            # Build URL
            if page_num == 1:
                url = BLOG_BASE_URL.format(topic=topic_slug)
            else:
                url = BLOG_PAGE_URL.format(topic=topic_slug, page=page_num)

            requests_made += 1
            try:
                response = requests.get(url, headers=HEADERS, timeout=REQUEST_TIMEOUT)
                response.raise_for_status()
            except requests.RequestException as e:
                requests_failed += 1
                if len(failed_urls) < 5:
                    failed_urls.append(url)
                logger.warning(f"    Failed to fetch {url}: {e}")
                break

            page_articles = _parse_blog_page(response.text, topic_name)

            if not page_articles:
                if page_num == 1:
                    empty_first_pages.append(topic_slug)
                logger.debug(f"    No articles found on page {page_num}")
                break

            # Filter for yesterday's (or since's) articles and deduplicate
            for article in page_articles:
                if cutoff is None:
                    is_wanted = _is_yesterday(article.date)
                else:
                    is_wanted = _is_on_or_after(article.date, cutoff)
                if is_wanted and article.url not in seen_urls:
                    seen_urls.add(article.url)
                    all_articles.append(article)
                    logger.info(f"    ✅ Found: {article.title}")

            # If we see articles older than yesterday (or since), no need to paginate further
            if any(_is_older_than_yesterday(a.date, cutoff) for a in page_articles):
                break

            time.sleep(REQUEST_DELAY)

        time.sleep(REQUEST_DELAY)

    if report is not None:
        report.update(
            requests_made=requests_made,
            requests_failed=requests_failed,
            failed_urls=failed_urls,
            empty_first_pages=empty_first_pages,
        )

    if strict and requests_made and requests_failed == requests_made:
        raise RuntimeError(
            f"SAS Blogs: all {requests_made} HTTP requests failed"
        )

    logger.info(
        f"SAS Blogs scraping complete. Found {len(all_articles)} articles"
        f" {'from yesterday' if cutoff is None else f'since {cutoff}'}."
    )
    return all_articles


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    articles = scrape_blogs()
    for a in articles:
        print(f"[{a.date}] {a.title}")
        print(f"  URL: {a.url}")
        print(f"  Author: {a.author}")
        print(f"  Topics: {', '.join(a.topics)}")
        print(f"  Excerpt: {a.excerpt[:150]}...")
        print()
