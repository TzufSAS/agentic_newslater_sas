"""Command line: ``python -m digest run --dry-run``."""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from digest.pipeline import DEFAULT_LOG_PATH, run_pipeline
from digest.registry import load_profile_id, load_registry
from digest.store import Store

log = logging.getLogger("digest")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="digest", description="Daily SAS digest pipeline")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="fetch sources and build the digest")
    run.add_argument("--dry-run", action="store_true", help="build the digest but do not send it")
    run.add_argument("--sources", default="sources.yaml", help="source registry (default: sources.yaml)")
    run.add_argument("--profile", default="profile.yaml", help="reader profile (default: profile.yaml)")
    run.add_argument("--db", default=None, help="SQLite path (default: data/dry-run.db with --dry-run, else data/digest.db)")
    run.add_argument("--out", default="out", help="output directory for digest-YYYY-MM-DD-r<run id>.html/.txt")
    run.add_argument("--log", default=str(DEFAULT_LOG_PATH), help="JSONL run log path")
    run.add_argument("--only", default=None, help="comma-separated source ids to run")
    return p


def _run(args: argparse.Namespace) -> int:
    if not args.dry_run:
        print("Sending is not implemented until milestone 4; use --dry-run", file=sys.stderr)
        return 2

    try:
        sources = load_registry(args.sources)
        profile_id = load_profile_id(args.profile)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    all_names = {s.id: s.name for s in sources}

    if args.only:
        wanted = [s.strip() for s in args.only.split(",") if s.strip()]
        unknown = sorted(set(wanted) - {s.id for s in sources})
        if unknown:
            print(f"error: unknown or disabled source id(s): {', '.join(unknown)}", file=sys.stderr)
            return 2
        sources = [s for s in sources if s.id in wanted]
    if not sources:
        print("error: no enabled sources to run", file=sys.stderr)
        return 2

    import digest.sources  # noqa: F401  (registers the rss and scraper fetchers)

    db_path = args.db or ("data/dry-run.db" if args.dry_run else "data/digest.db")
    with Store(db_path) as store:
        report = run_pipeline(
            sources, store, datetime.now(UTC), args.out,
            profile_id=profile_id, dry_run=args.dry_run, log_path=args.log, source_names=all_names,
        )

    print(f"Subject:  {report.subject}")
    print(f"Status:   {report.status}")
    if report.error:
        print(f"Error:    {report.error} (items stay undelivered for the next run)")
    print(f"New items: {report.items_new}")
    if report.alerts:
        print("Alerts:")
        for a in report.alerts:
            print(f"  - [{a.kind}] {a.source_name}: {a.detail}")
    else:
        print("Alerts:   none")
    print("Sources:")
    for sid, st in report.stats["sources"].items():
        state = ("degraded" if st["warnings"] else "ok") if st["ok"] else "FAILED"
        print(f"  - {sid}: {state} found={st['found']} new={st['new']} {st['duration_s']:.1f}s")
    if not report.error:
        print(f"HTML:     {report.html_path}")
        print(f"Text:     {report.text_path}")
    print(f"DB:       {db_path}")
    return 1 if report.status == "failed" else 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        stream=sys.stderr,
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return _run(args)
    return 2
