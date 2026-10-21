"""The subscriber send calendar: which issue (if any) a subscriber is due today. Pure, no I/O.

Calendar rules (Asia/Jerusalem):

- Issues go out only Sunday to Thursday. Fetching and scoring still run every day.
- ``daily``: every Sunday to Thursday. Each day is its own period.
- ``weekly``: every Sunday. A period runs from a Sunday to the Saturday after it.
- ``monthly``: the first Sunday of the month. A period runs from that Sunday to the day before
  the next month's first Sunday, so the 1st to the 5th of a month whose first Sunday is later
  still belong to the previous month's period (e.g. 2026-12-01..05 belong to the period that
  started on Sun 2026-11-01).
- A failed or missed send is caught up on a later send day of the same period (e.g. a weekly
  issue on Monday). The caller records one decision per period, keyed by ``period_key``.
- A new subscriber's first issue is a one-time "welcome" on the next send-day run, built with
  the welcome rules over the last 7 days (ignoring the sign-up time). It counts as that period's
  issue, so its ``period_key`` is the subscriber's cadence period.

Why periods use local *dates*: a period is a calendar notion ("the week of 18 Oct"), so its
identity must come from the local calendar day, never from a UTC date or from datetime
arithmetic. The run is scheduled in UTC and Israel's offset changes twice a year: on Sun
2026-10-25 Israel goes back from UTC+3 to UTC+2 (02:00 IDT becomes 01:00 IST), so the same cron
instant lands an hour earlier on the local clock, and an instant such as 2026-10-24 21:30Z is
already Sunday 25 Oct locally while still Saturday in UTC. Convert the run instant once with
``local_date(now)`` (``now.astimezone(TZ).date()``) and pass that ``date`` around; everything
here does whole-day arithmetic on dates, which a 23- or 25-hour day cannot shift. Only the
item window (``IssueSpec.window_start``) is an instant, in UTC, because it bounds
``items.first_seen_at``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Jerusalem")
CADENCES = ("daily", "weekly", "monthly")
ISSUE_KINDS = ("welcome", "daily", "weekly", "monthly")

# Same style as digest.compose._day_label ("Sun 25 Oct"); duplicated to keep this module standalone.
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July",
                "August", "September", "October", "November", "December")

_SUNDAY = 6  # date.weekday()
_FRIDAY = 4
_KEY_PREFIX = {"daily": "d", "weekly": "w", "monthly": "m"}


@dataclass(frozen=True)
class CadenceRules:
    cap: int             # most items shown in one issue
    per_source_cap: int  # most items shown from one source
    min_score: int       # lowest subscriber score (1..3) that may be shown
    max_age: timedelta   # how far back items may have been first seen


RULES: Mapping[str, CadenceRules] = MappingProxyType({
    "welcome": CadenceRules(cap=8, per_source_cap=3, min_score=2, max_age=timedelta(days=7)),
    "daily": CadenceRules(cap=8, per_source_cap=3, min_score=1, max_age=timedelta(days=7)),
    "weekly": CadenceRules(cap=10, per_source_cap=4, min_score=2, max_age=timedelta(days=14)),
    "monthly": CadenceRules(cap=15, per_source_cap=6, min_score=2, max_age=timedelta(days=45)),
})


@dataclass(frozen=True)
class IssueSpec:
    kind: str                # one of ISSUE_KINDS
    period_key: str          # period_key(cadence, local_today), also for a welcome
    label: str               # content_label(kind, local_today)
    window_start: datetime   # UTC lower bound on items.first_seen_at
    rules: CadenceRules


def _check_cadence(cadence: str) -> None:
    if cadence not in CADENCES:
        raise ValueError(f"unknown cadence {cadence!r}; expected one of {', '.join(CADENCES)}")


def _check_date(d: date) -> None:
    # datetime is a date subclass; a UTC datetime here is exactly the wrong-local-day bug.
    if isinstance(d, datetime) or not isinstance(d, date):
        raise TypeError(f"expected a local date, got {type(d).__name__}")


def _check_aware(name: str, dt: datetime) -> None:
    if not isinstance(dt, datetime):
        raise TypeError(f"{name} must be a datetime, got {type(dt).__name__}")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")


def local_date(now: datetime) -> date:
    """The Asia/Jerusalem calendar date of the instant `now` (tz-aware)."""
    _check_aware("now", now)
    return now.astimezone(TZ).date()


def is_send_day(d: date) -> bool:
    """Sunday to Thursday."""
    _check_date(d)
    return d.weekday() == _SUNDAY or d.weekday() < _FRIDAY


def _sunday_on_or_before(d: date) -> date:
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _first_sunday(year: int, month: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(_SUNDAY - first.weekday()) % 7)


def _prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _next_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def period_start(cadence: str, d: date) -> date:
    """First local date of the `cadence` period containing `d`."""
    _check_cadence(cadence)
    _check_date(d)
    if cadence == "daily":
        return d
    if cadence == "weekly":
        return _sunday_on_or_before(d)
    start = _first_sunday(d.year, d.month)
    if d >= start:
        return start
    return _first_sunday(*_prev_month(d.year, d.month))


def period_key(cadence: str, d: date) -> str:
    """'d:YYYY-MM-DD' | 'w:YYYY-MM-DD' | 'm:YYYY-MM-DD', dated by the period's start."""
    start = period_start(cadence, d)  # validates cadence and d
    return f"{_KEY_PREFIX[cadence]}:{start.isoformat()}"


def _day_label(d: date) -> str:
    return f"{_WEEKDAYS[d.weekday()]} {d.day} {_MONTHS[d.month - 1]}"


def content_label(kind: str, d: date) -> str:
    """What an issue sent on local date `d` covers, for the subject and heading.

    daily "Sun 25 Oct"; weekly "week of 18 Oct" (the previous full week, Sunday-dated);
    monthly "November" (the month of the previous monthly period); welcome "".
    """
    if kind not in ISSUE_KINDS:
        raise ValueError(f"unknown issue kind {kind!r}; expected one of {', '.join(ISSUE_KINDS)}")
    _check_date(d)
    if kind == "welcome":
        return ""
    if kind == "daily":
        return _day_label(d)
    if kind == "weekly":
        prev = period_start("weekly", d) - timedelta(days=7)
        return f"week of {prev.day} {_MONTHS[prev.month - 1]}"
    prev = period_start("monthly", period_start("monthly", d) - timedelta(days=1))
    return _MONTH_NAMES[prev.month - 1]


def next_send_date(cadence: str, d: date) -> date:
    """First local date after `d` on which a regular issue of `cadence` is due."""
    _check_cadence(cadence)
    _check_date(d)
    if cadence == "daily":
        nxt = d + timedelta(days=1)
        while not is_send_day(nxt):
            nxt += timedelta(days=1)
        return nxt
    if cadence == "weekly":
        return d + timedelta(days=(_SUNDAY - d.weekday()) % 7 or 7)
    start = _first_sunday(d.year, d.month)
    if start > d:
        return start
    return _first_sunday(*_next_month(d.year, d.month))


def issue_spec(cadence: str, created_at: datetime, local_today: date, now: datetime, *,
               is_new: bool, has_issue: bool) -> IssueSpec | None:
    """The issue a subscriber is due on `local_today`, or None.

    None when `local_today` is not a send day or this period is already decided (`has_issue`).
    A new subscriber gets a welcome over the last RULES['welcome'].max_age, whatever their
    sign-up time; otherwise the window starts at the later of sign-up and now - max_age.
    Arguments are validated before anything else, so a bad cadence or a naive datetime raises
    ValueError on every day.
    """
    _check_cadence(cadence)
    _check_aware("created_at", created_at)
    _check_aware("now", now)
    _check_date(local_today)
    if not is_send_day(local_today) or has_issue:
        return None
    kind = "welcome" if is_new else cadence
    rules = RULES[kind]
    now_utc = now.astimezone(timezone.utc)
    window_start = now_utc - rules.max_age
    if not is_new:
        window_start = max(created_at.astimezone(timezone.utc), window_start)
    return IssueSpec(
        kind=kind,
        period_key=period_key(cadence, local_today),
        label=content_label(kind, local_today),
        window_start=window_start,
        rules=rules,
    )
