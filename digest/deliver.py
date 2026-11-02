"""Per-subscriber delivery: who is due, what their issue holds, sending it and recording it.

``digest.pipeline.run_digest`` calls this after the shared collection step (fetch, store, one
shared Claude scoring call), once per run:

- ``deliver_all``: on a send day, every subscriber that ``schedule.issue_spec`` says is due gets
  their issue (``select.pick`` over the items first seen since ``spec.window_start`` that were
  not delivered to them yet, ranked on the shared scores; items of a gated source such as GitHub
  only for those whose ``Subscriber.sources`` let it through).
- ``preview_issue``: one subscriber's issue as if it were due now, emailed to the admin only.
- ``send_admin``: the admin health email (source alerts, subscriber problems, failed sends and
  the subscription changes since ``changes_cutoff``).

What happens to one due subscriber (``IssueReport.status``):

    sent      the email went out; the issue, the send and the deliveries (shown and cut urls)
              were recorded in one transaction (``Store.record_issue``)
    empty     a daily issue with nothing to show: recorded, no email. (An empty welcome, weekly
              or monthly issue IS sent: it says nothing matched.)
    dry-run   dry run: files written; recorded with status 'dry-run' only in a dry-run DB
    waiting   nothing to show yet but some candidates are not scored: nothing recorded, so a
              later run (after scoring) decides the period
    deferred  the run's soft deadline passed before this send started: nothing recorded
    failed    building or sending failed: nothing recorded, a later run of the same period
              retries. If the email went out but recording failed, the error says so (a later
              run may send it again) and the admin email names it.
    preview   (preview only) sent to the admin; only a 'preview' send row is recorded

Messages go one at a time over one SMTP session (``Mailer``): only the subscriber's address in
To:, ``SEND_INTERVAL_S`` between messages (through the injected ``sleep``), and no message is
started after ``deadline``.

Email addresses: a subscriber's address is used only as the To: of their message, and in the
admin email's list of subscription changes (the one deliberate exception: the admin chose to see
who changed, and only ADMIN_EMAIL gets that message). It never reaches the DB, run stats, logs
or out/ files (errors are scrubbed of it; the out/ copy of the admin email reads
``SUBSCRIBER_PLACEHOLDER`` instead); the admin address is replaced by ``ADMIN_PLACEHOLDER`` in
out/ files (an empty weekly/monthly issue links to it).
"""
from __future__ import annotations

import logging
import re
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any

from digest import schedule
from digest.compose import admin_subject, issue_subject, render_admin, render_issue
from digest.models import AdminReport, Issue, IssueItem
from digest.select import Pick, Selection, pick
from digest.sources.base import RawItem
from digest.store import IssueRecord, SendRecord, SharedEnrichment, Store
from digest.subscribers import ADMIN_PROFILE_ID, Subscriber
from digest.topics import OTHER_GROUP, Taxonomy

logger = logging.getLogger(__name__)

SEND_INTERVAL_S = 2.0  # between two messages: keeps well under Office365's 30 messages a minute
PREVIEW_PREFIX = "[Preview] "
ADMIN_PLACEHOLDER = "ADMIN_EMAIL"  # stands for the admin address in out/ files
# stands for a subscriber's address in the out/ admin email (no "<": it must show in the HTML copy too)
SUBSCRIBER_PLACEHOLDER = "SUBSCRIBER_EMAIL"
# The subscription changes cut-off when no admin email ever went out (a new DB, or a dry-run DB,
# which records no sends): the admin email lists the changes of the last 7 days.
CHANGES_FALLBACK = timedelta(days=7)
ERROR_MAX = 300
REPORT_STATUSES = ("sent", "empty", "dry-run", "waiting", "deferred", "failed", "preview")
DELIVERY_MODES = ("send", "dry-run")


@dataclass(frozen=True)
class IssueReport:
    """What happened to one subscriber's issue in this run (never holds an address)."""

    profile_id: str
    kind: str  # welcome | daily | weekly | monthly
    period_key: str
    status: str  # sent | empty | dry-run | waiting | deferred | failed | preview
    n_shown: int = 0
    subject: str | None = None
    message_id: str | None = None
    html_path: Path | None = None
    text_path: Path | None = None
    error: str | None = None

    def as_stats(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "kind": self.kind,
            "period_key": self.period_key,
            "status": self.status,
            "n_shown": self.n_shown,
            "message_id": self.message_id,
            "error": self.error,
        }


# ---------------------------------------------------------------- sending


@contextmanager
def open_session(sender) -> Iterator[Any]:
    """``sender.session()`` when the sender has one (SmtpSender: one connection for many
    messages), else the sender itself (anything with ``send(subject, html, text, recipients)``)."""
    session = getattr(sender, "session", None)
    if session is None:
        yield sender
        return
    with session() as s:
        yield s


class Mailer:
    """Sends one message at a time over one session.

    ``interval`` seconds pass (via ``sleep``) between two messages, never before the first;
    ``past_deadline()`` says whether ``clock()`` has reached ``deadline`` (a ``time.monotonic()``
    value, None = no deadline). The caller checks it before starting a message.
    """

    def __init__(
        self,
        session,
        *,
        sleep: Callable[[float], Any] = time.sleep,
        interval: float = SEND_INTERVAL_S,
        deadline: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._session = session
        self._sleep = sleep
        self.interval = interval
        self.deadline = deadline
        self._clock = clock
        self.attempts = 0

    def past_deadline(self) -> bool:
        return self.deadline is not None and self._clock() >= self.deadline

    def send(self, subject: str, html: str, text: str, to: str) -> str:
        """One message to the one address ``to``; returns its Message-ID. Raises on failure."""
        if self.attempts:
            self._sleep(self.interval)
        self.attempts += 1
        return self._session.send(subject, html, text, [to])


# ---------------------------------------------------------------- helpers


def _one_line(text: str, limit: int = ERROR_MAX) -> str:
    text = " ".join((text or "unknown error").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def scrub(text: str, addresses: Iterable[str | None], placeholder: str = "<recipient>") -> str:
    """Replace every given address (case-insensitive; also its HTML-escaped form) in ``text``."""
    for addr in sorted({a.strip() for a in addresses if a and a.strip()}, key=len, reverse=True):
        for form in sorted({addr, escape(addr)}, key=len, reverse=True):
            text = re.sub(re.escape(form), placeholder, text, flags=re.IGNORECASE)
    return text


def error_text(e: BaseException, addresses: Iterable[str | None] = ()) -> str:
    """One line for stats, logs and the admin email: never an address, never a newline."""
    return _one_line(scrub(f"{type(e).__name__}: {e}", addresses, "<recipient>"))


def log_crash(what: str, e: BaseException, addresses: Iterable[str | None]) -> str:
    """Log an unexpected exception (with its traceback, scrubbed of ``addresses``); return the
    scrubbed one-line error."""
    addresses = list(addresses)
    msg = error_text(e, addresses)
    logger.error("%s: %s\n%s", what, msg, scrub(traceback.format_exc(), addresses).rstrip())
    return msg


def _write_files(
    issue_dir: Path, stem: str, html: str, text: str, *, admin: str | None, recipient: str | None = None,
    subscribers: Iterable[str | None] = (),
) -> tuple[Path, Path]:
    """Write ``<stem>.html|.txt``: the admin address reads ADMIN_PLACEHOLDER (an empty weekly or
    monthly issue links to it); the recipient's address (never in the content) "<recipient>";
    ``subscribers`` (the addresses in the admin email's change list) SUBSCRIBER_PLACEHOLDER."""
    subscribers = list(subscribers)

    def clean(s: str) -> str:
        s = scrub(scrub(s, [admin], ADMIN_PLACEHOLDER), [recipient], "<recipient>")
        return scrub(s, subscribers, SUBSCRIBER_PLACEHOLDER)

    issue_dir.mkdir(parents=True, exist_ok=True)
    html_path, text_path = issue_dir / f"{stem}.html", issue_dir / f"{stem}.txt"
    html_path.write_text(clean(html), encoding="utf-8")
    text_path.write_text(clean(text), encoding="utf-8")
    return html_path, text_path


def _group_label(taxonomy: Taxonomy, group_id: str, stored: str, lang: str = "en") -> tuple[str, bool]:
    """(section heading in ``lang``, whether it is the catch-all OTHER_GROUP) of an item shown
    under ``group_id``; ``stored`` is the item's stored (English) primary group label."""
    try:
        group = taxonomy.group(group_id)
    except KeyError:  # select only hands out groups of known sub-topics; defensive
        if stored:
            return stored, False
        group = taxonomy.group(OTHER_GROUP)
    return group.label_for(lang), group.id == OTHER_GROUP


def _in_lang(english: str, hebrew: str, lang: str) -> str:
    """The Hebrew text for a Hebrew issue when there is one (items scored before Hebrew was
    added have none), else the English."""
    return hebrew if lang == "he" and hebrew else english


# ---------------------------------------------------------------- who is due, and what they get


def due_spec(store: Store, sub: Subscriber, local_today: date, now: datetime) -> schedule.IssueSpec | None:
    """The issue ``sub`` is due on ``local_today`` (None = not due): ``schedule.issue_spec``
    fed with the subscriber's history in ``store``. Also used by the CLI's --if-due gate."""
    if not schedule.is_send_day(local_today):
        return None
    key = schedule.period_key(sub.cadence, local_today)
    return schedule.issue_spec(
        sub.cadence, sub.created_at, local_today, now,
        is_new=store.is_new_subscriber(sub.profile_id),
        has_issue=store.issue_for_period(sub.profile_id, key) is not None,
    )


def preview_spec(store: Store, sub: Subscriber, local_today: date, now: datetime) -> schedule.IssueSpec:
    """The issue ``sub`` would get if it were due now, whatever the weekday and whatever was
    already decided this period: a welcome while they are new, else their cadence's issue,
    with the window ``schedule.issue_spec`` would use."""
    is_new = store.is_new_subscriber(sub.profile_id)
    kind = "welcome" if is_new else sub.cadence
    rules = schedule.RULES[kind]
    window_start = now.astimezone(timezone.utc) - rules.max_age
    if not is_new:
        window_start = max(sub.created_at, window_start)
    return schedule.IssueSpec(
        kind=kind,
        period_key=schedule.period_key(sub.cadence, local_today),
        label=schedule.content_label(kind, local_today),
        window_start=window_start,
        rules=rules,
    )


def find_subscriber(subscribers: Iterable[Subscriber], key: str) -> Subscriber | None:
    """The subscriber whose profile_id, uid or email (case-insensitive) is ``key``."""
    k = (key or "").strip()
    if not k:
        return None
    for sub in subscribers:
        if sub.profile_id == k.lower() or sub.uid == k or sub.email.lower() == k.lower():
            return sub
    return None


class Candidates:
    """Each subscriber's candidates: items not yet delivered to them, first seen since the
    issue's window start, each with its shared Claude output (None = not scored for the
    current taxonomy version). ``fresh`` holds this run's scoring results, used even if saving
    them failed. Shared rows are looked up once per run."""

    def __init__(self, store: Store, taxonomy: Taxonomy, fresh: Mapping[str, SharedEnrichment] | None = None):
        self._store = store
        self._taxonomy = taxonomy
        self._cache: dict[str, SharedEnrichment | None] = dict(fresh or {})

    def __call__(self, sub: Subscriber, spec: schedule.IssueSpec) -> list[tuple[RawItem, SharedEnrichment | None]]:
        items = self._store.undelivered_items(sub.profile_id, spec.window_start)
        missing = [it.url for it in items if it.url not in self._cache]
        if missing:
            got = self._store.get_shared(missing, min_taxonomy_version=self._taxonomy.version)
            self._cache.update((u, got.get(u)) for u in missing)
        return [(it, self._cache[it.url]) for it in items]


def select_for(candidates: Candidates, sub: Subscriber, spec: schedule.IssueSpec, taxonomy: Taxonomy) -> Selection:
    r = spec.rules
    return pick(candidates(sub, spec), sub.topics, taxonomy,
                cap=r.cap, per_source_cap=r.per_source_cap, min_score=r.min_score, sources=sub.sources)


def _issue_item(p: Pick, taxonomy: Taxonomy, names: Mapping[str, str], lang: str) -> IssueItem:
    group_label, is_other = _group_label(taxonomy, p.group_id, p.shared.group_label, lang)
    return IssueItem(
        title=p.item.title,
        url=p.item.url,
        source_name=names.get(p.item.source_id, p.item.source_id),
        published_at=p.item.published_at,
        author=p.item.author,
        description=_in_lang(p.shared.description, p.shared.description_he, lang),
        reason=_in_lang(p.shared.reason, p.shared.reason_he, lang),
        score=p.score,
        group_label=group_label,
        is_other=is_other,
    )


def build_issue(
    sub: Subscriber,
    spec: schedule.IssueSpec,
    selection: Selection,
    taxonomy: Taxonomy,
    names: Mapping[str, str],
    local_today: date,
    admin_email: str | None,
) -> Issue:
    """The email content of one issue. Only shared Claude output and item metadata go in
    (never the raw snippet); the admin address only into an empty weekly/monthly issue.

    In the subscriber's language (``sub.lang``): descriptions, reasons (each falling back to
    the English when the item has no Hebrew), section headings and footer topic labels. Titles,
    source names and authors stay as the source wrote them."""
    lang = sub.lang
    items = tuple(_issue_item(p, taxonomy, names, lang) for p in selection.shown)
    return Issue(
        kind=spec.kind,
        cadence=sub.cadence,
        send_date=local_today,
        label=spec.label,
        items=items,
        topic_labels=tuple(taxonomy.summarize(sub.choices, lang)),
        next_issue=schedule.next_send_date(sub.cadence, local_today) if spec.kind == "welcome" else None,
        admin_email=admin_email if spec.kind in ("weekly", "monthly") and not items else None,
        lang=lang,
    )


# ---------------------------------------------------------------- delivering


@dataclass
class _Run:
    store: Store
    taxonomy: Taxonomy
    run_id: int
    mode: str
    now: datetime
    local_today: date
    issue_dir: Path
    names: Mapping[str, str]
    mailer: Mailer | None
    admin_email: str | None
    candidates: Candidates
    when: Callable[[], datetime]


def deliver_all(
    store: Store,
    subscribers: Sequence[Subscriber],
    taxonomy: Taxonomy,
    *,
    run_id: int,
    mode: str,
    now: datetime,
    local_today: date,
    issue_dir: Path,
    names: Mapping[str, str],
    mailer: Mailer | None = None,
    admin_email: str | None = None,
    fresh: Mapping[str, SharedEnrichment] | None = None,
    when: Callable[[], datetime] | None = None,
) -> list[IssueReport]:
    """Deliver every due subscriber's issue (see the module docstring), in ``subscribers`` order.

    ``mode`` 'send' needs ``mailer``; 'dry-run' sends nothing. ``when()`` gives the timestamps
    recorded for decisions and sends (default ``now``). One subscriber's failure never stops
    the others. Returns one report per due subscriber (not-due ones are left out).
    """
    if mode not in DELIVERY_MODES:
        raise ValueError(f"mode must be one of {DELIVERY_MODES}, got {mode!r}")
    if mode == "send" and mailer is None:
        raise ValueError("send mode needs a mailer")
    ctx = _Run(store, taxonomy, run_id, mode, now, local_today, Path(issue_dir), names, mailer,
               admin_email, Candidates(store, taxonomy, fresh), when or (lambda: now))
    reports: list[IssueReport] = []
    for sub in subscribers:
        try:
            spec = due_spec(store, sub, local_today, now)
        except Exception as e:  # noqa: BLE001
            err = error_text(e, [sub.email])
            logger.error("checking whether %s is due failed: %s", sub.profile_id, err)
            reports.append(IssueReport(sub.profile_id, sub.cadence, schedule.period_key(sub.cadence, local_today),
                                       "failed", error=err))
            continue
        if spec is None:
            continue
        try:
            report = _deliver_one(ctx, sub, spec)
        except Exception as e:  # noqa: BLE001
            err = log_crash(f"the {spec.kind} issue of {sub.profile_id} failed", e, [sub.email, admin_email])
            report = IssueReport(sub.profile_id, spec.kind, spec.period_key, "failed", error=err)
        reports.append(report)
    return reports


def _record(ctx: _Run, sub: Subscriber, spec: schedule.IssueSpec, status: str, *, shown: list[str],
            deliver: list[str], send: SendRecord | None = None, at: datetime | None = None) -> None:
    at = at or ctx.when()
    ctx.store.record_issue(
        IssueRecord(ctx.run_id, sub.profile_id, spec.kind, spec.period_key, status, len(shown), at),
        send=send, deliver=deliver, shown=shown, delivered_at=at,
    )


def _deliver_one(ctx: _Run, sub: Subscriber, spec: schedule.IssueSpec) -> IssueReport:
    pid = sub.profile_id
    base = {"profile_id": pid, "kind": spec.kind, "period_key": spec.period_key}
    sel = select_for(ctx.candidates, sub, spec, ctx.taxonomy)
    shown = [p.item.url for p in sel.shown]
    deliver = [*shown, *sel.cut]  # below-min and unscored candidates stay pending
    records = ctx.mode == "send" or ctx.store.db_kind == "dry-run"  # a dry run never writes a live DB

    if not shown:
        if sel.n_unscored:
            logger.info("%s: nothing to show yet, %d candidate(s) not scored; waiting for scoring",
                        pid, sel.n_unscored)
            return IssueReport(**base, status="waiting")
        if spec.kind == "daily":
            if records:
                _record(ctx, sub, spec, "empty", shown=[], deliver=[])
            logger.info("%s: empty daily issue, nothing sent", pid)
            return IssueReport(**base, status="empty")
        # an empty welcome / weekly / monthly issue is sent: it says nothing matched

    issue = build_issue(sub, spec, sel, ctx.taxonomy, ctx.names, ctx.local_today, ctx.admin_email)
    subject = issue_subject(issue)
    html, text = render_issue(issue)
    html_path, text_path = _write_files(ctx.issue_dir, f"{pid}-{spec.kind}", html, text,
                                        admin=ctx.admin_email, recipient=sub.email)
    files = {"n_shown": len(shown), "subject": subject, "html_path": html_path, "text_path": text_path}

    if ctx.mode == "dry-run":
        if records:
            _record(ctx, sub, spec, "dry-run", shown=shown, deliver=deliver)
        return IssueReport(**base, status="dry-run", **files)

    assert ctx.mailer is not None
    if ctx.mailer.past_deadline():
        logger.warning("%s: the run's deadline has passed; the %s issue is left for a later run", pid, spec.kind)
        return IssueReport(**base, status="deferred", **files)
    try:
        message_id = ctx.mailer.send(subject, html, text, sub.email)
    except Exception as e:  # noqa: BLE001  (SmtpSender errors are already scrubbed)
        err = f"sending failed: {error_text(e, [sub.email])}"
        logger.error("%s: the %s issue was not sent: %s", pid, spec.kind, err)
        return IssueReport(**base, status="failed", error=err, **files)
    sent_at = ctx.when()
    try:
        _record(ctx, sub, spec, "sent", shown=shown, deliver=deliver, at=sent_at,
                send=SendRecord(ctx.run_id, pid, "send", sent_at, message_id, 1, subject))
    except Exception as e:  # noqa: BLE001
        err = f"sent as {message_id} but recording failed: {error_text(e, [sub.email])}"
        logger.error("%s: %s (a later run may send it again)", pid, err)
        return IssueReport(**base, status="failed", message_id=message_id, error=err, **files)
    logger.info("%s: %s issue sent with %d item(s), %s", pid, spec.kind, len(shown), message_id)
    return IssueReport(**base, status="sent", message_id=message_id, **files)


def preview_issue(
    store: Store,
    sub: Subscriber,
    taxonomy: Taxonomy,
    *,
    run_id: int,
    now: datetime,
    local_today: date,
    issue_dir: Path,
    names: Mapping[str, str],
    mailer: Mailer,
    admin_email: str,
    fresh: Mapping[str, SharedEnrichment] | None = None,
    when: Callable[[], datetime] | None = None,
) -> IssueReport:
    """Build ``sub``'s issue as if it were due now (``preview_spec``; also when empty) and email
    it to ``admin_email`` only, subject prefixed with PREVIEW_PREFIX. Records only the 'preview'
    send: no issue, no deliveries. Status 'preview' or 'failed'."""
    when = when or (lambda: now)
    spec = preview_spec(store, sub, local_today, now)
    base = {"profile_id": sub.profile_id, "kind": spec.kind, "period_key": spec.period_key}
    sel = select_for(Candidates(store, taxonomy, fresh), sub, spec, taxonomy)
    issue = build_issue(sub, spec, sel, taxonomy, names, local_today, admin_email)
    subject = PREVIEW_PREFIX + issue_subject(issue)
    html, text = render_issue(issue)
    html_path, text_path = _write_files(Path(issue_dir), f"{sub.profile_id}-{spec.kind}-preview", html, text,
                                        admin=admin_email, recipient=sub.email)
    files = {"n_shown": len(sel.shown), "subject": subject, "html_path": html_path, "text_path": text_path}
    try:
        message_id = mailer.send(subject, html, text, admin_email)
    except Exception as e:  # noqa: BLE001
        err = f"sending failed: {error_text(e, [admin_email, sub.email])}"
        logger.error("the preview of %s was not sent: %s", sub.profile_id, err)
        return IssueReport(**base, status="failed", error=err, **files)
    sent_at = when()
    try:
        store.record_send(SendRecord(run_id, sub.profile_id, "preview", sent_at, message_id, 1, subject))
    except Exception as e:  # noqa: BLE001
        err = f"sent as {message_id} but recording failed: {error_text(e, [admin_email])}"
        logger.error("preview of %s: %s", sub.profile_id, err)
        return IssueReport(**base, status="failed", message_id=message_id, error=err, **files)
    logger.info("preview of %s (%s, %d item(s)) sent to the admin: %s",
                sub.profile_id, spec.kind, len(sel.shown), message_id)
    return IssueReport(**base, status="preview", message_id=message_id, **files)


# ---------------------------------------------------------------- the admin email


def changes_cutoff(store: Store, now: datetime) -> datetime:
    """Since when the admin email lists subscription changes: the start of the run that sent the
    last admin email that actually went out (a 'send' row of ADMIN_PROFILE_ID), so a failed or
    skipped admin email leaves its changes to the next one, and a change made while that run was
    going (after it read the subscribers) is not lost; a change in those few minutes may be listed
    twice. ``now - CHANGES_FALLBACK`` when there is none."""
    last = store.last_sent_run_started_at(ADMIN_PROFILE_ID, "send")
    return last if last is not None else now - CHANGES_FALLBACK


def send_admin(
    store: Store,
    report: AdminReport,
    *,
    mode: str,
    issue_dir: Path,
    must: bool,
    mailer: Mailer | None = None,
    admin_email: str | None = None,
    when: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """The admin health email for ``report``. Never raises.

    'dry-run' writes ``admin.html|.txt`` to ``issue_dir`` instead of sending. 'send' emails
    ``admin_email`` (also writing the files) unless ``must`` is False and an admin email already
    went out on ``report.run_date`` (a ``sends`` row of ADMIN_PROFILE_ID, kind 'send'); the send is
    recorded with ``record_send``. Returns {status: written | sent | skipped | failed, subject,
    message_id, error, reason, html_path, text_path}; status 'sent' with an error means it went
    out but recording it failed.

    The addresses of ``report.changes`` go only into the message to ``admin_email``: the files
    read SUBSCRIBER_PLACEHOLDER instead, and errors are scrubbed of them.
    """
    subscribers = [c.email for c in report.changes]
    info: dict[str, Any] = {"status": None, "subject": None, "message_id": None, "error": None,
                            "reason": None, "html_path": None, "text_path": None}
    try:
        if mode == "send" and not must:
            last = store.last_sent_at(ADMIN_PROFILE_ID, "send")
            if last is not None and schedule.local_date(last) == report.run_date:
                info.update(status="skipped", reason="an admin email already went out today")
                logger.info("admin email skipped: one already went out today")
                return info
        subject = admin_subject(report)
        html, text = render_admin(report)
        html_path, text_path = _write_files(Path(issue_dir), "admin", html, text, admin=admin_email,
                                            subscribers=subscribers)
        info.update(subject=subject, html_path=html_path, text_path=text_path)
        if mode != "send":
            info["status"] = "written"
            return info
        if mailer is None or not admin_email:
            raise ValueError("no sender or ADMIN_EMAIL for the admin email")
        message_id = mailer.send(subject, html, text, admin_email)
    except Exception as e:  # noqa: BLE001
        err = error_text(e, [admin_email, *subscribers])
        logger.error("the admin email failed: %s", err)
        info.update(status="failed", error=err)
        return info
    info.update(status="sent", message_id=message_id)
    sent_at = when() if when is not None else datetime.now(timezone.utc)
    try:
        store.record_send(SendRecord(report.run_id, ADMIN_PROFILE_ID, "send", sent_at, message_id, 1, subject))
    except Exception as e:  # noqa: BLE001
        info["error"] = f"sent as {message_id} but recording failed: {error_text(e, [admin_email, *subscribers])}"
        logger.error("admin email: %s", info["error"])
    else:
        logger.info("admin email sent: %s", message_id)
    return info
