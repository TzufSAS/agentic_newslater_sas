"""Parse the date strings produced by the legacy scrapers into tz-aware UTC datetimes."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone

# Left-to-right / right-to-left marks that SAS Communities wraps around absolute dates.
_BIDI_MARKS = dict.fromkeys(map(ord, "‎‏‪‫‬‭‮"), None)

_UNIT_SECONDS = {
    "second": 1,
    "minute": 60,
    "hour": 3600,
    "day": 86400,
    "week": 7 * 86400,
    "month": 30 * 86400,
    "year": 365 * 86400,
}

_RELATIVE_RE = re.compile(
    r"(?<![\w-])(\d+|an?)\s*(second|minute|hour|day|week|month|year)s?\b(?:\s+ago)?",
    re.IGNORECASE,
)
_MDY_RE = re.compile(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{4})$")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_NAME_FORMATS = ("%B %d, %Y", "%b %d, %Y", "%B %d %Y", "%b %d %Y")

# Hebrew forms seen on YouTube with a Hebrew UI (mirrors youtube_scraper._parse_relative_days).
_HE_DAYS_RE = re.compile(r"לפני\s+(\d+)\s+(?:ימים|יום)")
_HE_HOURS_RE = re.compile(r"לפני\s+(\d+)\s+(?:שעות|שעה)")


def _noon_utc(d: date) -> datetime:
    """Date-only values map to 12:00 UTC so no timezone conversion shifts the day."""
    return datetime.combine(d, time(12, 0), tzinfo=timezone.utc)


def _parse_absolute(t: str) -> datetime | None:
    if _ISO_DATE_RE.match(t):
        try:
            return _noon_utc(date.fromisoformat(t))
        except ValueError:
            return None
    if re.match(r"^\d{4}-\d{2}-\d{2}[T ]", t):
        try:
            dt = datetime.fromisoformat(t.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    m = _MDY_RE.match(t)
    if m:
        try:
            return _noon_utc(date(int(m.group(3)), int(m.group(1)), int(m.group(2))))
        except ValueError:
            return None
    for fmt in _MONTH_NAME_FORMATS:
        try:
            return _noon_utc(datetime.strptime(t, fmt).date())
        except ValueError:
            continue
    return None


def _parse_relative(t: str, now: datetime) -> datetime | None:
    low = t.lower()
    if "just now" in low or "moment ago" in low or low in {"now", "today"}:
        return now
    if "yesterday" in low or "אתמול" in t:
        return now - timedelta(days=1)

    m = _RELATIVE_RE.search(low)
    if m:
        qty = 1 if m.group(1) in ("a", "an") else int(m.group(1))
        return now - timedelta(seconds=qty * _UNIT_SECONDS[m.group(2)])

    m = _HE_DAYS_RE.search(t)
    if m:
        return now - timedelta(days=int(m.group(1)))
    m = _HE_HOURS_RE.search(t)
    if m:
        return now - timedelta(hours=int(m.group(1)))
    if "לפני יומיים" in t:
        return now - timedelta(days=2)
    if "לפני יום" in t:
        return now - timedelta(days=1)
    if "לפני שעה" in t:
        return now - timedelta(hours=1)
    if "לפני דקות" in t or "לפני שניות" in t or "לפני דקה" in t:
        return now
    return None


def parse_legacy_date(text: str, now: datetime) -> datetime | None:
    """Parse a scraper date string; return a tz-aware UTC datetime or None.

    Absolute date-only values ("February 7, 2026", "2026-02-07", "02-07-2026") become
    12:00 UTC of that date. Relative values ("3 days ago", "yesterday", "לפני יומיים")
    are subtracted from ``now`` (months = 30 days, years = 365 days).
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if not text:
        return None
    t = " ".join(text.translate(_BIDI_MARKS).split())
    if not t:
        return None
    now = now.astimezone(timezone.utc)
    return _parse_absolute(t) or _parse_relative(t, now)
