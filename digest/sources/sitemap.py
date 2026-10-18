"""Generic sitemap fetcher: new pages from a sitemap.xml (or one level of a sitemap index).

Use it for sites that publish no usable feed but advertise a sitemap in robots.txt. Each
``<url>`` carries a ``<loc>`` and a ``<lastmod>``; an entry whose ``loc`` matches ``url_pattern``
and whose ``lastmod`` is not older than the fetch window becomes an item. A sitemap has nothing
else about a page (no author, no text), so the title is derived from the URL slug and the snippet
is empty; the page itself is never fetched.

Source keys (besides ``url``, the sitemap or sitemap-index URL):

* ``url_pattern``: regex (``re.search``) an item URL must match, e.g.
  ``/t5/SAS-Communities-Library/.+/ta-p/\\d+$``. Optional, default: every URL.
* ``include_sitemaps``: list of regexes. REQUIRED when ``url`` is a ``<sitemapindex>``: the child
  sitemaps whose URL matches one of them are downloaded (one level only; a child that is itself
  an index is an error).
* ``max_items``: default 50 (newest first).
* ``tags``: list of tags for every item, default ``["communities"]``.
* ``title_from``: ``slug`` (default and the only mode): the URL-decoded slug with dashes as spaces.
* ``retries`` / ``retry_backoff_s``: as for the rss fetcher (429, 5xx, timeouts and connection
  errors are retried; 403 and 404 are not).

``lastmod`` is when a page was last modified, which for an old page that gets edited is also
"now": such a page shows up once as new (URL dedupe in the store prevents repeats). Entries without
a ``lastmod`` cannot be windowed and are skipped.

A response that is not a sitemap (an HTML bot-challenge page, say) raises, so the source fails
loudly instead of looking like a quiet day. So does a sitemap where ``url_pattern`` matches nothing
at all (the site layout or the pattern broke). A valid sitemap with no match inside the window is
fine. DOCTYPE/ENTITY declarations are rejected before parsing. The body may be gzip-compressed or
plain whatever the URL says (detected by magic bytes).
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, time, timezone
from urllib.parse import unquote, urlsplit

from digest.sources.base import FetchResult, RawItem, SourceConfig, register
from digest.sources.rss import DEFAULT_MAX_ITEMS, _get_with_retries
from digest.urls import canonicalize_url

TIMEOUT_S = 60
MAX_BODY_BYTES = 50 * 1024 * 1024  # compressed or not; a decompression-bomb guard
MAX_CHILD_SITEMAPS = 20
_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
_GZIP_MAGIC = b"\x1f\x8b"
_RETRY_STATUS = frozenset({429})  # plus 5xx, connection errors and timeouts (see rss._is_transient)
_WS = re.compile(r"\s+")
_XML_RISK = re.compile(rb"<!(DOCTYPE|ENTITY)", re.IGNORECASE)
_HTML_START = re.compile(rb"^\s*(<!doctype\s+html|<html|<head|<body)", re.IGNORECASE)
_CHALLENGE = re.compile(rb"<title>\s*just a moment", re.IGNORECASE)


def _not_a_sitemap(url: str, why: str) -> RuntimeError:
    return RuntimeError(f"sitemap: not a sitemap (bot challenge?) {url}: {why}")


def _decode_body(content: bytes, url: str) -> bytes:
    """Gunzip when the body starts with the gzip magic bytes, whatever the URL or headers say."""
    if len(content) > MAX_BODY_BYTES:
        raise RuntimeError(f"sitemap: {url} is larger than {MAX_BODY_BYTES // (1024 * 1024)} MB")
    if not content.startswith(_GZIP_MAGIC):
        return content
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(content, MAX_BODY_BYTES)
    except zlib.error as e:
        raise RuntimeError(f"sitemap: {url}: corrupt gzip body ({e})") from e
    if d.unconsumed_tail:
        raise RuntimeError(f"sitemap: {url} expands to more than {MAX_BODY_BYTES // (1024 * 1024)} MB")
    return out


def _parse_sitemap(content: bytes, content_type: str, url: str) -> tuple[str, list[tuple[str, str | None]]]:
    """Return ("urlset" | "sitemapindex", [(loc, lastmod text or None), ...]).

    Raises RuntimeError("sitemap: not a sitemap (bot challenge?) ...") for anything else, and for
    DOCTYPE/ENTITY declarations (XML entity expansion)."""
    body = _decode_body(content, url)
    head = body[:4096]
    if "text/html" in content_type.lower() or _HTML_START.match(head) or _CHALLENGE.search(head):
        raise _not_a_sitemap(url, f"HTML page (content-type {content_type or 'unknown'})")
    if _XML_RISK.search(body):
        raise RuntimeError(f"sitemap: {url} contains a DOCTYPE/ENTITY declaration; refusing to parse it")
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise _not_a_sitemap(url, f"unparseable XML ({e})") from e
    kind = {f"{_NS}urlset": "urlset", f"{_NS}sitemapindex": "sitemapindex"}.get(root.tag)
    if kind is None:
        raise _not_a_sitemap(url, f"root element is <{root.tag}>")
    entry_tag = f"{_NS}url" if kind == "urlset" else f"{_NS}sitemap"
    entries: list[tuple[str, str | None]] = []
    for el in root.iter(entry_tag):
        loc = (el.findtext(f"{_NS}loc") or "").strip()
        if loc:
            entries.append((loc, (el.findtext(f"{_NS}lastmod") or "").strip() or None))
    return kind, entries


def _parse_lastmod(text: str | None) -> datetime | None:
    """W3C datetime -> aware UTC. Date-only means 12:00 UTC; no offset is read as UTC."""
    if not text:
        return None
    try:
        if len(text) == 10:  # YYYY-MM-DD
            return datetime.combine(datetime.fromisoformat(text).date(), time(12), tzinfo=timezone.utc)
        dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def title_from_slug(url: str) -> str:
    """Title from the URL path: the second-to-last non-numeric segment when the last segment is
    numeric (``/Some-Title/ta-p/994946`` -> "Some Title"), else the last segment. URL-decoded,
    dashes as spaces, whitespace collapsed, casing kept. "" if nothing usable."""
    segments = [s for s in urlsplit(url).path.split("/") if s]
    if not segments:
        return ""
    if segments[-1].isdigit():
        words = [s for s in segments if not s.isdigit()]
        slug = words[-2] if len(words) >= 2 else (words[-1] if words else "")
    else:
        slug = segments[-1]
    return _WS.sub(" ", unquote(slug).replace("-", " ")).strip()


def _regex(value, key: str) -> re.Pattern:
    if not isinstance(value, str) or not value:
        raise ValueError(f"sitemap source: {key} must be a non-empty regex string, got {value!r}")
    try:
        return re.compile(value)
    except re.error as e:
        raise ValueError(f"sitemap source: bad regex in {key}: {e}") from e


def _download(source: SourceConfig, url: str) -> tuple[str, list[tuple[str, str | None]]]:
    resp = _get_with_retries(source.model_copy(update={"url": url}), timeout=TIMEOUT_S, retry_status=_RETRY_STATUS)
    return _parse_sitemap(resp.content, resp.headers.get("content-type") or "", url)


@register
class SitemapFetcher:
    type = "sitemap"

    def fetch(self, source: SourceConfig, since: datetime) -> FetchResult:
        if not source.url:
            raise ValueError("sitemap source has no url")
        title_from = getattr(source, "title_from", None) or "slug"
        if title_from != "slug":
            raise ValueError(f"sitemap source: title_from must be 'slug', got {title_from!r}")
        max_items = getattr(source, "max_items", None)
        max_items = DEFAULT_MAX_ITEMS if max_items is None else max_items
        if isinstance(max_items, bool) or not isinstance(max_items, int) or max_items < 1:
            raise ValueError(f"sitemap source: max_items must be a positive integer, got {max_items!r}")
        tags = getattr(source, "tags", None)
        tags = ("communities",) if tags is None else tags
        if not isinstance(tags, (list, tuple)) or not all(isinstance(t, str) for t in tags):
            raise ValueError(f"sitemap source: tags must be a list of strings, got {tags!r}")
        pattern_src = getattr(source, "url_pattern", None)
        pattern = _regex(pattern_src, "url_pattern") if pattern_src is not None else None
        include_src = getattr(source, "include_sitemaps", None)
        if include_src is not None and (
            not isinstance(include_src, list) or not include_src
        ):
            raise ValueError("sitemap source: include_sitemaps must be a non-empty list of regexes")
        include = [_regex(r, "include_sitemaps") for r in include_src or []]

        kind, entries = _download(source, source.url)
        if kind == "sitemapindex":
            if not include:
                raise ValueError(
                    f"sitemap source: {source.url} is a sitemap index; set include_sitemaps: [regex] "
                    "to choose the child sitemaps"
                )
            children = [loc for loc, _ in entries if any(r.search(loc) for r in include)]
            if not children:
                raise RuntimeError(
                    f"sitemap: no child sitemap of {source.url} matches include_sitemaps "
                    f"({len(entries)} children listed)"
                )
            if len(children) > MAX_CHILD_SITEMAPS:
                raise RuntimeError(
                    f"sitemap: include_sitemaps matches {len(children)} child sitemaps of {source.url} "
                    f"(limit {MAX_CHILD_SITEMAPS}); narrow it"
                )
            entries = []
            for child in children:
                child_kind, child_entries = _download(source, child)
                if child_kind != "urlset":
                    raise RuntimeError(f"sitemap: child {child} is a sitemap index too (only one level is followed)")
                entries.extend(child_entries)

        matched = 0
        dated: list[tuple[datetime, str]] = []
        seen: set[str] = set()
        for loc, lastmod_text in entries:
            if pattern is not None and not pattern.search(loc):
                continue
            matched += 1
            modified = _parse_lastmod(lastmod_text)
            if modified is None or modified < since:
                continue
            try:
                url = canonicalize_url(loc)
            except ValueError:
                continue
            if url in seen:
                continue
            seen.add(url)
            dated.append((modified, url))
        if matched == 0:
            raise RuntimeError(
                f"sitemap: {len(entries)} entries in {source.url} but none match url_pattern "
                f"{pattern_src!r}; the pattern or the site layout changed"
            )

        dated.sort(key=lambda d: d[0], reverse=True)
        items: list[RawItem] = []
        for modified, url in dated:
            title = title_from_slug(url)
            if not title:
                continue
            items.append(
                RawItem(
                    url=url,
                    title=title,
                    source_id=source.id,
                    published_at=modified,
                    author="",
                    snippet="",
                    tags=tuple(tags),
                )
            )
            if len(items) >= max_items:
                break
        return FetchResult(source_id=source.id, items=items, ok=True)
