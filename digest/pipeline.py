"""One digest run: fetch every source, store new items, compose what the reader hasn't seen, log."""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from digest.compose import render, subject as make_subject
from digest.models import Digest, DigestItem, SourceAlert
from digest.sources.base import SourceConfig, run_fetcher
from digest.store import Store

logger = logging.getLogger(__name__)

DEFAULT_LOG_PATH = Path("logs/runs.jsonl")
ERROR_DETAIL_MAX = 200
# Undelivered items older than this (by first_seen_at) are never shown, so a long outage
# can't turn the next digest into a flood.
DELIVERY_MAX_AGE = timedelta(days=7)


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
    error: str | None = None  # set when composing / writing the digest failed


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
    dry_run: bool = True,
    log_path: str | Path | None = DEFAULT_LOG_PATH,
    source_names: dict[str, str] | None = None,
) -> RunReport:
    """Run the whole pipeline once. ``now`` must be tz-aware (UTC).

    The digest holds every item not yet delivered to ``profile_id`` (first seen in the
    last DELIVERY_MAX_AGE), not just the items inserted by this run, so items stored by a
    run that crashed later are shown next time. ``source_names`` maps source ids to display
    names for items of sources not in ``sources`` (e.g. with ``--only``).
    """
    out_dir = Path(out_dir)
    t_start = time.monotonic()
    run_id = store.start_run(now, dry_run=dry_run)
    names = {**(source_names or {}), **{s.id: s.name for s in sources}}

    alerts: list[SourceAlert] = []
    source_stats: dict[str, dict] = {}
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

        stat = source_stats[source.id] = {
            "ok": result.ok,
            "error": result.error,
            "warnings": list(result.warnings),
            "found": len(result.items),
            "new": len(new),
            "duration_s": round(result.duration_s, 3),
            "since": since.isoformat(),
        }
        logger.info(
            "source %s: %s found=%d new=%d (%.1fs)",
            source.id, "ok" if result.ok else "FAILED", len(result.items), len(new), result.duration_s,
        )

        if not result.ok:
            n_failed += 1
            alerts.append(SourceAlert(source.id, source.name, "failed", _truncate(result.error)))
            continue

        if result.warnings:
            logger.warning("source %s degraded: %s", source.id, "; ".join(result.warnings))
            alerts.append(
                SourceAlert(source.id, source.name, "degraded", _truncate("; ".join(result.warnings)))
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
    digest_items: list[DigestItem] = []
    error: str | None = None
    try:
        pending = store.undelivered_items(profile_id, now - DELIVERY_MAX_AGE)
        # Only the fields below reach the digest. RawItem.snippet is untrusted and stays out.
        digest_items = [
            DigestItem(
                title=it.title,
                url=it.url,
                source_id=it.source_id,
                source_name=names.get(it.source_id, it.source_id),
                published_at=it.published_at,
                author=it.author,
            )
            for it in pending
        ]
        digest = Digest(
            run_date=local_now.date(),
            items=digest_items,
            alerts=alerts,
            sources_checked=len(sources),
            enriched=False,
        )
        subject = make_subject(digest)
        html, text = render(digest)

        out_dir.mkdir(parents=True, exist_ok=True)
        html_path.write_text(html, encoding="utf-8")
        text_path.write_text(text, encoding="utf-8")

        # Items count as delivered only once the digest exists. M4: move this to after a
        # successful SMTP send, so a failed send leaves them for the next run.
        delivered_at = now + timedelta(seconds=time.monotonic() - t_start)
        store.mark_delivered(profile_id, run_id, [it.url for it in pending], delivered_at)
    except Exception as e:  # noqa: BLE001
        logger.exception("building the digest failed; items stay undelivered for the next run")
        error = f"{type(e).__name__}: {e}"
        digest_items = []

    if error is not None or (sources and n_failed == len(sources)):
        status = "failed"
    elif n_failed:
        status = "partial"
    else:
        status = "ok"

    elapsed = time.monotonic() - t_start
    stats = {
        "sources": source_stats,
        "items_new": len(digest_items),
        "items_inserted": n_inserted,
        "alerts": [{"source_id": a.source_id, "kind": a.kind, "detail": a.detail} for a in alerts],
        "duration_s": round(elapsed, 3),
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
                "profile_id": profile_id,
                "subject": subject,
                "stats": stats,
                "html_path": str(html_path) if error is None else None,
                "text_path": str(text_path) if error is None else None,
                "tokens": None,  # filled in milestone 3
                "cost_usd": None,  # filled in milestone 3
            },
        )

    logger.info(
        "run %d %s: %d item(s) in digest (%d newly stored), %d alert(s), %d/%d source(s) failed, %.1fs — %s",
        run_id, status, len(digest_items), n_inserted, len(alerts), n_failed, len(sources), elapsed, subject,
    )
    return RunReport(
        run_id=run_id,
        status=status,
        subject=subject,
        html_path=html_path,
        text_path=text_path,
        items_new=len(digest_items),
        alerts=alerts,
        stats=stats,
        error=error,
    )
