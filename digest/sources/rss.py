"""RSS / Atom fetcher (incl. YouTube channel feeds)."""
from __future__ import annotations

import calendar
import html
import logging
import re
import time
from datetime import datetime, timezone

import feedparser
import requests
from bs4 import BeautifulSoup

from digest.sources.base import SNIPPET_MAX, FetchResult, RawItem, SourceConfig, register
from digest.urls import canonicalize_url

logger = logging.getLogger(__name__)

USER_AGENT = "digest-bot/0.1 (+personal daily digest)"
DEFAULT_MAX_ITEMS = 50
# Transient failures are retried: YouTube's channel feeds return 404 for hours in the early UTC
# morning and 200 later the same day, so 404 counts as transient here (as do 429, 5xx, connection
# errors and timeouts). Other 4xx (403, 410, ...) are not retried.
DEFAULT_RETRIES = 2  # extra attempts after the first; source key `retries`
DEFAULT_BACKOFF_S = (2.0, 5.0)  # sleep before retry 1, 2, ... (last value repeats); key `retry_backoff_s`
MAX_RETRIES = 5
_RETRY_STATUS = frozenset({404, 429})
_WS = re.compile(r"\s+")
# Indirection so tests can make retries instant.
_sleep = time.sleep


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


def _is_transient(exc: Exception, retry_status: frozenset[int] = _RETRY_STATUS) -> bool:
    if isinstance(exc, requests.HTTPError):
        status = getattr(exc.response, "status_code", None)
        return status in retry_status or (isinstance(status, int) and 500 <= status < 600)
    return isinstance(exc, (requests.ConnectionError, requests.Timeout))


def _retry_settings(source: SourceConfig) -> tuple[int, tuple[float, ...]]:
    retries = getattr(source, "retries", None)
    retries = DEFAULT_RETRIES if retries is None else retries
    if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= MAX_RETRIES:
        raise ValueError(f"retries must be an integer 0..{MAX_RETRIES}, got {retries!r}")
    backoff = getattr(source, "retry_backoff_s", None)
    if backoff is None:
        backoff = DEFAULT_BACKOFF_S
    elif isinstance(backoff, (int, float)) and not isinstance(backoff, bool):
        backoff = (backoff,)
    try:
        backoff = tuple(float(b) for b in backoff)
    except (TypeError, ValueError):
        raise ValueError(f"retry_backoff_s must be a number or a list of numbers, got {backoff!r}") from None
    if not backoff or any(b < 0 or b > 60 for b in backoff):
        raise ValueError(f"retry_backoff_s values must be 0..60 seconds, got {backoff!r}")
    return retries, backoff


def _get_with_retries(
    source: SourceConfig, timeout: float = 30, retry_status: frozenset[int] = _RETRY_STATUS
) -> requests.Response:
    """GET ``source.url``, retrying transient failures (``retry_status``, 5xx, connection errors,
    timeouts). Raises the last error, its message suffixed with the number of attempts when there
    was more than one. Shared with the sitemap fetcher."""
    retries, backoff = _retry_settings(source)
    attempts = retries + 1
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(source.url, timeout=timeout, headers={"User-Agent": USER_AGENT})
            resp.raise_for_status()
        except requests.RequestException as e:
            if attempt >= attempts or not _is_transient(e, retry_status):
                if attempt == 1:
                    raise
                try:
                    final = type(e)(f"{e} (after {attempt} attempts)", response=getattr(e, "response", None))
                except Exception:  # noqa: BLE001 - an exception class with another signature
                    raise e
                raise final from e
            delay = backoff[min(attempt - 1, len(backoff) - 1)]
            logger.info(
                "%s: attempt %d/%d failed (%s: %s); retrying in %.0fs",
                source.id, attempt, attempts, type(e).__name__, e, delay,
            )
            _sleep(delay)
        else:
            if attempt > 1:
                logger.info("%s: feed fetched on attempt %d/%d", source.id, attempt, attempts)
            return resp
    raise AssertionError("unreachable")  # pragma: no cover


@register
class RssFetcher:
    type = "rss"

    def fetch(self, source: SourceConfig, since: datetime) -> FetchResult:
        if not source.url:
            raise ValueError("rss source has no url")
        resp = _get_with_retries(source)
        content = resp.content

        parsed = feedparser.parse(content)
        content_type = (resp.headers.get("content-type") or "").lower()
        if not parsed.entries and (_looks_like_non_feed(parsed) or "text/html" in content_type):
            raise ValueError(f"not a feed: {source.url} (content-type {content_type or 'unknown'})")

        items = parse_feed(content, source, since)
        return FetchResult(source_id=source.id, items=items, ok=True)
