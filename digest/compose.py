"""Render a Digest to (html, text).

All item text originates from scraped pages and is untrusted:
  * HTML is rendered through a Jinja environment with autoescaping on.
  * Only http(s) URLs are ever emitted as links; anything else is dropped and
    the title is shown as plain text.
  * Raw scraped snippets are never rendered (the model has no such field).
  * Whitespace in every text field is collapsed, so a title cannot inject
    extra lines into the plain-text version.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from digest.models import Digest, DigestItem, SourceAlert

TZ = ZoneInfo("Asia/Jerusalem")
TEXT_WIDTH = 72

_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_WS = re.compile(r"\s+")
_BAD_URL_CHARS = re.compile(r"[\x00-\x20\x7f<>\"'\\`]")


def _wrap(text: str, indent: str = "", width: int = TEXT_WIDTH) -> str:
    return textwrap.fill(
        text, width=width, initial_indent=indent, subsequent_indent=indent,
        break_long_words=False, break_on_hyphens=False,
    )


_env = Environment(
    loader=PackageLoader("digest", "templates"),
    autoescape=select_autoescape(enabled_extensions=("html.j2",), default=False),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
    keep_trailing_newline=True,
)
_env.filters["wrap"] = _wrap


# ---------------------------------------------------------------- helpers

def _clean(s: str | None) -> str:
    """Collapse all whitespace/newlines to single spaces."""
    return _WS.sub(" ", s or "").strip()


def safe_url(url: str | None) -> str | None:
    """Return the URL if it is a plain http(s) URL, else None."""
    u = (url or "").strip()
    if not u or _BAD_URL_CHARS.search(u):
        return None
    try:
        parts = urlsplit(u)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    return u


def _local(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ)


def _short_date(dt: datetime | None) -> str:
    if dt is None:
        return ""
    d = _local(dt)
    return f"{d.day} {_MONTHS[d.month - 1]}"


def _day_label(d: date) -> str:
    return f"{_WEEKDAYS[d.weekday()]} {d.day} {_MONTHS[d.month - 1]}"


def _newest_key(it: DigestItem):
    # newest first; undated last; stable tie-break on title
    ts = _local(it.published_at).timestamp() if it.published_at else float("-inf")
    return (-ts, it.title.lower())


# ---------------------------------------------------------------- view model

@dataclass
class _ItemView:
    title: str
    url: str | None
    meta: str
    topic: str
    description: str
    reason: str


@dataclass
class _Section:
    title: str
    items: list[_ItemView] = field(default_factory=list)
    accent: bool = False  # "Top picks" gets a highlighted heading


def _item_view(it: DigestItem, *, show_source: bool) -> _ItemView:
    bits = []
    if show_source:
        bits.append(_clean(it.source_name))
    date_s = _short_date(it.published_at)
    if date_s:
        bits.append(date_s)
    author = _clean(it.author)
    if author:
        bits.append(f"by {author}")
    return _ItemView(
        title=_clean(it.title) or "(untitled)",
        url=safe_url(it.url),
        meta=" · ".join(bits),
        topic=_clean(it.topic),
        description=_clean(it.description),
        reason=_clean(it.reason),
    )


def _is_scored(d: Digest) -> bool:
    return any(it.score is not None for it in d.items)


def _visible_items(d: Digest) -> list[DigestItem]:
    # Score 0 is omitted entirely; unscored items (None) are kept.
    return [it for it in d.items if it.score != 0]


def _sections(d: Digest) -> list[_Section]:
    items = _visible_items(d)
    if not items:
        return []

    if not _is_scored(d):
        by_source: dict[str, list[DigestItem]] = {}
        for it in items:
            by_source.setdefault(_clean(it.source_name) or it.source_id, []).append(it)
        return [
            _Section(name, [_item_view(i, show_source=False)
                            for i in sorted(by_source[name], key=_newest_key)])
            for name in sorted(by_source, key=str.lower)
        ]

    sections: list[_Section] = []
    top = sorted((i for i in items if i.score == 3), key=_newest_key)
    if top:
        sections.append(_Section(
            "Top picks", [_item_view(i, show_source=True) for i in top], accent=True))

    rest = [i for i in items if i.score is not None and i.score != 3]
    unscored = [i for i in items if i.score is None]
    by_topic: dict[str, list[DigestItem]] = {}
    for it in rest:
        by_topic.setdefault(_clean(it.topic) or "Other", []).append(it)
    # Groups: best score in the group first, then bigger groups, then name;
    # the catch-all "Other" group is always last (before "Not yet summarized").
    order = sorted(by_topic, key=lambda t: (
        t == "Other",
        -max(i.score or 0 for i in by_topic[t]),
        -len(by_topic[t]),
        t.lower(),
    ))
    for t in order:
        grp = sorted(by_topic[t], key=lambda i: (-(i.score or 0),) + _newest_key(i))
        sections.append(_Section(t, [_item_view(i, show_source=True) for i in grp]))
    if unscored:
        # Claude could not enrich these (see the alert); they come after every scored item.
        sections.append(_Section(
            "Not yet summarized",
            [_item_view(i, show_source=True) for i in sorted(unscored, key=_newest_key)]))
    return sections


def _alert_view(a: SourceAlert) -> dict[str, str]:
    name = _clean(a.source_name) or a.source_id
    detail = _clean(a.detail)
    if a.kind == "failed":
        headline = f"Could not fetch {name}"
    elif a.kind == "degraded":
        headline = f"{name} partly failed"
    elif a.kind == "enrichment":
        headline = name  # the detail says "Summaries unavailable for N items: …"
    else:
        headline = f"{name} has gone quiet"
    return {"kind": a.kind, "headline": headline, "detail": detail}


def _context(d: Digest) -> dict:
    sections = _sections(d)
    shown = sum(len(s.items) for s in sections)
    skipped = len(d.items) - len(_visible_items(d))
    return {
        "day_label": _day_label(d.run_date),
        "year": d.run_date.year,
        "title": subject(d),
        "sections": sections,
        "shown": shown,
        "skipped": skipped,
        "alerts": [_alert_view(a) for a in d.alerts],
        "sources_checked": d.sources_checked,
        "enriched": d.enriched,
        "scored": _is_scored(d),
    }


# ---------------------------------------------------------------- public API

def subject(d: Digest) -> str:
    shown = len(_visible_items(d))
    count = f"{shown} new" if shown else "nothing new"
    s = f"SAS digest · {_day_label(d.run_date)} · {count}"
    n = len(d.alerts)
    if n:
        s += f" · ⚠ {n} source issue{'s' if n != 1 else ''}"
    return s


def render(d: Digest) -> tuple[str, str]:
    """Return (html, text) for the digest."""
    ctx = _context(d)
    html = _env.get_template("digest.html.j2").render(**ctx)
    text = _env.get_template("digest.txt.j2").render(**ctx)
    return html, text
