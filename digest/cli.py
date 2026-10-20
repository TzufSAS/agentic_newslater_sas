"""Command line: ``python -m digest run [--dry-run | --preview] [--if-due]``.

Modes (see digest.pipeline):
  * ``--dry-run``: files only (default DB ``data/dry-run.db``).
  * ``--preview``: real DB, emails a "[Preview] " copy, marks nothing.
  * no flag (send): real DB, emails the digest, marks items delivered after the send.
  * ``--if-due`` (send only, used by the scheduler): exit 0 without fetching unless it is
    at least 06:45 local time and no digest was sent yet today.

Config: ``--sources`` (sources.yaml), ``--profile`` (profile.yaml: reader id and timezone),
``--topics`` (topics.yaml: the taxonomy Claude scores items against). A bad file exits 2.

Reads ``.env`` at startup (ANTHROPIC_API_KEY, DIGEST_MODEL, DIGEST_FALLBACK_MODEL, LOG_LEVEL,
SMTP_SERVER, SMTP_PORT, EMAIL_USERNAME, EMAIL_PASSWORD, EMAIL_RECIPIENTS); variables already
set in the environment win. Secrets are never printed.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import UTC, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from digest.enrich import DEFAULT_FALLBACK_MODEL, DEFAULT_MODEL
from digest.pipeline import DEFAULT_LOG_PATH, EnrichOptions, run_pipeline
from digest.registry import load_profile, load_registry
from digest.send import SendConfigError, SmtpSender, recipients_from_env
from digest.store import Store
from digest.topics import DEFAULT_TOPICS_PATH, Taxonomy, load_taxonomy

# --if-due: the scheduler's crons fire at 04:15 and 05:15 UTC; this gate picks the one that
# lands at/after 06:45 in Asia/Jerusalem (07:15 local in both winter and summer time).
SEND_NOT_BEFORE = time(6, 45)

log = logging.getLogger("digest")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="digest", description="Daily SAS digest pipeline")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="fetch sources and build the digest")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="build the digest files only; never marks items delivered in a live DB")
    mode.add_argument("--preview", action="store_true",
                      help="email a '[Preview] ' copy to EMAIL_RECIPIENTS; marks nothing delivered")
    run.add_argument("--if-due", action="store_true",
                     help="send mode only: skip (exit 0) before 06:45 local time or if today's "
                          "digest was already sent")
    run.add_argument("--require-db", action="store_true",
                     help="fail (exit 2) if the database file does not exist instead of creating it")
    run.add_argument("--sources", default="sources.yaml", help="source registry (default: sources.yaml)")
    run.add_argument("--profile", default="profile.yaml",
                     help="reader profile: id and timezone (default: profile.yaml)")
    run.add_argument("--topics", default=str(DEFAULT_TOPICS_PATH),
                     help=f"topic taxonomy Claude scores items against (default: {DEFAULT_TOPICS_PATH})")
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


def make_sender():
    """The production sender (Office365 SMTP from env). Tests replace this."""
    return SmtpSender.from_env()


def utcnow() -> datetime:
    """The clock. Tests replace this."""
    return datetime.now(UTC)


def _mode(args: argparse.Namespace) -> str:
    return "dry-run" if args.dry_run else "preview" if args.preview else "send"


def _not_due_reason(store: Store, profile_id: str, now: datetime, tz: ZoneInfo) -> str | None:
    """Why a scheduled send should not run now (None = it is due)."""
    local = now.astimezone(tz)
    if local.time() < SEND_NOT_BEFORE:
        return f"too early: {local:%H:%M} {tz.key} is before {SEND_NOT_BEFORE:%H:%M}"
    last = store.last_sent_at(profile_id)
    if last is not None and last.astimezone(tz).date() == local.date():
        return f"today's digest was already sent at {last.astimezone(tz):%H:%M} {tz.key}"
    return None


def _enrich_options(args: argparse.Namespace, taxonomy: Taxonomy) -> EnrichOptions | None:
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
        return EnrichOptions(taxonomy, None, model, fallback, unavailable_reason="ANTHROPIC_API_KEY is not set")
    try:
        client = make_client()
    except Exception as e:  # noqa: BLE001
        print(f"warning: could not create the Claude client ({type(e).__name__}); continuing without it",
              file=sys.stderr)
        return EnrichOptions(taxonomy, None, model, fallback,
                             unavailable_reason=f"Claude client error: {type(e).__name__}")
    return EnrichOptions(taxonomy, client, model, fallback)


def _run(args: argparse.Namespace) -> int:
    mode = _mode(args)
    if args.if_due and mode != "send":
        print("error: --if-due only works in send mode (not with --dry-run or --preview)", file=sys.stderr)
        return 2
    db_path = args.db or ("data/dry-run.db" if mode == "dry-run" else "data/digest.db")
    if args.require_db and not Path(db_path).is_file():
        print(f"error: database {db_path} does not exist (--require-db); refusing to start fresh",
              file=sys.stderr)
        return 2

    try:
        sources = load_registry(args.sources)
        profile = load_profile(args.profile)
        taxonomy = load_taxonomy(args.topics)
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
    try:
        tz = ZoneInfo(profile.timezone)
    except Exception:  # noqa: BLE001
        print(f"error: unknown timezone {profile.timezone!r} in {args.profile}", file=sys.stderr)
        return 2

    sender, recipients = None, []
    if mode != "dry-run":
        try:
            recipients = recipients_from_env()
            sender = make_sender()
        except SendConfigError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2

    now = utcnow()
    with Store(db_path, kind="dry-run" if mode == "dry-run" else "live") as store:
        if mode != "dry-run" and store.db_kind != "live":
            print(f"error: {db_path} is a {store.db_kind} database; refusing to email from it",
                  file=sys.stderr)
            return 2
        if args.if_due:
            reason = _not_due_reason(store, profile.id, now, tz)
            if reason is not None:
                log.info("not due, skipping: %s", reason)
                print(f"Skipped:  {reason}")
                return 0

        import digest.sources  # noqa: F401  (registers the rss and scraper fetchers)

        enrich_opts = _enrich_options(args, taxonomy)
        report = run_pipeline(
            sources, store, now, args.out,
            profile_id=profile.id, tz=profile.timezone, mode=mode, sender=sender, recipients=recipients,
            log_path=args.log, source_names=all_names, enrichment=enrich_opts,
        )

    print(f"Mode:     {mode}")
    print(f"Subject:  {report.subject}")
    print(f"Status:   {report.status}")
    if report.error:
        print(f"Error:    {report.error} (items stay undelivered for the next run)")
    if report.send:
        print(f"Sent:     {report.send['kind']} to {report.send['recipients']} recipient(s), "
              f"Message-ID {report.send['message_id']}")
    elif mode == "dry-run":
        print(f"Sent:     nothing (dry run; {report.marked_delivered} item(s) marked delivered"
              f"{'' if store.db_kind == 'dry-run' else ', live DB is never marked by dry runs'})")
    print(f"New items: {report.items_new}")
    en = report.stats.get("enrichment")
    ex = report.stats.get("extraction")
    total = report.stats.get("claude_total") or {}

    def _usd(v):
        return "$%.4f" % v if v is not None else "n/a"

    if en is None:
        print("Claude:   skipped (--no-enrich)")
    else:
        models = ", ".join(en.get("models") or []) or f"{en['model']} (not called)"
        print(f"Claude:   {models}")
    if ex is not None:
        print(f"Extract:  {ex['calls']} call(s) ({', '.join(ex['models'])}) for "
              f"{', '.join(ex['by_source'])}: {_usd(ex['cost_usd'])}")
    if en is not None or ex is not None:
        tokens = total.get("tokens")
        if tokens:
            print(f"Tokens:   in={tokens['input']} out={tokens['output']} "
                  f"cache_write={tokens['cache_creation']} cache_read={tokens['cache_read']}")
        split = ""
        if ex is not None:
            split = (f" (enrichment {_usd(total.get('enrichment_cost_usd')) if en else 'skipped'}, "
                     f"extraction {_usd(total.get('extraction_cost_usd'))})")
        print(f"Cost:     {_usd(total.get('cost_usd'))}{split}")
    if en is not None:
        print(f"Scored:   {en['n_enriched']} of {en['n_pending']} item(s) needing it "
              f"(topics v{en['taxonomy_version']})")
        if "n_shown" in en:
            print(f"Digest:   {en['n_cached']} scored earlier; shown {en['n_shown']}, "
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
