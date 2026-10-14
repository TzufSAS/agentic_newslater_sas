"""RSS / Atom fetcher (incl. YouTube channel feeds)."""
from __future__ import annotations

import calendar
import html
import re
from datetime import datetime, timezone

import feedparser
import requests
from bs4 import BeautifulSoup

from digest.sources.base import SNIPPET_MAX, FetchResult, RawItem, SourceConfig, register
from digest.urls import canonicalize_url

USER_AGENT = "digest-bot/0.1 (+personal daily digest)"
DEFAULT_MAX_ITEMS = 50
_WS = re.compile(r"\s+")


def _to_utc(struct) -> datetime | None:
    if not struct:
        return None
    try:
        return datetime.fromtimestamp(calendar.timegm(struct), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _plain_text(markup: str) -> str:
    """Strip HTML to plain text. Pure string processing; nothing is interpreted or executed."""
    if not markup:
        return ""
    text = BeautifulSoup(markup, "html.parser").get_text(" ", strip=True)
    return _WS.sub(" ", text).strip()


def _snippet(entry) -> str:
    candidates: list[str] = []
    media = entry.get("media_description")  # YouTube: media:group/media:description
    if media:
        candidates.append(media)
    candidates.append(entry.get("summary") or "")
    for c in entry.get("content") or []:
        candidates.append(c.get("value") or "")
    for cand in candidates:
        text = _plain_text(cand)
        if text:
            return text[:SNIPPET_MAX]
    return ""


def _looks_like_non_feed(parsed) -> bool:
    """No entries and either malformed (bozo) or no recognised RSS/Atom root element."""
    return not parsed.entries and (bool(parsed.get("bozo")) or not parsed.get("version"))


def parse_feed(content: bytes, source: SourceConfig, since: datetime) -> list[RawItem]:
    """Parse RSS 2.0 / Atom bytes into RawItems newer than ``since`` (undated items are kept)."""
    parsed = feedparser.parse(content)
    max_items = int(getattr(source, "max_items", None) or DEFAULT_MAX_ITEMS)

    items: list[RawItem] = []
    seen: set[str] = set()
    for entry in parsed.entries[:max_items]:
        link = (entry.get("link") or "").strip()
        if not link:
            continue
        try:
            url = canonicalize_url(link)
        except ValueError:
            continue
        title = _WS.sub(" ", html.unescape(entry.get("title") or "")).strip()
        if not title:
            continue
        published = _to_utc(entry.get("published_parsed")) or _to_utc(entry.get("updated_parsed"))
        if published is not None and published < since:
            continue
        if url in seen:
            continue
        seen.add(url)
        tags = tuple(t.get("term") for t in entry.get("tags") or [] if t.get("term"))
        items.append(
            RawItem(
                url=url,
                title=title,
                source_id=source.id,
                published_at=published,
                author=(entry.get("author") or "").strip(),
                snippet=_snippet(entry),
                tags=tags,
            )
        )
    return items


@register
class RssFetcher:
    type = "rss"

    def fetch(self, source: SourceConfig, since: datetime) -> FetchResult:
        if not source.url:
            raise ValueError("rss source has no url")
        resp = requests.get(source.url, timeout=30, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        content = resp.content

        parsed = feedparser.parse(content)
        content_type = (resp.headers.get("content-type") or "").lower()
        if not parsed.entries and (_looks_like_non_feed(parsed) or "text/html" in content_type):
            raise ValueError(f"not a feed: {source.url} (content-type {content_type or 'unknown'})")

        items = parse_feed(content, source, since)
        return FetchResult(source_id=source.id, items=items, ok=True)
