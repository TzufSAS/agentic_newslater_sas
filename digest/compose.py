"""Render a subscriber Issue or an AdminReport to (html, text).

All item text originates from scraped pages and is untrusted:
  * HTML is rendered through a Jinja environment with autoescaping on.
  * Only http(s) URLs are ever emitted as links; anything else is dropped and
    the title is shown as plain text.
  * Raw scraped snippets are never rendered (the model has no such field).
  * Whitespace in every text field is collapsed, so a title cannot inject
    extra lines into the plain-text version.

Subscriber issues (`render_issue`) and the admin health email (`render_admin`)
follow the same rules and share row macros / a page layout. Every issue's footer
links to the subscription page (SUBSCRIPTION_URL), where the reader changes their
topics, cadence or language, or unsubscribes.

Addresses: an issue holds none of the subscriber's own. The admin email names the
subscribers in its list of subscription changes by address (the admin chose that;
only ADMIN_EMAIL receives it), see models.SubscriptionChange.
"""

from __future__ import annotations

import re
import textwrap
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from jinja2 import Environment, PackageLoader, StrictUndefined, select_autoescape

from digest.models import AdminReport, Issue, IssueItem, SourceAlert, SubscriptionChange
from digest.schedule import period_start

TZ = ZoneInfo("Asia/Jerusalem")
TEXT_WIDTH = 72
# The subscription page (web/): readers sign in there by email link to change their topics,
# cadence or language, or to unsubscribe. Linked from every issue's footer.
SUBSCRIPTION_URL = "https://sas-digest-subscribe.web.app"

_WS = re.compile(r"\s+")
_HEBREW = re.compile(r"[\u0590-\u05FF]")
RLM = "\u200f"  # RIGHT-TO-LEFT MARK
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


# ---------------------------------------------------------------- per-language strings

@dataclass(frozen=True)
class _Strings:
    """Every fixed string of a subscriber issue in one language. The admin email is English only."""

    lang: str  # <html lang>
    rtl: bool  # laid out right-to-left
    weekdays: tuple[str, ...]  # Monday first (date.weekday())
    months: tuple[str, ...]  # as used in dates ("25 Oct", "25 באוקטובר")
    short_date: str  # {day} {month}
    day_label: str  # {weekday} {day} {month}
    headings: Mapping[str, str]  # by issue kind; also the subject's first part
    # What the subscriber is told about when the regular issues arrive (welcome intro).
    cadence_phrase: Mapping[str, str]
    intro: str  # {cadence_phrase}
    preheader_items: Callable[[int], str]
    welcome_empty: str
    first_issue: Mapping[str, str]  # by cadence; {day} is a day_label
    period_empty: Mapping[str, str]  # by kind (daily | weekly | monthly)
    want_more: tuple[str, str]  # text before and after the admin address
    top_picks: str
    other: str  # the catch-all section title when an item has no group label
    untitled: str
    by: str  # {author}
    why: str
    footer: Mapping[str, str]  # by cadence
    footer_topics: str  # {topics}; appended to the footer
    footer_end: str  # appended to the footer when there are no topics
    manage: str  # the footer line that links to the subscription page (the link follows it)
    attribution: str
    subject_picks: Callable[[int], str]  # welcome
    subject_new: Callable[[int], str]  # regular issues
    subject_nothing: Mapping[str, str]  # by kind (daily | weekly | monthly)


_CADENCES = ("daily", "weekly", "monthly")

_EN = _Strings(
    lang="en",
    rtl=False,
    weekdays=("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    months=("Jan", "Feb", "Mar", "Apr", "May", "Jun",
            "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"),
    short_date="{day} {month}",
    day_label="{weekday} {day} {month}",
    headings={
        "welcome": "Welcome to the SAS digest",
        "daily": "SAS digest",
        "weekly": "SAS weekly digest",
        "monthly": "SAS monthly digest",
    },
    cadence_phrase={
        "daily": "daily digest (Sunday to Thursday mornings)",
        "weekly": "weekly digest (Sunday mornings)",
        "monthly": "monthly digest (on the first Sunday of the month)",
    },
    intro=("Here are the best items of the past week for your topics. "
           "From now on you'll get the {cadence_phrase}."),
    preheader_items=lambda n: f"{n} {'item' if n == 1 else 'items'} for your topics",
    welcome_empty="Nothing matched your topics in the past week.",
    first_issue={c: f"Your first {c} issue arrives {{day}}." for c in _CADENCES},
    period_empty={
        "daily": "Nothing matched your topics today.",
        "weekly": "Nothing matched your topics this week.",
        "monthly": "Nothing matched your topics this month.",
    },
    want_more=("Want more? Write to ", " to add topics."),
    top_picks="Top picks",
    other="Other",
    untitled="(untitled)",
    by="by {author}",
    why="Why it matters:",
    footer={c: f"You're receiving the {c} SAS digest" for c in _CADENCES},
    footer_topics=" for: {topics}.",
    footer_end=".",
    manage="Change your topics or frequency, or unsubscribe:",
    attribution="Descriptions written by Claude",
    subject_picks=lambda n: f"{n} {'pick' if n == 1 else 'picks'}",
    subject_new=lambda n: f"{n} new",
    subject_nothing={
        "daily": "nothing new",
        "weekly": "nothing new for your topics",
        "monthly": "nothing new for your topics",
    },
)

# Addresses the reader in the plural, like the subscription page.
_HE = _Strings(
    lang="he",
    rtl=True,
    weekdays=("יום ב׳", "יום ג׳", "יום ד׳", "יום ה׳", "יום ו׳", "שבת", "יום א׳"),
    months=("ינואר", "פברואר", "מרץ", "אפריל", "מאי", "יוני",
            "יולי", "אוגוסט", "ספטמבר", "אוקטובר", "נובמבר", "דצמבר"),
    short_date="{day} ב{month}",
    day_label="{weekday}, {day} ב{month}",
    headings={
        "welcome": "ברוכים הבאים לעדכוני SAS",
        "daily": "עדכוני SAS",
        "weekly": "עדכוני SAS השבועיים",
        "monthly": "עדכוני SAS החודשיים",
    },
    cadence_phrase={
        "daily": "עדכון יומי בימים א׳–ה׳ בבוקר",
        "weekly": "עדכון שבועי כל יום ראשון בבוקר",
        "monthly": "עדכון חודשי ביום ראשון הראשון בכל חודש",
    },
    intro=("ריכזנו כאן את הפריטים הבולטים מהשבוע האחרון בנושאים שבחרתם. "
           "מעכשיו תקבלו {cadence_phrase}."),
    preheader_items=lambda n: ("פריט אחד" if n == 1 else f"{n} פריטים") + " בנושאים שבחרתם",
    welcome_empty="בשבוע האחרון לא מצאנו שום דבר חדש בנושאים שבחרתם.",
    first_issue={
        "daily": "העדכון היומי הראשון יגיע ב{day}.",
        "weekly": "העדכון השבועי הראשון יגיע ב{day}.",
        "monthly": "העדכון החודשי הראשון יגיע ב{day}.",
    },
    period_empty={
        "daily": "היום לא מצאנו שום דבר חדש בנושאים שבחרתם.",
        "weekly": "השבוע לא מצאנו שום דבר חדש בנושאים שבחרתם.",
        "monthly": "החודש לא מצאנו שום דבר חדש בנושאים שבחרתם.",
    },
    want_more=("רוצים עוד? כתבו אל ", " כדי להוסיף נושאים."),
    top_picks="מומלצים במיוחד",
    other="שונות",
    untitled="(ללא כותרת)",
    by="מאת {author}",
    why="למה זה חשוב:",
    footer={
        "daily": "המייל הזה נשלח אליכם כי נרשמתם לעדכוני SAS בתדירות יומית",
        "weekly": "המייל הזה נשלח אליכם כי נרשמתם לעדכוני SAS בתדירות שבועית",
        "monthly": "המייל הזה נשלח אליכם כי נרשמתם לעדכוני SAS בתדירות חודשית",
    },
    footer_topics=", בנושאים: {topics}.",
    footer_end=".",
    manage="לשינוי הנושאים או התדירות, או לביטול ההרשמה:",
    attribution="התיאורים נכתבו על ידי Claude",
    subject_picks=lambda n: "המלצה אחת" if n == 1 else f"{n} המלצות",
    subject_new=lambda n: "חדש אחד" if n == 1 else f"{n} חדשים",
    subject_nothing={
        "daily": "אין חדש",
        "weekly": "אין חדש בנושאים שבחרתם",
        "monthly": "אין חדש בנושאים שבחרתם",
    },
)

_STRINGS = {"en": _EN, "he": _HE}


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


def _day_month(d: date, s: _Strings = _EN) -> str:
    return s.short_date.format(day=d.day, month=s.months[d.month - 1])


def _short_date(dt: datetime | None, s: _Strings = _EN) -> str:
    return _day_month(_local(dt), s) if dt is not None else ""


def _day_label(d: date, s: _Strings = _EN) -> str:
    return s.day_label.format(weekday=s.weekdays[d.weekday()], day=d.day, month=s.months[d.month - 1])


def _text_dir(text: str) -> str:
    """"rtl" for text with any Hebrew in it, else "ltr". Hebrew item text often opens with an
    English name ("SAS Viya …"), so the first strong character would guess wrong; and computing
    it here instead of dir="auto" also works in Outlook desktop, which ignores "auto"."""
    return "rtl" if _HEBREW.search(text) else "ltr"


def _newest_key(it: IssueItem):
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
    # Direction of each text block; only a right-to-left issue marks them up.
    title_dir: str = "ltr"
    description_dir: str = "ltr"
    reason_dir: str = "ltr"


@dataclass
class _Section:
    title: str
    items: list[_ItemView] = field(default_factory=list)
    accent: bool = False  # "Top picks" gets a highlighted heading


def _meta_line(it: IssueItem, s: _Strings, *, show_source: bool) -> str:
    bits = []
    if show_source:
        bits.append(_clean(it.source_name))
    date_s = _short_date(it.published_at, s)
    if date_s:
        bits.append(date_s)
    author = _clean(it.author)
    if author:
        bits.append(s.by.format(author=author))
    return " · ".join(bits)


def _issue_item_view(it: IssueItem, s: _Strings) -> _ItemView:
    title = _clean(it.title) or s.untitled
    description, reason = _clean(it.description), _clean(it.reason)
    return _ItemView(
        title=title,
        url=safe_url(it.url),
        meta=_meta_line(it, s, show_source=True),
        topic=_clean(it.group_label),
        description=description,
        reason=reason,
        title_dir=_text_dir(title),
        description_dir=_text_dir(description),
        reason_dir=_text_dir(reason),
    )


def _issue_sections(items: tuple[IssueItem, ...], s: _Strings = _EN) -> list[_Section]:
    """Top picks (score 3) first, then one section per group_label; the catch-all last."""
    sections: list[_Section] = []
    top = sorted((i for i in items if i.score >= 3), key=_newest_key)
    if top:
        sections.append(_Section(
            s.top_picks, [_issue_item_view(i, s) for i in top], accent=True))

    by_group: dict[str, list[IssueItem]] = {}
    for it in items:
        if it.score < 3:
            by_group.setdefault(_clean(it.group_label) or s.other, []).append(it)

    def is_other(g: str) -> bool:
        # is_other is the real flag; the label match covers items built before it existed.
        return (any(i.is_other for i in by_group[g])
                or g.lower() in (_EN.other.lower(), s.other.lower()))

    # Groups: best score in the group first, then bigger groups, then name; the catch-all last.
    order = sorted(by_group, key=lambda g: (
        is_other(g),
        -max(i.score for i in by_group[g]),
        -len(by_group[g]),
        g.lower(),
    ))
    for g in order:
        grp = sorted(by_group[g], key=lambda i: (-i.score,) + _newest_key(i))
        sections.append(_Section(g, [_issue_item_view(i, s) for i in grp]))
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


# ---------------------------------------------------------------- subscriber issues

def _check_issue(issue: Issue) -> _Strings:
    if issue.kind not in _EN.headings:
        raise ValueError(f"unknown issue kind {issue.kind!r}")
    if issue.cadence not in _CADENCES:
        raise ValueError(f"unknown cadence {issue.cadence!r}")
    if issue.lang not in _STRINGS:
        raise ValueError(f"unknown language {issue.lang!r}")
    return _STRINGS[issue.lang]


def _he_content_label(kind: str, d: date) -> str:
    """The Hebrew counterpart of schedule.content_label: "יום א׳, 25 באוקטובר",
    "שבוע 18–24 באוקטובר" (the previous full week), "אוקטובר" (the previous monthly period)."""
    if kind == "daily":
        return _day_label(d, _HE)
    if kind == "weekly":
        start = period_start("weekly", d) - timedelta(days=7)
        end = start + timedelta(days=6)
        if start.month == end.month:
            return f"שבוע {start.day}–{_day_month(end, _HE)}"
        return f"שבוע {_day_month(start, _HE)} – {_day_month(end, _HE)}"
    prev = period_start("monthly", period_start("monthly", d) - timedelta(days=1))
    return _HE.months[prev.month - 1]


def _issue_label(issue: Issue, s: _Strings = _EN) -> str:
    if issue.kind == "welcome":
        return ""
    if s is _HE:
        # Issue.label comes from schedule.content_label, which is English.
        return _he_content_label(issue.kind, issue.send_date)
    label = _clean(issue.label)
    if not label and issue.kind == "daily":
        return _day_label(issue.send_date)
    return label


def _valid_email(addr: str | None) -> str | None:
    a = (addr or "").strip()
    return a if _EMAIL.match(a) else None


def _issue_context(issue: Issue) -> dict:
    s = _check_issue(issue)
    sections = _issue_sections(issue.items, s)
    shown = sum(len(sec.items) for sec in sections)
    kind, cadence = issue.kind, issue.cadence

    intro = empty = next_line = ""
    admin_email = None
    if shown:
        if kind == "welcome":
            intro = s.intro.format(cadence_phrase=s.cadence_phrase[cadence])
        preheader = s.preheader_items(shown)
    elif kind == "welcome":
        empty = s.welcome_empty
        if issue.next_issue is not None:
            next_line = s.first_issue[cadence].format(day=_day_label(issue.next_issue, s))
        preheader = f"{empty} {next_line}".strip()
    else:
        empty = s.period_empty[kind]
        if kind in ("weekly", "monthly"):
            admin_email = _valid_email(issue.admin_email)
        preheader = empty

    topics = [t for t in (_clean(x) for x in issue.topic_labels) if t]
    footer = s.footer[cadence]
    footer += s.footer_topics.format(topics=", ".join(topics)) if topics else s.footer_end
    return {
        "lang": s.lang,
        "rtl": s.rtl,
        "why": s.why,
        "want_more": s.want_more,
        "title": issue_subject(issue),
        "heading": s.headings[kind],
        "label": _issue_label(issue, s),
        "intro": intro,
        "preheader": preheader,
        "sections": sections,
        "shown": shown,
        "empty": empty,
        "next_line": next_line,
        "admin_email": admin_email,
        "footer": footer,
        "manage": s.manage,
        "manage_url": SUBSCRIPTION_URL,
        "manage_label": SUBSCRIPTION_URL.split("://", 1)[-1].rstrip("/"),
        "attribution": s.attribution if shown else "",
    }


def issue_subject(issue: Issue) -> str:
    s = _check_issue(issue)
    n = len(issue.items)
    if issue.kind == "welcome":
        base = s.headings["welcome"]
        return f"{base} · {s.subject_picks(n)}" if n else base
    parts = [s.headings[issue.kind]]
    label = _issue_label(issue, s)
    if label:
        parts.append(label)
    parts.append(s.subject_new(n) if n else s.subject_nothing[issue.kind])
    return " · ".join(parts)


def _mark_rtl_lines(text: str) -> str:
    """Plain text has no markup, and mail clients pick each line's direction from its first
    strong character. Hebrew lines often open with an English name ("SAS Blogs · 13 באוקטובר"),
    which would lay the whole line out left-to-right and scramble it, so every line with Hebrew
    in it starts with a RIGHT-TO-LEFT MARK. Lines without Hebrew (titles, URLs, English
    fallback text) are left alone and stay left-to-right."""
    return "\n".join(RLM + ln if _HEBREW.search(ln) else ln for ln in text.split("\n"))


def render_issue(issue: Issue) -> tuple[str, str]:
    """Return (html, text) for one subscriber's issue."""
    ctx = _issue_context(issue)
    html = _env.get_template("issue.html.j2").render(**ctx)
    text = _env.get_template("issue.txt.j2").render(**ctx)
    if ctx["rtl"]:
        text = _mark_rtl_lines(text)
    return html, text


# ---------------------------------------------------------------- admin health email

_COUNT_ORDER = ("subscribers", "due", "sent", "empty", "failed")
_CHANGE_LABELS = {"new": "New subscriber", "updated": "Updated settings", "cancelled": "Cancelled"}
_LANG_NAMES = {"en": "English", "he": "Hebrew"}
_MAX_CHANGE_TOPICS = 6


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


def _local_time(dt: datetime) -> str:
    """"Fri 30 Oct 07:16", in Jerusalem time."""
    local = _local(dt)
    return f"{_day_label(local.date())} {local:%H:%M}"


def _change_line(c: SubscriptionChange) -> str:
    """"Fri 30 Oct 07:16 · New subscriber: dana@example.com (daily, Hebrew; topics: cloud, sas-ram)".
    A cancellation shows no settings; an inactive record without a valid address is named by uid."""
    who = _clean(c.email) or f"subscriber {_clean(c.uid)}"
    line = f"{_local_time(c.at)} · {_CHANGE_LABELS.get(c.kind, _clean(c.kind))}: {who}"
    if c.kind == "cancelled":
        return line
    settings = [_clean(c.cadence), _LANG_NAMES.get(c.lang or "", _clean(c.lang))]
    topics = [_clean(t) for t in c.topics]
    shown = ", ".join(topics[:_MAX_CHANGE_TOPICS])
    if len(topics) > _MAX_CHANGE_TOPICS:
        shown += f" +{len(topics) - _MAX_CHANGE_TOPICS} more"
    details = ", ".join(x for x in settings if x)
    if shown:
        details += f"; topics: {shown}" if details else f"topics: {shown}"
    return f"{line} ({details})" if details else line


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
    if r.changes:
        since = f" since {_local_time(r.changes_since)}" if r.changes_since is not None else ""
        sections.append(_LineSection(
            f"Subscription changes{since}", [_change_line(c) for c in r.changes]))
    return sections


def admin_subject(report: AdminReport) -> str:
    """"SAS digest health · Sun 25 Oct · 2 issues", plus " · 3 subscription changes" when there
    are any (never an address)."""
    n = _admin_issue_count(report)
    subject = f"SAS digest health · {_day_label(report.run_date)} · {n} {'issue' if n == 1 else 'issues'}"
    if report.changes:
        k = len(report.changes)
        subject += f" · {k} subscription {'change' if k == 1 else 'changes'}"
    return subject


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
