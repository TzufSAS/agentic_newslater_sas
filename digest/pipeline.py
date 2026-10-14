"""One digest run: fetch every source, dedupe through the store, compose, write files, log."""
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


@dataclass
class RunReport:
    run_id: int
    status: str  # ok | partial | failed
    subject: str
    html_path: Path
    text_path: Path
    items_new: int
    alerts: list[SourceAlert]
    stats: dict = field(default_factory=dict)


def _truncate(text: str | None, limit: int = ERROR_DETAIL_MAX) -> str:
    text = " ".join((text or "unknown error").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _since_for(source: SourceConfig, base: datetime | None, now: datetime) -> datetime:
    """Start of the fetch window for one source.

    The window is the later-reaching of "since the last successful run" and "lookback_days
    ago", pushed back by one extra day. The extra day is deliberate: blog dates are
    date-only (stored as 12:00 UTC), so an article published today can look older than the
    previous run's start. The store dedupes on URL, so re-fetching the overlap is free.
    """
    lookback_start = now - timedelta(days=source.lookback_days)
    return min(base if base is not None else lookback_start, lookback_start) - timedelta(days=1)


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
    tz: str = "Asia/Jerusalem",
    dry_run: bool = True,
    log_path: str | Path | None = DEFAULT_LOG_PATH,
) -> RunReport:
    """Run the whole pipeline once. ``now`` must be tz-aware (UTC)."""
    out_dir = Path(out_dir)
    t_start = time.monotonic()
    run_id = store.start_run(now, dry_run=dry_run)
    base = store.last_successful_run_start()
    names = {s.id: s.name for s in sources}

    digest_items: list[DigestItem] = []
    alerts: list[SourceAlert] = []
    source_stats: dict[str, dict] = {}
    n_failed = 0

    for source in sources:
        since = _since_for(source, base, now)
        # run_fetcher never raises; the store calls are guarded too so one source can't stop the rest.
        result = run_fetcher(source, since)
        new = []
        try:
            new = store.add_items(run_id, result.items, now)
            store.record_source_run(run_id, result, len(new), now)
        except Exception as e:  # noqa: BLE001
            logger.exception("store error for source %s", source.id)
            result.ok = False
            result.error = f"StoreError: {type(e).__name__}: {e}"
            new = []

        source_stats[source.id] = {
            "ok": result.ok,
            "error": result.error,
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

        # Only the fields below reach the digest. RawItem.snippet is untrusted and stays out.
        for it in new:
            digest_items.append(
                DigestItem(
                    title=it.title,
                    url=it.url,
                    source_id=it.source_id,
                    source_name=names.get(it.source_id, source.name),
                    published_at=it.published_at,
                    author=it.author,
                )
            )

        quiet = store.silent_days(source.id, now)
        if quiet is not None and quiet >= source.silent_after_days:
            alerts.append(SourceAlert(source.id, source.name, "silent", f"no new items for {quiet} days"))

    local_now = now.astimezone(ZoneInfo(tz))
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
    stem = f"digest-{local_now.date().isoformat()}"
    html_path = out_dir / f"{stem}.html"
    text_path = out_dir / f"{stem}.txt"
    html_path.write_text(html, encoding="utf-8")
    text_path.write_text(text, encoding="utf-8")

    if sources and n_failed == len(sources):
        status = "failed"
    elif n_failed:
        status = "partial"
    else:
        status = "ok"

    elapsed = time.monotonic() - t_start
    stats = {
        "sources": source_stats,
        "items_new": len(digest_items),
        "alerts": [{"source_id": a.source_id, "kind": a.kind, "detail": a.detail} for a in alerts],
        "duration_s": round(elapsed, 3),
    }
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
                "subject": subject,
                "stats": stats,
                "html_path": str(html_path),
                "text_path": str(text_path),
                "tokens": None,  # filled in milestone 3
                "cost_usd": None,  # filled in milestone 3
            },
        )

    logger.info(
        "run %d %s: %d new item(s), %d alert(s), %d/%d source(s) failed, %.1fs — %s",
        run_id, status, len(digest_items), len(alerts), n_failed, len(sources), elapsed, subject,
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
    )
