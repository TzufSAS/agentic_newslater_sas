"""Adapter that runs the legacy scrapers (scrapers/*.py) as a digest source."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timezone

from digest.dates import parse_legacy_date
from digest.sources.base import FetchResult, RawItem, SourceConfig, register
from digest.urls import canonicalize_url

logger = logging.getLogger(__name__)


def _blog_topics(source: SourceConfig) -> dict[str, str]:
    from config import BLOG_TOPICS

    topics = getattr(source, "blog_topics", None)
    if not topics:
        return BLOG_TOPICS
    if isinstance(topics, dict):
        return {str(k): str(v) for k, v in topics.items()}
    # A list of slugs: reuse the known display names.
    return {slug: BLOG_TOPICS.get(slug, slug.replace("-", " ").title()) for slug in topics}


def _report_warnings(report: dict) -> list[str]:
    """Turn the scrape_blogs ``report`` dict into human-readable warnings (empty if all went well)."""
    warnings: list[str] = []
    failed = int(report.get("requests_failed") or 0)
    if failed:
        made = int(report.get("requests_made") or 0)
        urls = list(report.get("failed_urls") or [])
        more = ", …" if failed > len(urls) else ""
        warnings.append(f"{failed} of {made} requests failed: {', '.join(urls)}{more}")
    empty = list(report.get("empty_first_pages") or [])
    if empty:
        warnings.append(f"0 articles parsed on page 1 of topic(s): {', '.join(empty)}")
    return warnings


@register
class LegacyScraperFetcher:
    type = "scraper"

    def fetch(self, source: SourceConfig, since: datetime) -> FetchResult:
        if since.tzinfo is None:
            raise ValueError("since must be timezone-aware")
        now = datetime.now(timezone.utc)
        scraper = getattr(source, "scraper", None)
        warnings: list[str] = []

        if scraper == "sas_blogs":
            from scrapers import blogs_scraper

            report: dict = {}
            articles = blogs_scraper.scrape_blogs(
                since=since, topics=_blog_topics(source), strict=True, report=report
            )
            warnings = _report_warnings(report)
        elif scraper == "sas_communities":
            from scrapers import communities_scraper

            articles = communities_scraper.scrape_communities(since=since, strict=True)
        elif scraper == "youtube_page":
            from scrapers import youtube_scraper

            lookback_days = max(1, math.ceil((now - since).total_seconds() / 86400))
            channel = {"name": source.name, "url": source.url, "source": source.name}
            articles = youtube_scraper._scrape_channel_videos(channel, lookback_days, strict=True)
        else:
            raise ValueError(f"unknown legacy scraper {scraper!r} for source {source.id!r}")

        items: list[RawItem] = []
        seen: set[str] = set()
        for article in articles:
            try:
                url = canonicalize_url(article.url)
            except ValueError as e:
                logger.warning("%s: skipping article with bad URL %r: %s", source.id, article.url, e)
                continue
            if url in seen:
                continue
            published_at = parse_legacy_date(article.date, now)
            if published_at is not None and published_at < since:
                continue
            seen.add(url)
            items.append(
                RawItem(
                    url=url,
                    title=article.title.strip(),
                    source_id=source.id,
                    published_at=published_at,
                    author=article.author or "",
                    snippet=article.excerpt or "",
                    tags=tuple(article.topics),
                )
            )
        return FetchResult(source_id=source.id, items=items, ok=True, warnings=warnings)
