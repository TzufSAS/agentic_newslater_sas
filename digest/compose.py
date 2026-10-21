"""Render a Digest, a subscriber Issue or an AdminReport to (html, text).

All item text originates from scraped pages and is untrusted:
  * HTML is rendered through a Jinja environment with autoescaping on.
  * Only http(s) URLs are ever emitted as links; anything else is dropped and
    the title is shown as plain text.
  * Raw scraped snippets are never rendered (the model has no such field).
  * Whitespace in every text field is collapsed, so a title cannot inject
    extra lines into the plain-text version.

Subscriber issues (`render_issue`) and the admin health email (`render_admin`)
follow the same rules and share row macros / a page layout; the Digest
templates are kept as they are.
"""

from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from digest.models import AdminReport, Digest, DigestItem, Issue, IssueItem, SourceAlert

TZ = ZoneInfo("Asia/Jerusalem")
TEXT_WIDTH = 72

_WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

_OTHER = "Other"  # the catch-all section; always last

_WS = re.compile(r"\s+")
# Same shape as digest.send._ADDRESS (kept local so compose has no dependency on the sender).
_EMAIL = re.compile(r"^[^@\s,;<>\"'()\[\]\\]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,}$")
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


def _newest_key(it: DigestItem | IssueItem):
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


def _meta_line(it: DigestItem | IssueItem, *, show_source: bool) -> str:
    bits = []
    if show_source:
        bits.append(_clean(it.source_name))
    date_s = _short_date(it.published_at)
    if date_s:
        bits.append(date_s)
    author = _clean(it.author)
    if author:
        bits.append(f"by {author}")
    return " · ".join(bits)


def _item_view(it: DigestItem, *, show_source: bool) -> _ItemView:
    return _ItemView(
        title=_clean(it.title) or "(untitled)",
        url=safe_url(it.url),
        meta=_meta_line(it, show_source=show_source),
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


def _issue_item_view(it: IssueItem) -> _ItemView:
    return _ItemView(
        title=_clean(it.title) or "(untitled)",
        url=safe_url(it.url),
        meta=_meta_line(it, show_source=True),
        topic=_clean(it.group_label),
        description=_clean(it.description),
        reason=_clean(it.reason),
    )


def _issue_sections(items: tuple[IssueItem, ...]) -> list[_Section]:
    """Top picks (score 3) first, then one section per group_label; "Other" last."""
    sections: list[_Section] = []
    top = sorted((i for i in items if i.score >= 3), key=_newest_key)
    if top:
        sections.append(_Section(
            "Top picks", [_issue_item_view(i) for i in top], accent=True))

    by_group: dict[str, list[IssueItem]] = {}
    for it in items:
        if it.score < 3:
            by_group.setdefault(_clean(it.group_label) or _OTHER, []).append(it)
    # Same ordering as the digest: best score in the group, then size, then name.
    order = sorted(by_group, key=lambda g: (
        g.lower() == _OTHER.lower(),
        -max(i.score for i in by_group[g]),
        -len(by_group[g]),
        g.lower(),
    ))
    for g in order:
        grp = sorted(by_group[g], key=lambda i: (-i.score,) + _newest_key(i))
        sections.append(_Section(g, [_issue_item_view(i) for i in grp]))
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


# ---------------------------------------------------------------- subscriber issues

_ISSUE_HEADINGS = {
    "welcome": "Welcome to the SAS digest",
    "daily": "SAS digest",
    "weekly": "SAS weekly digest",
    "monthly": "SAS monthly digest",
}
# What the subscriber is told about when the regular issues arrive (welcome intro).
_CADENCE_PHRASE = {
    "daily": "daily digest (Sunday to Thursday mornings)",
    "weekly": "weekly digest (Sunday mornings)",
    "monthly": "monthly digest (on the first Sunday of the month)",
}
_PERIOD_WORD = {"daily": "today", "weekly": "this week", "monthly": "this month"}


def _check_issue(issue: Issue) -> None:
    if issue.kind not in _ISSUE_HEADINGS:
        raise ValueError(f"unknown issue kind {issue.kind!r}")
    if issue.cadence not in _CADENCE_PHRASE:
        raise ValueError(f"unknown cadence {issue.cadence!r}")


def _issue_label(issue: Issue) -> str:
    if issue.kind == "welcome":
        return ""
    label = _clean(issue.label)
    if not label and issue.kind == "daily":
        return _day_label(issue.send_date)
    return label


def _valid_email(addr: str | None) -> str | None:
    a = (addr or "").strip()
    return a if _EMAIL.match(a) else None


def _issue_context(issue: Issue) -> dict:
    _check_issue(issue)
    sections = _issue_sections(issue.items)
    shown = sum(len(s.items) for s in sections)
    kind, cadence = issue.kind, issue.cadence

    intro = empty = next_line = ""
    admin_email = None
    if shown:
        if kind == "welcome":
            intro = ("Here are the best items of the past week for your topics. "
                     f"From now on you'll get the {_CADENCE_PHRASE[cadence]}.")
        preheader = f"{shown} {'item' if shown == 1 else 'items'} for your topics"
    elif kind == "welcome":
        empty = "Nothing matched your topics in the past week."
        if issue.next_issue is not None:
            next_line = f"Your first {cadence} issue arrives {_day_label(issue.next_issue)}."
        preheader = f"{empty} {next_line}".strip()
    else:
        empty = f"Nothing matched your topics {_PERIOD_WORD[kind]}."
        if kind in ("weekly", "monthly"):
            admin_email = _valid_email(issue.admin_email)
        preheader = empty

    topics = [t for t in (_clean(x) for x in issue.topic_labels) if t]
    footer = f"You're receiving the {cadence} SAS digest"
    footer += f" for: {', '.join(topics)}." if topics else "."
    return {
        "title": issue_subject(issue),
        "heading": _ISSUE_HEADINGS[kind],
        "label": _issue_label(issue),
        "intro": intro,
        "preheader": preheader,
        "sections": sections,
        "shown": shown,
        "empty": empty,
        "next_line": next_line,
        "admin_email": admin_email,
        "footer": footer,
        "attribution": "Descriptions written by Claude" if shown else "",
    }


def issue_subject(issue: Issue) -> str:
    _check_issue(issue)
    n = len(issue.items)
    if issue.kind == "welcome":
        base = _ISSUE_HEADINGS["welcome"]
        return f"{base} · {n} {'pick' if n == 1 else 'picks'}" if n else base
    parts = [_ISSUE_HEADINGS[issue.kind]]
    label = _issue_label(issue)
    if label:
        parts.append(label)
    if n:
        parts.append(f"{n} new")
    else:
        parts.append("nothing new" if issue.kind == "daily" else "nothing new for your topics")
    return " · ".join(parts)


def render_issue(issue: Issue) -> tuple[str, str]:
    """Return (html, text) for one subscriber's issue."""
    ctx = _issue_context(issue)
    html = _env.get_template("issue.html.j2").render(**ctx)
    text = _env.get_template("issue.txt.j2").render(**ctx)
    return html, text


# ---------------------------------------------------------------- admin health email

_COUNT_ORDER = ("subscribers", "due", "sent", "empty", "failed")


@dataclass
class _LineSection:
    title: str
    lines: list[str]


def _admin_issue_count(r: AdminReport) -> int:
    return len(r.alerts) + len(r.problems) + len(r.failed) + (1 if r.subscribers_error else 0)


def _counts_line(counts) -> str:
    keys = [k for k in _COUNT_ORDER if k in counts]
    keys += sorted(k for k in counts if k not in _COUNT_ORDER)
    bits = []
    for k in keys:
        n = counts[k]
        bits.append(f"{n} {'subscriber' if k == 'subscribers' and n == 1 else _clean(k)}")
    return " · ".join(bits)


def _admin_alert_line(a: SourceAlert) -> str:
    v = _alert_view(a)
    return f"{v['headline']}: {v['detail']}" if v["detail"] else v["headline"]


def _admin_sections(r: AdminReport) -> list[_LineSection]:
    sections: list[_LineSection] = []
    if r.subscribers_error:
        sections.append(_LineSection(
            "Subscriber source",
            [f"Could not read the subscribers: {_clean(r.subscribers_error)}"]))
    if r.failed:
        sections.append(_LineSection(
            "Failed sends", [f"{_clean(pid)}: {_clean(err)}" for pid, err in r.failed]))
    if r.problems:
        sections.append(_LineSection(
            "Subscriber record problems", [_clean(p) for p in r.problems]))
    if r.alerts:
        sections.append(_LineSection(
            "Source alerts", [_admin_alert_line(a) for a in r.alerts]))
    return sections


def admin_subject(report: AdminReport) -> str:
    n = _admin_issue_count(report)
    return f"SAS digest health · {_day_label(report.run_date)} · {n} {'issue' if n == 1 else 'issues'}"


def render_admin(report: AdminReport) -> tuple[str, str]:
    """Return (html, text) for the admin health email."""
    ctx = {
        "title": admin_subject(report),
        "heading": "SAS digest health",
        "label": _day_label(report.run_date),
        "counts_line": _counts_line(report.counts),
        "sections": _admin_sections(report),
        "run_id": report.run_id,
    }
    html = _env.get_template("admin.html.j2").render(**ctx)
    text = _env.get_template("admin.txt.j2").render(**ctx)
    return html, text
