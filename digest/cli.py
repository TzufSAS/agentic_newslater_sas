"""Command line: ``python -m digest run --dry-run``.

Reads ``.env`` at startup (ANTHROPIC_API_KEY, DIGEST_MODEL, DIGEST_FALLBACK_MODEL, LOG_LEVEL);
variables already set in the environment win. Secrets are never printed.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

from digest.enrich import DEFAULT_FALLBACK_MODEL, DEFAULT_MODEL
from digest.pipeline import DEFAULT_LOG_PATH, EnrichOptions, run_pipeline
from digest.registry import load_profile, load_registry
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
    run.add_argument("--model", default=None,
                     help=f"Claude model for the enrichment call (default: $DIGEST_MODEL or {DEFAULT_MODEL})")
    run.add_argument("--no-enrich", action="store_true",
                     help="skip the Claude call: show every new item grouped by source, unscored")
    return p


def make_client():
    """The production Anthropic client (reads ANTHROPIC_API_KEY). Tests replace this."""
    import anthropic

    return anthropic.Anthropic(max_retries=2, timeout=120)


def _enrich_options(args: argparse.Namespace, profile) -> EnrichOptions | None:
    if args.no_enrich:
        return None
    model = args.model or os.environ.get("DIGEST_MODEL") or DEFAULT_MODEL
    fallback = os.environ.get("DIGEST_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL) or None
    if fallback == model:
        fallback = None
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print(
            "warning: ANTHROPIC_API_KEY is not set (environment or .env); building the digest "
            "without Claude summaries. Items stay undelivered until they are enriched.",
            file=sys.stderr,
        )
        return EnrichOptions(profile, None, model, fallback, unavailable_reason="ANTHROPIC_API_KEY is not set")
    try:
        client = make_client()
    except Exception as e:  # noqa: BLE001
        print(f"warning: could not create the Claude client ({type(e).__name__}); continuing without it",
              file=sys.stderr)
        return EnrichOptions(profile, None, model, fallback,
                             unavailable_reason=f"Claude client error: {type(e).__name__}")
    return EnrichOptions(profile, client, model, fallback)


def _run(args: argparse.Namespace) -> int:
    if not args.dry_run:
        print("Sending is not implemented until milestone 4; use --dry-run", file=sys.stderr)
        return 2

    try:
        sources = load_registry(args.sources)
        profile = load_profile(args.profile)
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

    enrich_opts = _enrich_options(args, profile)

    db_path = args.db or ("data/dry-run.db" if args.dry_run else "data/digest.db")
    with Store(db_path) as store:
        report = run_pipeline(
            sources, store, datetime.now(UTC), args.out,
            profile_id=profile.id, dry_run=args.dry_run, log_path=args.log, source_names=all_names,
            enrichment=enrich_opts,
        )

    print(f"Subject:  {report.subject}")
    print(f"Status:   {report.status}")
    if report.error:
        print(f"Error:    {report.error} (items stay undelivered for the next run)")
    print(f"New items: {report.items_new}")
    en = report.stats.get("enrichment")
    if en is None:
        print("Claude:   skipped (--no-enrich)")
    else:
        tokens = en.get("tokens")
        cost = en.get("cost_usd")
        models = ", ".join(en.get("models") or []) or f"{en['model']} (not called)"
        print(f"Claude:   {models}")
        if tokens:
            print(f"Tokens:   in={tokens['input']} out={tokens['output']} "
                  f"cache_write={tokens['cache_creation']} cache_read={tokens['cache_read']}")
        print(f"Cost:     {'$%.4f' % cost if cost is not None else 'n/a'}")
        if "n_shown" in en:
            print(f"Enriched: {en['n_enriched']} now, {en['n_cached']} earlier; shown {en['n_shown']}, "
                  f"score 0: {en['n_scored_zero']}, beyond cap: {en['n_beyond_cap']}, "
                  f"unenriched: {en['n_unenriched']}")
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
    load_dotenv()  # never overrides variables that are already set
    logging.basicConfig(
        stream=sys.stderr,
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = build_parser().parse_args(argv)
    if args.command == "run":
        return _run(args)
    return 2
