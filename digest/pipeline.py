"""One digest run: collect once, then deliver per subscriber.

1. Collect (every mode): fetch every source, store new items, keep source health (failed /
   degraded / silent alerts), then score the backlog with Claude in one shared call for every
   subscriber (see digest.enrich): every item first seen within SCORING_HORIZON that has no
   shared enrichment for the current taxonomy version (topics.yaml) is sent, and the results
   are cached in the DB (a dry run against a live DB caches them too). If scoring left items
   unscored, one "enrichment" alert goes to the admin.
2. Deliver (send and dry-run, on a send day, when subscribers are given and ``deliver`` is
   True): every due subscriber gets their own issue, see digest.deliver.
3. Preview (``mode='preview'``): one subscriber's issue, as if due now, to ADMIN_EMAIL only.
4. Admin email (send mode; a dry run writes ``admin.html|.txt`` instead): source alerts,
   subscriber-record problems, failed sends, and the subscription changes (new, updated,
   cancelled) since the run that sent the last admin email (``deliver.changes_cutoff``; the last 7
   days when there is none). Always sent for failed or deferred sends and when the subscribers
   could not be read; for alerts, problems and changes at most once per local day (changes left
   out that way are listed by the next one).

Modes:
  * ``dry-run``: files only, under ``out/<local date>-r<run id>/``. Issues and deliveries are
    recorded (status 'dry-run') only in a ``dry-run`` DB (``Store.db_kind``); a dry run
    against a live DB records nothing.
  * ``preview``: emails one "[Preview] " issue to the admin; records only that send.
  * ``send``: emails each due subscriber, then records the issue, the send and the deliveries
    in one transaction. A failed send records nothing for that subscriber, so a later run of
    the same period retries.

Run status: ``failed`` when collecting raised, every source failed, the subscribers could not
be read on a delivering send run, the preview failed, or subscribers were due and every send
failed (also when failures happened and the admin email reporting them failed). ``partial``
when a source failed, scoring left items unscored, an issue failed or was deferred, the admin
email failed, or some subscriber records had problems. Else ``ok``.

Every "failed" and "degraded" source alert also gets a structured error record
(digest.diagnostics.ErrorRecord, in ``RunReport.errors``): the full error, the traceback, the
failing request and a sample of the response. ``run --errors-json`` writes them for the
investigator; the alerts, the admin email, the stats and the run log do not change.

Email addresses never reach the DB, run stats, the run log, out/ files or log messages:
subscribers are named by profile_id. The one place a subscriber's address appears outside their
own issue is the admin email's list of subscription changes, sent to ADMIN_EMAIL only (its out/
copy is scrubbed, see ``deliver.send_admin``).
"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from digest import enrich as enrich_mod
from digest import schedule
from digest.diagnostics import ErrorRecord, build_error_record, format_traceback
from digest.deliver import (
    PREVIEW_PREFIX,
    IssueReport,
    Mailer,
    changes_cutoff,
    deliver_all,
    find_subscriber,
    log_crash,
    open_session,
    preview_issue,
    send_admin,
)
from digest.models import AdminReport, SourceAlert
from digest.sources.base import FetchResult, SourceConfig, fallback_unavailable_message, run_fetcher
from digest.send import Sender
from digest.store import RUN_MODES, ClaudeCall, SharedEnrichment, Store
from digest.subscribers import LoadResult, changes_since
from digest.topics import OTHER_GROUP, Taxonomy
from digest.usage import allocate, whole_call
from scrapers import save_debug

logger = logging.getLogger(__name__)

__all__ = ["DEFAULT_LOG_PATH", "PREVIEW_PREFIX", "SCORING_HORIZON", "EnrichOptions", "RunReport", "run_digest"]

DEFAULT_LOG_PATH = Path("logs/runs.jsonl")
ERROR_DETAIL_MAX = 200
# Shared scoring covers every item first seen this far back, delivered or not: the longest
# subscriber window (monthly, schedule.RULES).
SCORING_HORIZON = timedelta(days=45)
ENRICHMENT_ALERT_ID = "claude"
ENRICHMENT_ALERT_NAME = "Claude summaries"
DELIVERY_COUNTS = ("subscribers", "due", "sent", "empty", "failed", "waiting", "deferred")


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
    mode: str
    alerts: list[SourceAlert]
    stats: dict = field(default_factory=dict)
    error: str | None = None  # why the run failed (collecting, subscribers, preview), if it did
    issues: list[IssueReport] = field(default_factory=list)  # one per due subscriber
    admin: dict | None = None  # the admin email (see digest.deliver.send_admin), None = nothing to report
    preview: IssueReport | None = None  # preview mode
    out_dir: Path | None = None  # out/<local date>-r<run id>/ (exists only if something was written)
    items_inserted: int = 0  # items stored for the first time by this run
    errors: list[ErrorRecord] = field(default_factory=list)  # one per failed / degraded alert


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
            description_he=r.description_he,
            reason_he=r.reason_he,
            language=r.language,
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
    used for this run's issues.
    """
    taxonomy = opts.taxonomy
    todo = store.items_needing_enrichment(now - SCORING_HORIZON, taxonomy.version)
    # Keys of stats["enrichment"] (runs.jsonl), all about the shared call:
    #   n_pending: items needing the shared call (first seen within SCORING_HORIZON, delivered
    #              or not); n_sent / n_enriched / calls / tokens / cost_usd / error: the call.
    #   (M7.1's per-profile n_cached / n_shown / n_scored_zero / ... are gone: per-subscriber
    #   outcomes are in stats["delivery"].)
    stats: dict = {
        "model": opts.model,
        "fallback_model": opts.fallback_model,
        "taxonomy_version": taxonomy.version,
        "n_pending": len(todo),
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
         "scores": dict(r.scores), "reason": r.reason, "description": r.description,
         "reason_he": r.reason_he, "description_he": r.description_he, "language": r.language}
        for u, r in rows.items()
    ])
    try:
        store.save_shared_enrichment(rows.values())
    except Exception as e:  # noqa: BLE001
        logger.exception("saving the shared enrichment failed; using it for this run only")
        stats["save_error"] = _truncate(f"{type(e).__name__}: {e}")
    return rows, stats, result.calls


def _n_unscored(enrich_stats: dict | None) -> int:
    """Items the shared call should have scored but did not (0 without --no-enrich stats)."""
    if enrich_stats is None:
        return 0
    return max(0, enrich_stats["n_pending"] - enrich_stats["n_enriched"])


def _enrichment_alert(enrich_stats: dict) -> SourceAlert | None:
    """The one admin alert about scoring: items left unscored (Claude failed, refused, or is not
    configured), else a reported error or a failed save; None when scoring went fine."""
    n = _n_unscored(enrich_stats)
    if n:
        why = enrich_stats.get("error") or "no result from Claude"
        detail = f"Summaries unavailable for {n} item{'s' if n != 1 else ''}: {why}"
    elif enrich_stats.get("error"):
        detail = f"Claude reported a problem: {enrich_stats['error']}"
    elif enrich_stats.get("save_error"):
        detail = f"Saving Claude's results failed (they are used for this run only): {enrich_stats['save_error']}"
    else:
        return None
    return SourceAlert(ENRICHMENT_ALERT_ID, ENRICHMENT_ALERT_NAME, "enrichment", _truncate(detail))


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


# ---------------------------------------------------------------- collect


@dataclass
class _Collected:
    """What fetching produced (filled in as it goes, so a crash keeps what was done)."""

    alerts: list[SourceAlert] = field(default_factory=list)
    errors: list[ErrorRecord] = field(default_factory=list)  # one per "failed" / "degraded" alert
    source_stats: dict[str, dict] = field(default_factory=dict)
    fetch_calls: dict[str, list[dict]] = field(default_factory=dict)  # Claude calls made by fetchers
    n_failed: int = 0
    n_inserted: int = 0

    def alert(self, source: SourceConfig, result: FetchResult, alert: SourceAlert, at: datetime,
              error: str | None = None, traceback: str | None = None) -> None:
        """Add ``alert``; a "failed" or "degraded" one also gets its error record (bookkeeping
        only: a record that cannot be built is logged and the run goes on)."""
        self.alerts.append(alert)
        if alert.kind not in ("failed", "degraded"):
            return
        try:
            self.errors.append(build_error_record(source, result, kind=alert.kind, alert=alert.detail, at=at,
                                                  error=error, traceback=traceback))
        except Exception:  # noqa: BLE001
            logger.exception("building the error record of source %s failed; the run goes on", source.id)


def _fetch_sources(
    col: _Collected,
    sources: list[SourceConfig],
    store: Store,
    run_id: int,
    now: datetime,
    dry_run: bool,
    elapsed_now: Callable[[], datetime],
) -> None:
    """Fetch every source, store new items, and add failed / degraded / silent alerts to ``col``."""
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
        fetched_at = elapsed_now()
        new = []
        store_tb = None  # the traceback of a store error, for the error record
        try:
            new = store.record_fetch(run_id, result, now)
        except Exception as e:  # noqa: BLE001
            logger.exception("store error for source %s", source.id)
            result.ok = False
            result.error = f"StoreError: {type(e).__name__}: {e}"
            store_tb = format_traceback(e)
            new = []
        col.n_inserted += len(new)
        if result.calls:
            col.fetch_calls[source.id] = list(result.calls)
            # Recorded right away (they were paid for even if the run fails later).
            _record_claude_calls(store, run_id, elapsed_now(),
                                 lambda sid=source.id, calls=result.calls: _extract_calls(sid, calls))

        stat = col.source_stats[source.id] = {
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
            col.n_failed += 1
            col.alert(source, result, SourceAlert(source.id, source.name, "failed", _truncate(result.error)),
                      fetched_at, traceback=store_tb)
            continue

        degraded = list(result.warnings)
        if result.fallback_used:
            # A working fallback is not news for the admin: log it in the run stats and alert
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
            col.alert(source, result,
                      SourceAlert(source.id, source.name, "degraded", _truncate("; ".join(degraded))), fetched_at)

        try:
            quiet = store.silent_days(source.id, now, include_dry_runs=dry_run)
            if quiet is not None and quiet >= source.silent_after_days:
                col.alerts.append(SourceAlert(source.id, source.name, "silent", f"no new items for {quiet} days"))
        except Exception as e:  # noqa: BLE001
            logger.exception("store error computing health of source %s", source.id)
            col.n_failed += 1
            stat["ok"] = False
            stat["error"] = f"StoreError: {type(e).__name__}: {e}"
            col.alert(source, result, SourceAlert(source.id, source.name, "failed", _truncate(stat["error"])),
                      fetched_at, error=stat["error"], traceback=format_traceback(e))


# ---------------------------------------------------------------- one run


def _delivery_counts(loaded: LoadResult | None, issues: list[IssueReport], mode: str) -> dict[str, int]:
    counts = {k: 0 for k in DELIVERY_COUNTS}
    counts["subscribers"] = len(loaded.subscribers) if loaded is not None else 0
    counts["due"] = len(issues)
    if mode == "dry-run":
        counts["dry_run"] = 0
    for r in issues:
        key = "dry_run" if r.status == "dry-run" else r.status
        counts[key] = counts.get(key, 0) + 1
    return counts


def run_digest(
    sources: list[SourceConfig],
    store: Store,
    now: datetime,
    out_dir: str | Path,
    *,
    mode: str = "dry-run",
    enrichment: EnrichOptions | None = None,
    taxonomy: Taxonomy | None = None,
    subscribers: LoadResult | None = None,
    deliver: bool = True,
    sender: Sender | None = None,
    admin_email: str | None = None,
    preview_as: str | None = None,
    log_path: str | Path | None = DEFAULT_LOG_PATH,
    source_names: dict[str, str] | None = None,
    sleep: Callable[[float], Any] = time.sleep,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> RunReport:
    """Run once: collect, then deliver / preview, then the admin email (module docstring).

    ``now`` must be tz-aware (UTC); the local date (Asia/Jerusalem) is taken from it once.
    ``enrichment=None`` (--no-enrich) skips scoring and is only allowed in dry-run mode.
    ``taxonomy`` defaults to ``enrichment.taxonomy`` and is needed whenever ``subscribers`` is
    given. ``subscribers`` (already loaded, see digest.subscribers) is None when there are none
    to deliver to (collect only); ``deliver=False`` also collects only (the --if-due gate).
    send and preview need ``sender`` and ``admin_email``; preview needs ``preview_as`` (a
    profile_id, uid or email). ``sleep`` throttles messages; no message is started once
    ``clock()`` reaches ``deadline``. ``source_names`` maps source ids to display names for
    items of sources not in ``sources`` (e.g. with ``--only``).
    """
    if mode not in RUN_MODES:
        raise ValueError(f"mode must be one of {sorted(RUN_MODES)}, got {mode!r}")
    if enrichment is None and mode != "dry-run":
        raise ValueError("enrichment=None (--no-enrich) is only allowed in dry-run mode")
    if mode in ("send", "preview") and (sender is None or not admin_email):
        raise ValueError(f"mode {mode!r} needs a sender and admin_email")
    if mode == "preview" and (subscribers is None or not preview_as):
        raise ValueError("preview needs subscribers and preview_as")
    taxonomy = taxonomy or (enrichment.taxonomy if enrichment is not None else None)
    if subscribers is not None and taxonomy is None:
        raise ValueError("delivering to subscribers needs the taxonomy")

    dry_run = mode == "dry-run"
    out_dir = Path(out_dir)
    t_start = time.monotonic()
    run_id = store.start_run(now, dry_run=dry_run, mode=mode)
    names = {**(source_names or {}), **{s.id: s.name for s in sources}}
    local_today = schedule.local_date(now)
    issue_dir = out_dir / f"{local_today.isoformat()}-r{run_id}"
    send_day = schedule.is_send_day(local_today)

    def _elapsed_now() -> datetime:
        return now + timedelta(seconds=time.monotonic() - t_start)

    # 1. collect
    col = _Collected()
    enrich_stats: dict | None = None
    fresh: dict[str, SharedEnrichment] = {}
    collect_error: str | None = None
    try:
        _fetch_sources(col, sources, store, run_id, now, dry_run, _elapsed_now)
        if enrichment is not None:
            fresh, enrich_stats, enrich_calls = _score_backlog(enrichment, store, names, now)
            if enrich_calls:  # recorded before delivering, which may still fail
                _record_claude_calls(store, run_id, _elapsed_now(), lambda: _enrich_calls(enrich_calls))
            alert = _enrichment_alert(enrich_stats)
            if alert is not None:
                col.alerts.append(alert)
    except Exception as e:  # noqa: BLE001
        logger.exception("collecting failed; nothing is delivered this run")
        collect_error = f"collecting failed: {type(e).__name__}: {e}"
    alerts = col.alerts

    loaded = subscribers
    problems = tuple(loaded.problems) if loaded is not None else ()
    sub_error = loaded.error if loaded is not None else None
    delivering = deliver and loaded is not None and mode in ("send", "dry-run") and send_day
    issues: list[IssueReport] = []
    preview: IssueReport | None = None
    admin: dict | None = None
    errors: list[str] = [collect_error] if collect_error else []
    deliver_crashed = admin_must_fail = False

    if delivering and sub_error:
        logger.error("could not read the subscribers: %s", sub_error)
        if mode == "send":
            errors.append(f"could not read the subscribers: {sub_error}")
    elif loaded is not None and mode != "preview" and not delivering:
        logger.info("collect only: %s", "not a send day" if not send_day else "delivery not requested")

    if collect_error is None:
        with ExitStack() as stack:
            mailer = None
            if mode in ("send", "preview"):
                mailer = Mailer(stack.enter_context(open_session(sender)), sleep=sleep,
                                deadline=deadline, clock=clock)

            # 2. deliver
            if delivering and not sub_error:
                try:
                    issues = deliver_all(
                        store, loaded.subscribers, taxonomy, run_id=run_id, mode=mode, now=now,
                        local_today=local_today, issue_dir=issue_dir, names=names, mailer=mailer,
                        admin_email=admin_email, fresh=fresh, when=_elapsed_now,
                    )
                except Exception as e:  # noqa: BLE001
                    deliver_crashed = True
                    addresses = [admin_email, *(s.email for s in loaded.subscribers)]
                    errors.append(f"delivery failed: {log_crash('delivery failed', e, addresses)}")

            # 3. preview
            if mode == "preview":
                target = find_subscriber(loaded.subscribers, preview_as) if not sub_error else None
                if sub_error:
                    errors.append(f"could not read the subscribers: {sub_error}")
                elif target is None:
                    errors.append("no subscriber matches the preview target (--as: profile_id, uid or email)")
                else:
                    try:
                        preview = preview_issue(
                            store, target, taxonomy, run_id=run_id, now=now, local_today=local_today,
                            issue_dir=issue_dir, names=names, mailer=mailer, admin_email=admin_email,
                            fresh=fresh, when=_elapsed_now,
                        )
                    except Exception as e:  # noqa: BLE001
                        err = log_crash("building the preview failed", e, [admin_email, target.email])
                        errors.append(f"preview failed: {err}")
                    else:
                        if preview.status == "failed":
                            errors.append(preview.error or "preview failed")

            # 4. admin email
            counts = _delivery_counts(loaded, issues, mode)
            failed = tuple((r.profile_id, r.error or "failed") for r in issues if r.status == "failed")
            must = bool(failed or sub_error or counts["deferred"] or deliver_crashed)
            changes, since = (), None
            if mode in ("send", "dry-run") and loaded is not None and not sub_error:
                try:
                    since = changes_cutoff(store, now)
                    changes = changes_since(loaded, since)
                except Exception as e:  # noqa: BLE001  (the type only: record content stays out of logs)
                    logger.error("finding the subscription changes failed (%s)", type(e).__name__)
                else:
                    if changes:
                        logger.info("%d subscription change(s) since %s", len(changes), since.isoformat())
            if mode in ("send", "dry-run") and (must or alerts or problems or changes):
                report = AdminReport(
                    run_date=local_today, run_id=run_id, alerts=tuple(alerts), problems=problems,
                    failed=failed, subscribers_error=sub_error,
                    counts={("dry-run" if k == "dry_run" else k): v for k, v in counts.items()},
                    changes=changes, changes_since=since,
                )
                admin = send_admin(store, report, mode=mode, issue_dir=issue_dir, must=must, mailer=mailer,
                                   admin_email=admin_email, when=_elapsed_now)
                admin_must_fail = must and admin["status"] == "failed"
    counts = _delivery_counts(loaded, issues, mode)
    admin_failed = admin is not None and (admin["status"] == "failed" or bool(admin["error"]))

    n_ok = counts["sent"] + counts.get("dry_run", 0)
    if (
        errors
        or (sources and col.n_failed == len(sources))
        or (counts["due"] and n_ok == 0 and counts["failed"])
        or admin_must_fail
    ):
        status = "failed"
    elif (col.n_failed or _n_unscored(enrich_stats) or counts["failed"] or counts["deferred"]
          or admin_failed or problems or sub_error):
        status = "partial"
    else:
        status = "ok"
    error = "; ".join(errors) if errors else None

    elapsed = time.monotonic() - t_start
    delivery = {
        "send_day": send_day,
        "delivered": bool(delivering and not sub_error and collect_error is None),
        **counts,
        "problems": len(problems),
        "subscribers_error": sub_error,
        "issues": [r.as_stats() for r in issues],
    }
    stats: dict[str, Any] = {
        "sources": col.source_stats,
        "items_inserted": col.n_inserted,
        "alerts": [{"source_id": a.source_id, "kind": a.kind, "detail": a.detail} for a in alerts],
        "duration_s": round(elapsed, 3),
        "mode": mode,
        "delivery": delivery,
    }
    if preview is not None:
        stats["preview"] = preview.as_stats()
    if admin is not None:
        stats["admin"] = {k: admin[k] for k in ("status", "subject", "message_id", "error", "reason")}
    if enrich_stats is not None:
        stats["enrichment"] = enrich_stats
    extraction = _extraction_stats(col.fetch_calls)
    if extraction is not None:
        stats["extraction"] = extraction
    # Run totals over every Claude call: enrichment plus fetch-time extraction.
    all_calls = (enrich_stats["calls"] if enrich_stats else []) + [
        c for calls in col.fetch_calls.values() for c in calls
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
                "delivery": delivery,
                "admin": stats.get("admin"),
                "stats": stats,
                "out_dir": str(issue_dir) if issue_dir.is_dir() else None,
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
        "run %d %s: %d new item(s), %d alert(s), %d/%d source(s) failed; %d subscriber(s), %d due, "
        "%d sent, %d empty, %d failed, %d waiting, %d deferred; %.1fs",
        run_id, status, col.n_inserted, len(alerts), col.n_failed, len(sources), counts["subscribers"],
        counts["due"], counts["sent"], counts["empty"], counts["failed"], counts["waiting"], counts["deferred"],
        elapsed,
    )
    return RunReport(
        run_id=run_id,
        status=status,
        mode=mode,
        alerts=alerts,
        stats=stats,
        error=error,
        issues=issues,
        admin=admin,
        preview=preview,
        out_dir=issue_dir,
        items_inserted=col.n_inserted,
        errors=col.errors,
    )
