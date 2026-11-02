"""Data model handed to the composer: subscriber issues, the admin report, source alerts and
subscription changes."""

from __future__ import annotations

from dataclasses import dataclass, field
from collections.abc import Mapping
from datetime import date, datetime
from typing import Literal


@dataclass(frozen=True)
class SourceAlert:
    source_id: str
    source_name: str
    # "enrichment" = the Claude step failed for some items (source_id "claude")
    kind: Literal["failed", "silent", "degraded", "enrichment"]
    detail: str  # e.g. "HTTPError: 503", "no new items for 16 days", "Summaries unavailable for 3 items: …"


@dataclass(frozen=True)
class IssueItem:
    """One selected item of a subscriber issue (shared Claude output, already scored for them).
    description, reason and group_label are in the issue's language (English when an item has
    no Hebrew text yet); title, source_name and author stay as the source wrote them."""

    title: str
    url: str
    source_name: str
    published_at: datetime | None
    author: str
    description: str
    reason: str
    score: int  # the subscriber's best score over their topics, 1..3
    group_label: str  # section heading; the catch-all group is always shown last
    is_other: bool = False  # the item is in the catch-all group (taxonomy OTHER_GROUP)


@dataclass(frozen=True)
class Issue:
    """One email for one subscriber."""

    kind: str  # welcome | daily | weekly | monthly
    cadence: str  # the subscriber's cadence (daily | weekly | monthly)
    send_date: date  # local date
    label: str  # schedule.content_label(...)
    items: tuple[IssueItem, ...]  # selected, display order
    topic_labels: tuple[str, ...]  # Taxonomy.summarize(subscriber.choices), in the issue's language
    next_issue: date | None = None  # welcome only: schedule.next_send_date(cadence, send_date)
    admin_email: str | None = None  # empty weekly/monthly: the "write to <admin> to add topics" mailto
    lang: str = "en"  # the subscriber's email language: en | he (Hebrew is laid out right-to-left)


@dataclass(frozen=True)
class SubscriptionChange:
    """A subscriber record that changed since the last admin email (``subscribers.changes_since``).

    ``email`` is the one deliberate exception to the address rule: the admin chose to see who
    signed up, changed or cancelled, so the admin email names them by address. It goes only into
    the message sent to ADMIN_EMAIL: never into ``repr()``, logs, the DB, run stats, exception
    text or out/ files (``deliver.send_admin`` scrubs it from its copies)."""

    # new: created_at after the cut-off; cancelled: inactive and updated_at after it; updated:
    # active, updated_at after it and created before it (an edit or a resubscribe: without a
    # snapshot of the old record the two look the same)
    kind: Literal["new", "updated", "cancelled"]
    at: datetime  # created_at for "new", else updated_at (tz-aware UTC)
    uid: str
    email: str | None = field(default=None, repr=False)  # None: an inactive record without a valid address
    # The current settings; not given for "cancelled".
    cadence: str | None = None
    lang: str | None = None
    topics: tuple[str, ...] = ()  # the chosen ids (Subscriber.choices)


@dataclass(frozen=True)
class AdminReport:
    """The operator's health email: source alerts, subscriber-side problems and subscription
    changes. Problems and failed sends name a uid or profile_id, never an address; the changes
    are the one place a subscriber's address appears (see SubscriptionChange)."""

    run_date: date
    run_id: int
    alerts: tuple[SourceAlert, ...]
    problems: tuple[str, ...]  # subscriber-record problems, by uid/profile_id
    failed: tuple[tuple[str, str], ...]  # (profile_id, error) of subscriber sends that failed
    subscribers_error: str | None  # the subscriber source could not be read
    counts: Mapping[str, int]  # e.g. {"subscribers": n, "due": n, "sent": n, "empty": n, "failed": n}
    changes: tuple[SubscriptionChange, ...] = ()  # oldest first
    changes_since: datetime | None = None  # the cut-off the changes were found against
