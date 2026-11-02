"""Who gets a digest: subscriber records, their validation, and where they are read from.

A subscriber record is the document the subscription page writes (a Firestore doc keyed by the
Firebase Auth uid)::

    {email, topics: [group and/or sub-topic ids], cadence: daily|weekly|monthly,
     lang?: en|he, created_at, active, profile_id?, updated_at?}

``updated_at`` is set by the page on every edit, cancel (``active: false``) and resubscribe
(``active: true``); records from before that have none. Together with ``created_at`` it is how
the admin email finds the subscription changes since the last admin email (``changes_since``):
no snapshot of the records is kept. A bad ``updated_at`` is a problem line, never a reason to
drop a subscriber. Inactive records are never sent to; ``LoadResult.inactive`` keeps just enough
of them (uid, address, ``updated_at``) to report a cancellation.

``lang`` is the language of the subscriber's emails; a record without it (every record from
before Hebrew emails) is English.

``topics`` may also hold source filter group ids (e.g. ``github``, see digest/topics.py): they
let a gated source's items through (``Subscriber.sources``) but choose no subject, so a record
needs at least one id that selects a sub-topic.

``profile_id`` is the key everything inside the digest uses (SQLite rows, run stats, logs).
It is the record's admin-set ``profile_id`` when present, else ``"fb-"`` + a hash of the uid.
The email address exists only in memory, on ``Subscriber.email`` / ``InactiveRecord.email``,
in the To: header of the message, and (the one deliberate exception) in the admin email's list
of subscription changes, which only ADMIN_EMAIL receives: it is not part of ``repr()``, and no
exception message, problem line or log line in this module ever contains it.

Sources implement ``SubscriberSource.load``. ``FileSubscribers`` reads a YAML file (tests and
local runs); the Firestore source uses the same ``parse_records`` / ``parse_record`` /
``finalize`` pipeline, so a bad record is skipped with a problem line and never aborts the run.
"""
from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import yaml

from digest.models import SubscriptionChange
from digest.registry import _PROFILE_ID
from digest.schedule import CADENCES
from digest.send import _ADDRESS
from digest.topics import Taxonomy

ADMIN_PROFILE_ID = "_admin"  # reserved for the admin email's send rows; no subscriber may use it
LANGS = ("en", "he")  # email languages; a record without ``lang`` is "en"
HASHED_PREFIX = "fb-"

_MAX_SHOWN_IDS = 5
_MAX_ID_CHARS = 40


@dataclass(frozen=True)
class Subscriber:
    profile_id: str  # SQLite key: the record's profile_id override, else "fb-" + sha256(uid)[:16]
    uid: str  # record id (Firestore doc id = Firebase Auth uid)
    email: str = field(repr=False)  # NEVER logged or stored; repr must not show it
    topics: frozenset[str]  # expanded sub-topic ids (Taxonomy.resolve)
    choices: tuple[str, ...]  # the known ids as chosen (groups, filter groups, sub-topics), for the footer
    cadence: str  # daily | weekly | monthly
    created_at: datetime  # tz-aware, normalised to UTC
    # Gated source ids this subscriber lets through (Taxonomy.included_sources(choices)), e.g.
    # {"gh-sassoftware"} for one who chose `github`. Items of a gated source not in here are
    # never picked for them (select.pick).
    sources: frozenset[str] = frozenset()
    lang: str = "en"  # email language, one of LANGS
    # Last edit, cancel or resubscribe on the page (tz-aware, normalised to UTC); None = never,
    # or the record's value was unusable (a problem line says so).
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.profile_id, str) or not _PROFILE_ID.fullmatch(self.profile_id):
            raise ValueError("profile_id must match ^[a-z0-9][a-z0-9_-]*$ (and so can never be the reserved admin id)")
        if self.cadence not in CADENCES:
            raise ValueError(f"cadence must be one of {', '.join(CADENCES)}")
        if self.lang not in LANGS:
            raise ValueError(f"lang must be one of {', '.join(LANGS)}")
        if not isinstance(self.created_at, datetime) or self.created_at.utcoffset() is None:
            raise ValueError("created_at must be a timezone-aware datetime")
        if isinstance(self.sources, str):  # a lone source id, not a set of one-letter ids
            raise TypeError("sources must be a set of source ids, not a str")
        if self.updated_at is not None and (
            not isinstance(self.updated_at, datetime) or self.updated_at.utcoffset() is None
        ):
            raise ValueError("updated_at must be a timezone-aware datetime or None")
        object.__setattr__(self, "created_at", self.created_at.astimezone(UTC))
        if self.updated_at is not None:
            object.__setattr__(self, "updated_at", self.updated_at.astimezone(UTC))
        object.__setattr__(self, "sources", frozenset(self.sources))


@dataclass(frozen=True)
class InactiveRecord:
    """What is kept of an inactive record (``active: false``): enough to report a cancellation
    in the admin email, nothing to send to. Inactive records are not validated."""

    uid: str
    email: str | None = field(repr=False)  # None when the record has no valid address
    updated_at: datetime | None  # tz-aware UTC; None = missing or unusable


@dataclass(frozen=True)
class LoadResult:
    subscribers: tuple[Subscriber, ...]
    problems: tuple[str, ...] = ()  # one line each, naming uid / profile_id, NEVER an email address
    error: str | None = None  # the source could not be read at all (no subscriber is usable)
    # The inactive records, for the admin email's change list only: never sent to.
    inactive: tuple[InactiveRecord, ...] = ()


class SubscriberSource(Protocol):
    def load(self, taxonomy: Taxonomy) -> LoadResult: ...


def profile_id_for(uid: str, override: str | None = None) -> str:
    """The SQLite key of a subscriber: ``override`` when given, else ``"fb-" + sha256(uid)[:16]``.

    The override must match ``^[a-z0-9][a-z0-9_-]*$``, which also rules out ADMIN_PROFILE_ID.
    Raises ValueError (never echoing the override or the uid) otherwise.
    """
    if override is not None:
        if not isinstance(override, str) or not _PROFILE_ID.fullmatch(override):
            raise ValueError("profile_id must match ^[a-z0-9][a-z0-9_-]*$")
        return override
    if not isinstance(uid, str) or not uid:
        raise ValueError("uid must be a non-empty string")
    return HASHED_PREFIX + hashlib.sha256(uid.encode()).hexdigest()[:16]


def _show_ids(ids: Iterable[str]) -> str:
    """Unknown topic ids for a message: few, short, and never anything that looks like an address."""
    ids = list(ids)
    parts = []
    for raw in ids[:_MAX_SHOWN_IDS]:
        if "@" in raw:
            parts.append("<id with @>")
        else:
            parts.append(repr(raw if len(raw) <= _MAX_ID_CHARS else raw[:_MAX_ID_CHARS] + "..."))
    if len(ids) > _MAX_SHOWN_IDS:
        parts.append(f"+{len(ids) - _MAX_SHOWN_IDS} more")
    return ", ".join(parts)


def _parse_timestamp(value: Any, name: str = "created_at") -> datetime:
    """A tz-aware datetime or an ISO-8601 string with an offset -> UTC datetime. Raises
    ValueError naming the field ``name``, never echoing the value."""
    if value is None:
        raise ValueError(f"{name} is missing")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            raise ValueError(f"{name} is not an ISO-8601 timestamp with a UTC offset") from None
    if not isinstance(value, datetime):
        raise ValueError(f"{name} must be a timestamp")
    if value.utcoffset() is None:
        raise ValueError(f"{name} has no UTC offset")
    return value.astimezone(UTC)


def _parse_updated_at(data: Mapping[str, Any], warnings: list[str]) -> datetime | None:
    """The record's ``updated_at``, leniently: missing or null is None, and an unusable value is
    None plus a warning (the record itself is still fine)."""
    value = data.get("updated_at")
    if value is None:
        return None
    try:
        return _parse_timestamp(value, "updated_at")
    except ValueError as e:
        warnings.append(f"{e} (ignored)")
        return None


def parse_record(
    uid: str, data: Mapping[str, Any], taxonomy: Taxonomy
) -> tuple[Subscriber | None, list[str]]:
    """Validate one subscriber record. Returns ``(subscriber, warnings)``.

    ``subscriber`` is None for an inactive record (``active: false``; skipped silently, no
    warnings; see ``parse_inactive``). ``warnings`` are non-fatal problems, as bare reasons
    without the uid (the caller prefixes them, see ``parse_records``): topic ids the taxonomy
    doesn't know, next to ones it does (the subscriber keeps the known ones), and an unusable
    ``updated_at`` (the subscriber gets None). Pass them on to ``finalize``.

    Raises ValueError, with a message that never contains the email address, when the record is
    malformed: not a mapping, ``active`` missing or not a bool, bad or missing email (same check
    as ``digest.send``), no known topic at all, known topics that select no sub-topic (only
    source filter groups such as ``github``: "no subject topics chosen"), cadence not in
    ``CADENCES``, ``lang`` present but not in ``LANGS`` (missing or null is "en"),
    ``created_at`` not a timezone-aware datetime or an ISO-8601 string with an offset, or a
    ``profile_id`` override that doesn't match ``^[a-z0-9][a-z0-9_-]*$``.
    """
    if not isinstance(uid, str) or not uid.strip():
        raise ValueError("record id (uid) is empty")
    if not isinstance(data, Mapping):
        raise ValueError("record must be a mapping")

    active = data.get("active")
    if active is None:
        raise ValueError("active is missing")
    if not isinstance(active, bool):
        raise ValueError("active must be true or false")
    if not active:
        return None, []

    email = data.get("email")
    email = email.strip() if isinstance(email, str) else ""
    if not _ADDRESS.fullmatch(email):
        raise ValueError("email is missing or not a valid address")

    cadence = data.get("cadence")
    if not isinstance(cadence, str) or cadence not in CADENCES:
        raise ValueError(f"cadence must be one of {', '.join(CADENCES)}")

    lang = data.get("lang")
    if lang is None:
        lang = "en"
    elif not isinstance(lang, str) or lang not in LANGS:
        raise ValueError(f"lang must be one of {', '.join(LANGS)}")

    created_at = _parse_timestamp(data.get("created_at"))

    override = data.get("profile_id")
    try:
        profile_id = profile_id_for(uid, override)
    except ValueError:
        raise ValueError("profile_id must match ^[a-z0-9][a-z0-9_-]*$") from None

    raw_topics = data.get("topics")
    if raw_topics is None:
        raise ValueError("topics is missing")
    if not isinstance(raw_topics, (list, tuple)):
        raise ValueError("topics must be a list of topic ids")
    choices: dict[str, None] = {}  # known ids as chosen, in order, de-duplicated
    unknown: dict[str, None] = {}
    for raw in raw_topics:
        _, bad = taxonomy.resolve([raw])
        if bad:
            unknown.update((u, None) for u in bad)
        else:  # a sub-topic, a group, or a source filter group (known, selects no sub-topic)
            choices[raw] = None
    if not choices:
        if unknown:
            raise ValueError(f"no known topics (unknown ids: {_show_ids(unknown)})")
        raise ValueError("topics is empty")
    topics, _ = taxonomy.resolve(choices)
    if not topics:  # e.g. only `github`: a source filter adds to subjects, it is not one
        extra = f"; unknown ids: {_show_ids(unknown)}" if unknown else ""
        raise ValueError(f"no subject topics chosen (only source filters: {_show_ids(choices)}{extra})")

    warnings = [f"unknown topic ids ignored: {_show_ids(unknown)}"] if unknown else []
    updated_at = _parse_updated_at(data, warnings)
    subscriber = Subscriber(
        profile_id=profile_id,
        uid=uid,
        email=email,
        topics=topics,
        choices=tuple(choices),
        cadence=cadence,
        created_at=created_at,
        sources=taxonomy.included_sources(choices),
        lang=lang,
        updated_at=updated_at,
    )
    return subscriber, warnings


def parse_inactive(uid: str, data: Mapping[str, Any]) -> tuple[InactiveRecord, list[str]]:
    """What the admin email needs of an inactive record: ``(record, warnings)``. Never raises
    for record content: an invalid address is None (inactive records are not validated, so no
    warning) and an unusable ``updated_at`` is None plus a warning, as in ``parse_record``."""
    email = data.get("email")
    email = email.strip() if isinstance(email, str) else ""
    warnings: list[str] = []
    updated_at = _parse_updated_at(data, warnings)
    return InactiveRecord(uid, email if _ADDRESS.fullmatch(email) else None, updated_at), warnings


def finalize(
    parsed: Iterable[Subscriber], problems: Iterable[str], inactive: Iterable[InactiveRecord] = ()
) -> LoadResult:
    """Combine parsed subscribers, inactive records and the problems found so far into a
    ``LoadResult``.

    Subscribers are ordered by ``created_at`` then ``uid``. Two records with the same email
    address (case-insensitive) are one person: the oldest is kept and the other is reported by
    uid. Likewise a ``profile_id`` used twice: the oldest keeps it, the other is reported.
    Inactive records are passed through as given.
    """
    kept: list[Subscriber] = []
    by_email: dict[str, Subscriber] = {}
    by_profile: dict[str, Subscriber] = {}
    extra: list[str] = []
    for sub in sorted(parsed, key=lambda s: (s.created_at, s.uid)):
        twin = by_email.get(sub.email.lower())
        if twin is not None:
            extra.append(f"subscriber {sub.uid}: skipped, same email as the older subscriber {twin.uid}")
            continue
        owner = by_profile.get(sub.profile_id)
        if owner is not None:
            extra.append(
                f"subscriber {sub.uid}: skipped, profile_id {sub.profile_id!r} is already used "
                f"by the older subscriber {owner.uid}"
            )
            continue
        by_email[sub.email.lower()] = sub
        by_profile[sub.profile_id] = sub
        kept.append(sub)
    return LoadResult(subscribers=tuple(kept), problems=(*problems, *extra), inactive=tuple(inactive))


def parse_records(records: Iterable[tuple[str, Any]], taxonomy: Taxonomy) -> LoadResult:
    """``(uid, record)`` pairs -> ``LoadResult``: parse each, skip bad ones, then ``finalize``.

    A malformed record becomes the problem line ``"subscriber <uid>: <reason>"`` and a warning
    from ``parse_record`` / ``parse_inactive`` becomes ``"subscriber <uid>: <warning>"``. One
    bad record never stops the others.
    """
    parsed: list[Subscriber] = []
    inactive: list[InactiveRecord] = []
    problems: list[str] = []
    for uid, data in records:
        uid = str(uid)
        try:
            sub, warnings = parse_record(uid, data, taxonomy)
            if sub is None:
                record, warnings = parse_inactive(uid, data)
                inactive.append(record)
        except ValueError as e:
            problems.append(f"subscriber {uid}: {e}")
            continue
        except Exception as e:  # defensive: the exception text could carry record content
            problems.append(f"subscriber {uid}: could not be read ({type(e).__name__})")
            continue
        problems.extend(f"subscriber {uid}: {w}" for w in warnings)
        if sub is not None:
            parsed.append(sub)
    return finalize(parsed, problems, inactive)


def changes_since(loaded: LoadResult, cutoff: datetime) -> tuple[SubscriptionChange, ...]:
    """The subscription changes after ``cutoff`` (tz-aware), oldest first, for the admin email.

    An active subscriber created after the cut-off is "new" (whatever its ``updated_at``); one
    created before it with an ``updated_at`` after it is "updated" (an edit or a resubscribe:
    without a snapshot the two look the same). An inactive record with an ``updated_at`` after
    the cut-off is "cancelled". A record without ``updated_at`` can only ever be "new". Records
    skipped with a problem line (malformed, duplicates) are not listed: the problem line is.
    The changes carry the subscriber's address: they are for the admin email only.
    """
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must be a timezone-aware datetime")
    changes: list[SubscriptionChange] = []
    for sub in loaded.subscribers:
        if sub.created_at > cutoff:
            kind, at = "new", sub.created_at
        elif sub.updated_at is not None and sub.updated_at > cutoff:
            kind, at = "updated", sub.updated_at
        else:
            continue
        changes.append(SubscriptionChange(kind, at, sub.uid, sub.email, sub.cadence, sub.lang, sub.choices))
    for rec in loaded.inactive:
        if rec.updated_at is not None and rec.updated_at > cutoff:
            changes.append(SubscriptionChange("cancelled", rec.updated_at, rec.uid, rec.email))
    return tuple(sorted(changes, key=lambda c: (c.at, c.uid)))


class FileSubscribers:
    """Subscribers from a YAML file ``{subscribers: {<uid>: <record>}}``; for tests and local runs."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self, taxonomy: Taxonomy) -> LoadResult:
        """Never raises. An unreadable or invalid file gives ``LoadResult((), (), error=...)``."""
        try:
            data = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            # str(e) quotes the offending line, which may hold an address: say where, not what.
            mark = getattr(e, "problem_mark", None)
            where = f" at line {mark.line + 1}" if mark is not None else ""
            return LoadResult((), (), error=f"invalid YAML in {self.path}{where}")
        except UnicodeDecodeError:
            return LoadResult((), (), error=f"cannot read {self.path}: not valid UTF-8")
        except OSError as e:
            return LoadResult((), (), error=f"cannot read {self.path}: {e.strerror or type(e).__name__}")

        if not isinstance(data, dict) or "subscribers" not in data:
            return LoadResult((), (), error=f"{self.path}: top level must be a mapping with 'subscribers'")
        records = data["subscribers"]
        if records is None:  # "subscribers:" with every entry removed
            records = {}
        if not isinstance(records, dict):
            return LoadResult((), (), error=f"{self.path}: 'subscribers' must be a mapping of uid -> record")
        return parse_records(records.items(), taxonomy)
