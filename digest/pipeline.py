"""One digest run: fetch every source, store new items, score the backlog with Claude (one
shared call for every reader, see digest.enrich), compose, deliver (per mode), log.

Shared scoring is independent of deliveries: every item first seen within SCORING_HORIZON that
has no shared enrichment for the current taxonomy version (topics.yaml) is sent, in every mode,
and the results are cached in the DB (a dry run against a live DB caches them too).

Modes:
  * ``dry-run``: files only. Items are marked delivered only in a ``dry-run`` DB
    (``Store.db_kind``); a dry run against a live DB marks nothing.
  * ``preview``: emails the digest with a "[Preview] " subject; marks nothing.
  * ``send``: emails the digest, then records the send and marks items delivered in one
    transaction. If the send fails the run is "failed" and nothing is marked.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from digest import enrich as enrich_mod
from digest.compose import render, subject as make_subject
from digest.models import Digest, DigestItem, SourceAlert
from digest.sources.base import RawItem, SourceConfig, fallback_unavailable_message, run_fetcher
from digest.send import Sender
from digest.store import RUN_MODES, ClaudeCall, SendRecord, SharedEnrichment, Store
from digest.topics import OTHER_GROUP, Taxonomy
from digest.usage import allocate, whole_call
from scrapers import save_debug

logger = logging.getLogger(__name__)

DEFAULT_LOG_PATH = Path("logs/runs.jsonl")
ERROR_DETAIL_MAX = 200
# Undelivered items older than this (by first_seen_at) are never shown, so a long outage
# can't turn the next digest into a flood.
DELIVERY_MAX_AGE = timedelta(days=7)
# Shared scoring covers every item first seen this far back, delivered or not: it matches the
# longest subscriber window (monthly), used from the next milestone (M7.2).
SCORING_HORIZON = timedelta(days=45)
# The digest shows at most this many items (score >= 1, best first). Items that don't fit
# are marked delivered (shown = 0) and never carried over to the next day.
MAX_SHOWN = 10
ENRICHMENT_ALERT_ID = "claude"
ENRICHMENT_ALERT_NAME = "Claude summaries"
PREVIEW_PREFIX = "[Preview] "


@dataclass
class EnrichOptions:
    """How (and whether) to run the Claude step. ``client=None`` means it is unavailable
    (e.g. no API key): every item still needing scoring stays unscored and
    ``unavailable_reason`` goes into the alert."""

    taxonomy: Taxonomy  # topics.yaml: what the shared call scores against
    client: Any | None
    model: str = enrich_mod.DEFAULT_MODEL
    fallback_model: str | None = enrich_mod.DEFAULT_FALLBACK_MODEL
    unavailable_reason: str = "Claude client not configured"


@dataclass
class RunReport:
    run_id: int
    status: str  # ok | partial | failed
    subject: str
    html_path: Path
    text_path: Path
    items_new: int  # items in this digest (not yet delivered to the profile)
    alerts: list[SourceAlert]
    stats: dict = field(default_factory=dict)
    error: str | None = None  # set when composing / writing / sending the digest failed
    mode: str = "dry-run"
    send: dict | None = None  # what went out (preview/send modes), see stats["send"]
    marked_delivered: int = 0  # deliveries recorded by this run


def _truncate(text: str | None, limit: int = ERROR_DETAIL_MAX) -> str:
    text = " ".join((text or "unknown error").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _since_for(source: SourceConfig, last_ok: datetime | None, now: datetime) -> datetime:
    """Start of the fetch window for one source.

    The window is the later-reaching of "since this source's last successful fetch" and
    "lookback_days ago", pushed back by one extra day. Using the source's own last success
    means a failing source keeps its gap until it recovers, and an ``--only`` run does not
    move other sources' windows. The extra day is deliberate: blog dates are date-only
    (stored as 12:00 UTC), so an article published today can look older than the previous
    run's start. The store dedupes on URL, so re-fetching the overlap is free.
    """
    lookback_start = now - timedelta(days=source.lookback_days)
    return min(last_ok if last_ok is not None else lookback_start, lookback_start) - timedelta(days=1)


def _newest_first_key(it: RawItem) -> tuple:
    return (it.published_at is None, -(it.published_at.timestamp() if it.published_at else 0.0))


@dataclass(frozen=True)
class _Scored:
    """What the digest shows for one scored item (see _profile_view)."""

    score: int  # 0..3; 0 = hidden (but considered, so marked delivered)
    topic: str  # the section it is grouped under: a group label
    description: str
    reason: str


@dataclass
class _Selection:
    items: list[DigestItem]  # what goes into the Digest (shown items + score-0 items, hidden by compose)
    shown: list[str]  # urls shown in the digest
    deliver: list[str]  # urls to mark delivered (scored: shown, score 0, beyond the cap)
    n_scored_zero: int
    n_beyond_cap: int
    n_unenriched: int
    n_unenriched_shown: int


def _select(
    pending: list[RawItem],
    scored: dict[str, _Scored],
    names: dict[str, str],
    cap: int = MAX_SHOWN,
) -> _Selection:
    """Pick what the digest shows: scored items (score >= 1) best first, ties newest first,
    then unenriched items newest first, at most ``cap`` in total. Score-0 items are passed
    along (compose hides them and counts them as skipped)."""

    def digest_item(it: RawItem) -> DigestItem:
        sc = scored.get(it.url)
        return DigestItem(
            title=it.title,
            url=it.url,
            source_id=it.source_id,
            source_name=names.get(it.source_id, it.source_id),
            published_at=it.published_at,
            author=it.author,
            topic=sc.topic if sc else None,
            score=sc.score if sc else None,
            reason=sc.reason if sc else None,
            description=sc.description if sc else None,
        )

    done = [it for it in pending if it.url in scored]
    done_urls = {it.url for it in done}
    todo = sorted((it for it in pending if it.url not in done_urls), key=_newest_first_key)
    zero = [it for it in done if scored[it.url].score == 0]
    positive = sorted(
        (it for it in done if scored[it.url].score > 0),
        key=lambda it: (-scored[it.url].score, *_newest_first_key(it)),
    )
    shown_scored = positive[:cap]
    beyond = positive[cap:]
    shown_todo = todo[: max(0, cap - len(shown_scored))]
    shown = shown_scored + shown_todo
    return _Selection(
        items=[digest_item(it) for it in shown + zero],
        shown=[it.url for it in shown],
        deliver=[it.url for it in shown_scored + zero + beyond],
        n_scored_zero=len(zero),
        n_beyond_cap=len(beyond),
        n_unenriched=len(todo),
        n_unenriched_shown=len(shown_todo),
    )


def _group_label(taxonomy: Taxonomy, group_id: str, fallback: str | None = None) -> str:
    """The label of ``group_id``; a group the taxonomy does not know counts as OTHER_GROUP
    (or, with ``fallback``, keeps that stored label)."""
    try:
        return taxonomy.group(group_id).label
    except KeyError:
        return fallback or taxonomy.group(OTHER_GROUP).label


def _shared_rows(
    result: enrich_mod.EnrichResult, taxonomy: Taxonomy, now: datetime
) -> dict[str, SharedEnrichment]:
    rows = {}
    for url, r in result.items.items():
        group_id = r.group
        try:
            label = taxonomy.group(group_id).label
        except KeyError:  # enrich maps unknown groups to OTHER_GROUP already; defensive
            logger.warning("group %r of %s is not in the taxonomy; using %r", group_id, url, OTHER_GROUP)
            group_id, label = OTHER_GROUP, taxonomy.group(OTHER_GROUP).label
        rows[url] = SharedEnrichment(
            item_url=url,
            description=r.description,
            group_id=group_id,
            group_label=label,
            reason=r.reason,
            scores=r.scores,
            model=r.model,
            enriched_at=now,
            taxonomy_version=taxonomy.version,
        )
    return rows


def _score_backlog(
    opts: EnrichOptions, store: Store, names: dict[str, str], now: datetime
) -> tuple[dict[str, SharedEnrichment], dict, list[enrich_mod.CallRecord]]:
    """Shared scoring: send every item first seen within SCORING_HORIZON that has no shared
    enrichment for the current taxonomy version to Claude (whoever it is or was delivered to)
    and save the results, in every run mode.

    Returns (this run's results by url, the enrichment stats, the Claude call records). Never
    raises for Claude problems; a store error while saving is logged and the results are still
    used for this digest.
    """
    taxonomy = opts.taxonomy
    todo = store.items_needing_enrichment(now - SCORING_HORIZON, taxonomy.version)
    # Keys of stats["enrichment"] (runs.jsonl). Changed meaning in M7.1 (shared scoring):
    #   n_pending: items needing the shared call (first seen within SCORING_HORIZON, delivered
    #              or not); was "undelivered items of the profile".
    #   n_cached:  items of this digest scored before this run (set by run_pipeline); was
    #              "pending items that had enrichment and a score for the profile".
    #   n_sent / n_enriched / calls / tokens / cost_usd / error: about the shared call, so
    #              they can cover items that are not in this profile's digest.
    stats: dict = {
        "model": opts.model,
        "fallback_model": opts.fallback_model,
        "taxonomy_version": taxonomy.version,
        "n_pending": len(todo),
        "n_cached": 0,
        "n_sent": 0,
        "n_enriched": 0,
        "calls": [],
        "models": [],
        "request_ids": [],
        "tokens": None,
        "cost_usd": None,
        "error": None,
    }
    if not todo:
        return {}, stats, []
    if opts.client is None:
        stats["error"] = opts.unavailable_reason
        return {}, stats, []

    result = enrich_mod.enrich(
        todo, taxonomy, client=opts.client, model=opts.model,
        fallback_model=opts.fallback_model, source_names=names,
    )
    stats.update(
        n_sent=len(todo),
        n_enriched=len(result.items),
        calls=[c.as_dict() for c in result.calls],
        models=result.models,
        request_ids=result.request_ids,
        tokens=result.tokens if result.calls else None,
        cost_usd=result.cost_usd,
        error=result.error,
    )
    rows = _shared_rows(result, taxonomy, now)
    # With $DIGEST_DEBUG_DIR set (workflow input debug=true), keep what Claude decided per item,
    # so scoring can be reviewed even on dry runs, which never save the DB.
    titles = {it.url: (it.title, names.get(it.source_id, it.source_id)) for it in todo}
    save_debug(f"scores-{now:%Y%m%dT%H%M%S}.json", [
        {"title": titles[u][0], "source": titles[u][1], "url": u, "group": r.group_id,
         "scores": dict(r.scores), "reason": r.reason, "description": r.description}
        for u, r in rows.items()
    ])
    try:
        store.save_shared_enrichment(rows.values())
    except Exception as e:  # noqa: BLE001
        logger.exception("saving the shared enrichment failed; using it for this digest only")
        stats["save_error"] = _truncate(f"{type(e).__name__}: {e}")
    return rows, stats, result.calls


# temporary: replaced by per-subscriber selection in M7.2. Until then the one profile sees
# every scored item, ranked by its best sub-topic score, under that sub-topic's group.
def _profile_view(e: SharedEnrichment, taxonomy: Taxonomy) -> _Scored:
    """The digest's view of one item's shared enrichment: score = its best sub-topic score
    (0 if none), topic = the label of that sub-topic's group. On a tie between sub-topics of
    different groups, Claude's primary group wins if it is one of them, else the first in
    taxonomy order. Sub-topic ids the taxonomy no longer knows are ignored."""
    order = {t: n for n, t in enumerate(taxonomy.topic_ids)}
    scores = {t: s for t, s in e.scores.items() if t in order}
    if not scores:
        return _Scored(0, _group_label(taxonomy, e.group_id, e.group_label), e.description, e.reason)
    best = max(scores.values())
    tied = sorted((t for t, s in scores.items() if s == best), key=order.__getitem__)
    tied_groups = [taxonomy.group_of(t).id for t in tied]
    group_id = e.group_id if e.group_id in tied_groups else tied_groups[0]
    return _Scored(best, taxonomy.group(group_id).label, e.description, e.reason)


def _enrich_calls(records: list[enrich_mod.CallRecord]) -> list[ClaudeCall]:
    """Rows for the shared scoring calls: no profile (they serve every reader), each split by
    source with digest.usage.allocate."""
    rows = []
    for rec in records:
        call = rec.as_dict()
        rates = enrich_mod.token_rates(
            rec.model, rec.input_tokens, rec.cache_creation_input_tokens, rec.cache_read_input_tokens
        )
        shares = allocate(call, rec.item_sizes, rec.prompt_chars, rates)
        rows.append(ClaudeCall.from_record(enrich_mod.CALL_TYPE, call, profile_id=None, sources=tuple(shares)))
    return rows


def _extract_calls(source_id: str, calls: list[dict]) -> list[ClaudeCall]:
    """Rows for a fetcher's Claude calls (claude_extract): each belongs wholly to its source."""
    return [
        ClaudeCall.from_record("extract", c, source_id=source_id, sources=tuple(whole_call(c, source_id)))
        for c in calls
    ]


def _record_claude_calls(
    store: Store, run_id: int, at: datetime, build: Callable[[], list[ClaudeCall]]
) -> None:
    """Store Claude usage rows. Bookkeeping only: any error is logged and the run goes on."""
    try:
        store.record_claude_calls(run_id, build(), at)
    except Exception:  # noqa: BLE001
        logger.exception("recording Claude usage of run %d failed; the run goes on", run_id)


def _call_totals(calls: list[dict]) -> tuple[dict[str, int] | None, float | None]:
    """(tokens, cost_usd) of Claude call records (digest.enrich.CallRecord.as_dict() shape).

    tokens is None when there were no calls; cost is None when there were no calls or a
    billed call has an unknown price (same rule as EnrichResult.cost_usd).
    """
    if not calls:
        return None, None
    tokens = {
        "input": sum(int(c.get("input_tokens") or 0) for c in calls),
        "output": sum(int(c.get("output_tokens") or 0) for c in calls),
        "cache_creation": sum(int(c.get("cache_creation_input_tokens") or 0) for c in calls),
        "cache_read": sum(int(c.get("cache_read_input_tokens") or 0) for c in calls),
    }
    if any(c.get("cost_usd") is None and (c.get("input_tokens") or c.get("output_tokens")) for c in calls):
        return tokens, None
    return tokens, round(sum(c.get("cost_usd") or 0.0 for c in calls), 8)


def _extraction_stats(per_source: dict[str, list[dict]]) -> dict | None:
    """Claude calls made by fetchers (claude_extract): totals plus a per-source breakdown."""
    per_source = {sid: calls for sid, calls in per_source.items() if calls}
    if not per_source:
        return None
    all_calls = [c for calls in per_source.values() for c in calls]
    tokens, cost = _call_totals(all_calls)
    by_source = {}
    for sid, calls in per_source.items():
        t, c = _call_totals(calls)
        by_source[sid] = {"calls": len(calls), "tokens": t, "cost_usd": c}
    return {
        "calls": len(all_calls),
        "tokens": tokens,
        "cost_usd": cost,
        "models": sorted({c["model"] for c in all_calls if c.get("model")}),
        "request_ids": [c["request_id"] for c in all_calls if c.get("request_id")],
        "by_source": by_source,
    }


def _write_log_line(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n")


def run_pipeline(
    sources: list[SourceConfig],
    store: Store,
    now: datetime,
    out_dir: str | Path,
    *,
    profile_id: str,
    tz: str = "Asia/Jerusalem",
    mode: str = "dry-run",
    sender: Sender | None = None,
    recipients: Sequence[str] = (),
    log_path: str | Path | None = DEFAULT_LOG_PATH,
    source_names: dict[str, str] | None = None,
    enrichment: EnrichOptions | None = None,
) -> RunReport:
    """Run the whole pipeline once. ``now`` must be tz-aware (UTC).

    The digest is built from every item not yet delivered to ``profile_id`` (first seen in
    the last DELIVERY_MAX_AGE), not just the items inserted by this run, so items stored by
    a run that crashed later are shown next time. ``source_names`` maps source ids to display
    names for items of sources not in ``sources`` (e.g. with ``--only``).

    With ``enrichment=None`` (``--no-enrich``) nothing is scored, and every pending item is
    shown, grouped by source, and marked delivered. Otherwise the backlog is scored first
    (shared, see _score_backlog), then at most MAX_SHOWN pending items are shown, ranked on
    their shared scores (see _profile_view), and items Claude could not score stay
    undelivered so a later run scores them.

    ``mode`` decides what happens once the files are written (see the module docstring);
    ``preview`` and ``send`` need ``sender`` and ``recipients``.
    """
    if mode not in RUN_MODES:
        raise ValueError(f"mode must be one of {sorted(RUN_MODES)}, got {mode!r}")
    if mode != "dry-run" and (sender is None or not recipients):
        raise ValueError(f"mode {mode!r} needs a sender and at least one recipient")
    dry_run = mode == "dry-run"
    out_dir = Path(out_dir)
    t_start = time.monotonic()
    run_id = store.start_run(now, dry_run=dry_run, mode=mode)
    names = {**(source_names or {}), **{s.id: s.name for s in sources}}

    def _elapsed_now() -> datetime:
        return now + timedelta(seconds=time.monotonic() - t_start)

    alerts: list[SourceAlert] = []
    source_stats: dict[str, dict] = {}
    fetch_calls: dict[str, list[dict]] = {}  # Claude calls made by fetchers, per source
    n_failed = 0
    n_inserted = 0

    for source in sources:
        # A dry-run DB only has dry runs; on the real DB, dry runs must not move the window.
        try:
            last_ok = store.source_health(source.id, include_dry_runs=dry_run).last_ok_at
        except Exception:  # noqa: BLE001
            logger.exception("store error reading health of source %s; using the lookback window", source.id)
            last_ok = None
        since = _since_for(source, last_ok, now)
        # run_fetcher never raises; the store calls are guarded too so one source can't stop the rest.
        result = run_fetcher(source, since)
        new = []
        try:
            new = store.record_fetch(run_id, result, now)
        except Exception as e:  # noqa: BLE001
            logger.exception("store error for source %s", source.id)
            result.ok = False
            result.error = f"StoreError: {type(e).__name__}: {e}"
            new = []
        n_inserted += len(new)
        if result.calls:
            fetch_calls[source.id] = list(result.calls)
            # Recorded right away (they were paid for even if the run fails later).
            _record_claude_calls(store, run_id, _elapsed_now(),
                                 lambda: _extract_calls(source.id, result.calls))

        stat = source_stats[source.id] = {
            "ok": result.ok,
            "error": result.error,
            "warnings": list(result.warnings),
            "found": len(result.items),
            "new": len(new),
            "duration_s": round(result.duration_s, 3),
            "since": since.isoformat(),
        }
        if result.calls:
            tokens, cost = _call_totals(result.calls)
            stat["claude"] = {"calls": result.calls, "tokens": tokens, "cost_usd": cost}
        logger.info(
            "source %s: %s found=%d new=%d (%.1fs)",
            source.id, "ok" if result.ok else "FAILED", len(result.items), len(new), result.duration_s,
        )

        if not result.ok:
            n_failed += 1
            alerts.append(SourceAlert(source.id, source.name, "failed", _truncate(result.error)))
            continue

        degraded = list(result.warnings)
        if result.fallback_used:
            # A working fallback is not news for the reader: log it in the run stats and alert
            # only once the primary has failed on every run for fallback_alert_after_days days.
            stat["fallback_used"] = True
            stat["primary_error"] = _truncate(result.primary_error, 1000)
            try:
                days = store.days_primary_failing(source.id, now, include_dry_runs=dry_run)
            except Exception:  # noqa: BLE001
                logger.exception("store error counting primary failures of source %s", source.id)
                days = None
            stat["primary_failing_days"] = days
            logger.info(
                "source %s: primary failed (%s); used the fallback (primary failing for %s day(s), alert after %d)",
                source.id, _truncate(result.primary_error), days, source.fallback_alert_after_days,
            )
            if days is not None and days >= source.fallback_alert_after_days:
                msg = fallback_unavailable_message(source, days)
                degraded.insert(0, f"{msg} (last error: {_truncate(result.primary_error, 120)})")

        if degraded:
            logger.warning("source %s degraded: %s", source.id, "; ".join(degraded))
            alerts.append(
                SourceAlert(source.id, source.name, "degraded", _truncate("; ".join(degraded)))
            )

        try:
            quiet = store.silent_days(source.id, now, include_dry_runs=dry_run)
            if quiet is not None and quiet >= source.silent_after_days:
                alerts.append(SourceAlert(source.id, source.name, "silent", f"no new items for {quiet} days"))
        except Exception as e:  # noqa: BLE001
            logger.exception("store error computing health of source %s", source.id)
            n_failed += 1
            stat["ok"] = False
            stat["error"] = f"StoreError: {type(e).__name__}: {e}"
            alerts.append(SourceAlert(source.id, source.name, "failed", _truncate(stat["error"])))

    local_now = now.astimezone(ZoneInfo(tz))
    stem = f"digest-{local_now.date().isoformat()}-r{run_id}"
    html_path = out_dir / f"{stem}.html"
    text_path = out_dir / f"{stem}.txt"
    subject = f"SAS digest · run {run_id} failed"
    n_shown = 0
    enrich_stats: dict | None = None
    error: str | None = None
    html = text = ""
    deliver: list[str] = []
    shown_urls: list[str] | None = None
    try:
        pending = store.undelivered_items(profile_id, now - DELIVERY_MAX_AGE)
        # Only the fields of DigestItem reach the digest. RawItem.snippet is untrusted and
        # goes only to the Claude call (JSON-encoded, see digest.enrich).
        if enrichment is None:
            sel = _select(pending, {}, names, cap=len(pending))
            deliver, shown_urls = [it.url for it in pending], None
            enriched = False
        else:
            taxonomy = enrichment.taxonomy
            fresh, enrich_stats, enrich_calls = _score_backlog(enrichment, store, names, now)
            if enrich_calls:  # recorded before composing/sending, which may still fail
                _record_claude_calls(store, run_id, _elapsed_now(), lambda: _enrich_calls(enrich_calls))
            # temporary: replaced by per-subscriber selection in M7.2. The profile's digest is
            # its undelivered items, ranked on the stored shared scores (plus this run's, in
            # case saving them failed).
            urls = [it.url for it in pending]
            shared = store.get_shared(urls, min_taxonomy_version=taxonomy.version)
            enrich_stats["n_cached"] = sum(1 for u in urls if u in shared and u not in fresh)
            shared.update((u, fresh[u]) for u in urls if u in fresh)
            sel = _select(pending, {u: _profile_view(e, taxonomy) for u, e in shared.items()}, names)
            deliver, shown_urls = sel.deliver, sel.shown
            # About this digest's items only: the shared call can also fail for items that are
            # not in it (already delivered, or too old for it); stats["enrichment"]["error"] says so.
            enriched = sel.n_unenriched == 0
            enrich_stats.update(
                n_shown=len(sel.shown),
                n_scored_zero=sel.n_scored_zero,
                n_beyond_cap=sel.n_beyond_cap,
                n_unenriched=sel.n_unenriched,
                n_unenriched_shown=sel.n_unenriched_shown,
            )
            if sel.n_unenriched:
                why = enrich_stats["error"] or "no result from Claude"
                alerts.append(SourceAlert(
                    ENRICHMENT_ALERT_ID, ENRICHMENT_ALERT_NAME, "enrichment",
                    _truncate(f"Summaries unavailable for {sel.n_unenriched} "
                              f"item{'s' if sel.n_unenriched != 1 else ''}: {why}"),
                ))
        n_shown = len(sel.shown)
        digest = Digest(
            run_date=local_now.date(),
            items=sel.items,
            alerts=alerts,
            sources_checked=len(sources),
            enriched=enriched,
        )
        subject = make_subject(digest)
        html, text = render(digest)

        out_dir.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html, encoding="utf-8")
        text_path.write_text(text, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logger.exception("building the digest failed; items stay undelivered for the next run")
        error = f"{type(e).__name__}: {e}"
        n_shown = 0

    send_info: dict | None = None
    n_marked = 0
    if error is None:
        # Items count as delivered only once the digest exists and, for real runs, only
        # after the email went out. A failure here leaves them for the next run.
        try:
            if mode == "dry-run":
                if store.db_kind == "dry-run":
                    n_marked = store.mark_delivered(profile_id, run_id, deliver, _elapsed_now(),
                                                    shown_urls=shown_urls)
                else:
                    logger.info("dry run against a live database: no items are marked delivered")
            else:
                mail_subject = (PREVIEW_PREFIX + subject) if mode == "preview" else subject
                try:
                    message_id = sender.send(mail_subject, html, text, list(recipients))
                except Exception as e:  # noqa: BLE001
                    # SmtpSender errors are already scrubbed of the password.
                    raise RuntimeError(f"sending failed: {type(e).__name__}: {e}") from None
                sent_at = _elapsed_now()
                send_info = {
                    "kind": mode,
                    "message_id": message_id,
                    "recipients": len(recipients),
                    "sent_at": sent_at.isoformat(),
                    "subject": mail_subject,
                }
                record = SendRecord(run_id, profile_id, mode, sent_at, message_id, len(recipients), mail_subject)
                try:
                    if mode == "send":
                        n_marked = store.record_send_and_deliver(record, deliver, sent_at, shown_urls=shown_urls)
                    else:
                        store.record_send(record)
                except Exception as e:  # noqa: BLE001
                    raise RuntimeError(
                        f"email {message_id} was sent but recording it failed: {type(e).__name__}: {e}"
                    ) from e
                logger.info("%s sent to %d recipient(s): %s", mode, len(recipients), message_id)
        except Exception as e:  # noqa: BLE001
            logger.error("delivering the digest failed; items stay undelivered: %s", e)
            error = str(e)

    if error is not None or (sources and n_failed == len(sources)):
        status = "failed"
    elif n_failed or (enrich_stats is not None and enrich_stats.get("n_unenriched")):
        status = "partial"  # a source failed, or some items could not be enriched
    else:
        status = "ok"

    elapsed = time.monotonic() - t_start
    stats = {
        "sources": source_stats,
        "items_new": n_shown,
        "items_inserted": n_inserted,
        "alerts": [{"source_id": a.source_id, "kind": a.kind, "detail": a.detail} for a in alerts],
        "duration_s": round(elapsed, 3),
        "mode": mode,
        "send": send_info,
        "marked_delivered": n_marked,
    }
    if enrich_stats is not None:
        stats["enrichment"] = enrich_stats
    extraction = _extraction_stats(fetch_calls)
    if extraction is not None:
        stats["extraction"] = extraction
    # Run totals over every Claude call: enrichment plus fetch-time extraction.
    all_calls = (enrich_stats["calls"] if enrich_stats else []) + [
        c for calls in fetch_calls.values() for c in calls
    ]
    total_tokens, total_cost = _call_totals(all_calls)
    stats["claude_total"] = {
        "calls": len(all_calls),
        "tokens": total_tokens,
        "cost_usd": total_cost,
        "enrichment_cost_usd": enrich_stats["cost_usd"] if enrich_stats else None,
        "extraction_cost_usd": extraction["cost_usd"] if extraction else None,
    }
    if error is not None:
        stats["error"] = _truncate(error, 1000)
    finished_at = now + timedelta(seconds=elapsed)
    store.finish_run(run_id, finished_at, status, stats)

    if log_path is not None:
        _write_log_line(
            Path(log_path),
            {
                "run_id": run_id,
                "started_at": now.isoformat(),
                "finished_at": finished_at.isoformat(),
                "status": status,
                "dry_run": dry_run,
                "mode": mode,
                "send": send_info,
                "profile_id": profile_id,
                "subject": subject,
                "stats": stats,
                "html_path": str(html_path) if error is None else None,
                "text_path": str(text_path) if error is None else None,
                # totals over enrichment + extraction; the split is in stats["claude_total"]
                "tokens": total_tokens,
                "cost_usd": total_cost,
                "models": sorted(
                    set(enrich_stats["models"] if enrich_stats else []) | set(extraction["models"] if extraction else [])
                ),
                "request_ids": (enrich_stats["request_ids"] if enrich_stats else [])
                + (extraction["request_ids"] if extraction else []),
            },
        )

    logger.info(
        "run %d %s: %d item(s) in digest (%d newly stored), %d alert(s), %d/%d source(s) failed, %.1fs — %s",
        run_id, status, n_shown, n_inserted, len(alerts), n_failed, len(sources), elapsed, subject,
    )
    return RunReport(
        run_id=run_id,
        status=status,
        subject=subject,
        html_path=html_path,
        text_path=text_path,
        items_new=n_shown,
        alerts=alerts,
        stats=stats,
        error=error,
        mode=mode,
        send=send_info,
        marked_delivered=n_marked,
    )
