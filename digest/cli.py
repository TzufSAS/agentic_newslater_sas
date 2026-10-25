"""Command line: ``python -m digest run [--dry-run | --preview --as ID] [--if-due] [--subscribers SPEC]``,
``python -m digest subscribers`` (the admin's subscriber list, see digest.admin_cmd) and
``python -m digest fetch`` (run sources' fetchers once, read-only, to reproduce an error; see
digest.fetch_cmd).

One run collects (fetch every source, store new items, one shared Claude scoring call), then
delivers per subscriber (see digest.pipeline and digest.deliver). Local time is Asia/Jerusalem.

Modes:
  * no flag (send): real DB. On a send day (Sun-Thu) every subscriber who is due gets their
    issue, then the admin email goes out if something needs attention. On Fri/Sat it only
    collects (and says so). The time of day does not matter.
  * ``--if-due`` (send only, used by the scheduler): the run gate. Before 06:45: skip.
    Fri/Sat, or 12:00 or later: collect only, or skip if today was already collected. A send
    day before 12:00: load the subscribers; if any is due (or they could not be read) deliver,
    else collect only, or skip if today was already collected.
  * ``--dry-run``: files only (default DB ``data/dry-run.db``); records issues only in a
    dry-run DB. Without ``--subscribers`` it only collects. It also sets DIGEST_DRY_RUN=1 in
    the process, so the sender refuses even if something tried to build one.
  * ``--preview --as ID``: one subscriber's issue (ID = profile_id, uid or email), as if it were
    due now, emailed to ADMIN_EMAIL only with a "[Preview] " subject; records only that send.

Config: ``--sources`` (sources.yaml), ``--topics`` (topics.yaml: the taxonomy Claude scores
items against), ``--subscribers file:<path> | firestore`` (default: $DIGEST_SUBSCRIBERS; send
and preview need one). A bad file or flag combination exits 2.

``--errors-json PATH``: write the run's source error records (digest.diagnostics, the
investigator's input) to PATH, whenever the run gets past its configuration checks: after the
run, and with ``errors: []`` (``run_id: null``) when ``--if-due`` skips or a preview stops early.

Reads ``.env`` at startup (ANTHROPIC_API_KEY, DIGEST_MODEL, DIGEST_FALLBACK_MODEL, LOG_LEVEL,
SMTP_SERVER, SMTP_PORT, EMAIL_USERNAME, EMAIL_PASSWORD, ADMIN_EMAIL, DIGEST_SUBSCRIBERS,
DIGEST_DEADLINE_S); variables already set in the environment win. DIGEST_DEADLINE_S: seconds
after start from which no new email is started (unset = no deadline). Secrets and email
addresses are never printed.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time as time_mod
from datetime import UTC, datetime, time, timedelta
from pathlib import Path

from dotenv import load_dotenv

from digest import admin_cmd, fetch_cmd, schedule
from digest.deliver import due_spec, find_subscriber
from digest.diagnostics import write_errors_json
from digest.enrich import DEFAULT_FALLBACK_MODEL, DEFAULT_MODEL
from digest.pipeline import DEFAULT_LOG_PATH, EnrichOptions, RunReport, run_digest
from digest.registry import load_registry
from digest.send import DRY_RUN_ENV_VAR, SendConfigError, SmtpSender, admin_email_from_env
from digest.store import Store
from digest.subscribers import FileSubscribers, LoadResult, SubscriberSource
from digest.topics import DEFAULT_TOPICS_PATH, Taxonomy, load_taxonomy

# --if-due: the scheduler fires at 07:10 local (backup crons 04:15 and 05:15 UTC); a run does
# nothing before SEND_NOT_BEFORE and starts no subscriber email from SEND_NOT_AFTER on.
SEND_NOT_BEFORE = time(6, 45)
SEND_NOT_AFTER = time(12, 0)
SUBSCRIBERS_ENV_VAR = "DIGEST_SUBSCRIBERS"
DEADLINE_ENV_VAR = "DIGEST_DEADLINE_S"

log = logging.getLogger("digest")


class ConfigError(ValueError):
    """A usage or configuration error: the CLI exits 2."""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="digest", description="SAS digest pipeline")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="collect, then deliver each subscriber's issue")
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="files only; records issues only in a dry-run DB, never in a live DB")
    mode.add_argument("--preview", action="store_true",
                      help="email one subscriber's issue (--as) to ADMIN_EMAIL with a '[Preview] ' subject")
    run.add_argument("--as", dest="preview_as", default=None, metavar="ID",
                     help="with --preview: the subscriber (profile_id, uid or email)")
    run.add_argument("--if-due", action="store_true",
                     help="send mode only: the scheduler's gate (skip before 06:45 local, collect only "
                          "on Fri/Sat and from 12:00, deliver only if someone is due)")
    run.add_argument("--subscribers", default=None, metavar="SPEC",
                     help=f"file:<path> or firestore (default: ${SUBSCRIBERS_ENV_VAR})")
    run.add_argument("--require-db", action="store_true",
                     help="fail (exit 2) if the database file does not exist instead of creating it")
    run.add_argument("--sources", default="sources.yaml", help="source registry (default: sources.yaml)")
    run.add_argument("--topics", default=str(DEFAULT_TOPICS_PATH),
                     help=f"topic taxonomy Claude scores items against (default: {DEFAULT_TOPICS_PATH})")
    run.add_argument("--db", default=None, help="SQLite path (default: data/dry-run.db with --dry-run, else data/digest.db)")
    run.add_argument("--out", default="out", help="output directory (one <date>-r<run id>/ folder per run)")
    run.add_argument("--log", default=str(DEFAULT_LOG_PATH), help="JSONL run log path")
    run.add_argument("--only", default=None, help="comma-separated source ids to run")
    run.add_argument("--model", default=None,
                     help=f"Claude model for the enrichment call (default: $DIGEST_MODEL or {DEFAULT_MODEL})")
    run.add_argument("--no-enrich", action="store_true",
                     help="with --dry-run only: skip the Claude call (unscored items are not shown)")
    run.add_argument("--errors-json", default=None, metavar="PATH",
                     help="write the run's source error records (failed / degraded) to PATH as JSON")
    admin_cmd.add_parser(sub)
    fetch_cmd.add_parser(sub)
    return p


def make_client():
    """The production Anthropic client (reads ANTHROPIC_API_KEY). Tests replace this."""
    import anthropic

    return anthropic.Anthropic(max_retries=2, timeout=120)


def make_sender():
    """The production sender (Office365 SMTP from env). Tests replace this."""
    return SmtpSender.from_env()


def make_subscriber_source(spec: str) -> SubscriberSource:
    """``file:<path>`` -> FileSubscribers; ``firestore`` -> FirestoreSubscribers.from_env()
    (FIREBASE_PROJECT_ID, FIREBASE_SERVICE_ACCOUNT, else Application Default Credentials looked
    up when the subscribers load). ConfigError otherwise (messages never echo the spec or a secret)."""
    spec = (spec or "").strip()
    if spec.startswith("file:"):
        path = spec[len("file:"):].strip()
        if not path:
            raise ConfigError("--subscribers file: needs a path (file:<path>)")
        return FileSubscribers(path)
    if spec == "firestore":
        from digest.firestore_source import FirestoreSubscribers, SubscriberSourceConfigError

        try:
            return FirestoreSubscribers.from_env()
        except SubscriberSourceConfigError as e:
            raise ConfigError(str(e)) from None
    raise ConfigError("--subscribers must be file:<path> or firestore")


def utcnow() -> datetime:
    """The clock. Tests replace this."""
    return datetime.now(UTC)


def throttle_sleep(seconds: float) -> None:
    """The pause between two emails (digest.deliver.SEND_INTERVAL_S). Tests replace this."""
    time_mod.sleep(seconds)


def _mode(args: argparse.Namespace) -> str:
    return "dry-run" if args.dry_run else "preview" if args.preview else "send"


def _deadline(started: float) -> float | None:
    raw = (os.environ.get(DEADLINE_ENV_VAR) or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        seconds = -1.0
    if not seconds > 0:
        raise ConfigError(f"{DEADLINE_ENV_VAR} must be a positive number of seconds")
    return started + seconds


def _local_day_bounds(local_today) -> tuple[datetime, datetime]:
    """[local midnight, next local midnight) of ``local_today``, as UTC instants."""
    start = datetime.combine(local_today, time(0), tzinfo=schedule.TZ)
    end = datetime.combine(local_today + timedelta(days=1), time(0), tzinfo=schedule.TZ)
    return start.astimezone(UTC), end.astimezone(UTC)


def load_subscribers(source: SubscriberSource, taxonomy: Taxonomy) -> LoadResult:
    """``source.load``, turning an unexpected exception into a load error (its text could hold
    record content, so only the exception type is kept)."""
    try:
        return source.load(taxonomy)
    except Exception as e:  # noqa: BLE001
        log.error("loading the subscribers failed (%s)", type(e).__name__)
        return LoadResult((), (), error=f"loading the subscribers failed ({type(e).__name__})")


def _gate(store: Store, source: SubscriberSource, taxonomy: Taxonomy, now: datetime):
    """--if-due: (skip reason or None, deliver, subscribers loaded for the run or None)."""
    local = now.astimezone(schedule.TZ)
    today = local.date()
    tz = schedule.TZ.key
    if local.time() < SEND_NOT_BEFORE:
        return f"too early: {local:%H:%M} {tz} is before {SEND_NOT_BEFORE:%H:%M}", False, None
    collected = store.collected_on(*_local_day_bounds(today))
    if not schedule.is_send_day(today) or local.time() >= SEND_NOT_AFTER:
        why = (f"no issues go out on {local:%A}s" if not schedule.is_send_day(today)
               else f"no issues are sent from {SEND_NOT_AFTER:%H:%M} {tz} on")
        if collected:
            return f"{why}, and today's data is already collected", False, None
        log.info("collect only: %s", why)
        return None, False, None
    loaded = load_subscribers(source, taxonomy)
    if loaded.error:
        log.error("could not read the subscribers; running so the admin email reports it")
        return None, True, loaded
    due = [s.profile_id for s in loaded.subscribers if due_spec(store, s, today, now) is not None]
    if due:
        log.info("%d subscriber(s) due today", len(due))
        return None, True, loaded
    if collected:
        return "nobody is due and today's data is already collected", False, None
    log.info("nobody is due; collecting only")
    return None, False, loaded


def _enrich_options(args: argparse.Namespace, taxonomy: Taxonomy) -> EnrichOptions | None:
    if args.no_enrich:
        return None
    model = args.model or os.environ.get("DIGEST_MODEL") or DEFAULT_MODEL
    fallback = os.environ.get("DIGEST_FALLBACK_MODEL", DEFAULT_FALLBACK_MODEL) or None
    if fallback == model:
        fallback = None
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print(
            "warning: ANTHROPIC_API_KEY is not set (environment or .env); new items stay unscored "
            "and are not shown until a later run scores them.",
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


def _check_flags(args: argparse.Namespace, mode: str) -> None:
    if args.if_due and mode != "send":
        raise ConfigError("--if-due only works in send mode (not with --dry-run or --preview)")
    if args.preview_as is not None and mode != "preview":
        raise ConfigError("--as only works with --preview")
    if mode == "preview" and not (args.preview_as or "").strip():
        raise ConfigError("--preview needs --as <profile_id|uid|email>")
    if args.no_enrich and mode != "dry-run":
        raise ConfigError("--no-enrich only works with --dry-run (a real send needs scored items)")


def _write_errors(args: argparse.Namespace, run_id: int | None, mode: str, errors: list) -> None:
    """--errors-json. A failure to write it is reported but does not change the run's exit code."""
    if not args.errors_json:
        return
    try:
        path = write_errors_json(args.errors_json, run_id=run_id, mode=mode, errors=errors)
    except OSError as e:
        print(f"warning: could not write --errors-json {args.errors_json}: {e}", file=sys.stderr)
    else:
        print(f"Errors:   {len(errors)} source error record(s) in {path}")


def _run(args: argparse.Namespace) -> int:
    started = time_mod.monotonic()
    mode = _mode(args)
    if mode == "dry-run":
        # Fail-safe: nothing in a dry run sends email; with this set the sender refuses as well.
        os.environ[DRY_RUN_ENV_VAR] = "1"
    try:
        _check_flags(args, mode)
        deadline = _deadline(started)
        spec = args.subscribers if args.subscribers is not None else os.environ.get(SUBSCRIBERS_ENV_VAR)
        source = make_subscriber_source(spec) if (spec or "").strip() else None
        if source is None and mode != "dry-run":
            raise ConfigError(f"{mode} needs --subscribers (or ${SUBSCRIBERS_ENV_VAR})")
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    db_path = args.db or ("data/dry-run.db" if mode == "dry-run" else "data/digest.db")
    if args.require_db and not Path(db_path).is_file():
        print(f"error: database {db_path} does not exist (--require-db); refusing to start fresh",
              file=sys.stderr)
        return 2

    try:
        sources = load_registry(args.sources)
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

    sender, admin_email = None, None
    if mode != "dry-run":
        try:
            admin_email = admin_email_from_env()
            sender = make_sender()
        except SendConfigError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
    else:
        try:  # optional: only shown (as ADMIN_EMAIL in out/ files) in empty weekly/monthly issues
            admin_email = admin_email_from_env()
        except SendConfigError:
            admin_email = None

    now = utcnow()
    local = now.astimezone(schedule.TZ)
    local_today = local.date()
    with Store(db_path, kind="dry-run" if mode == "dry-run" else "live") as store:
        if mode != "dry-run" and store.db_kind != "live":
            print(f"error: {db_path} is a {store.db_kind} database; refusing to email from it",
                  file=sys.stderr)
            return 2

        loaded: LoadResult | None = None
        deliver = True
        if args.if_due:
            reason, deliver, loaded = _gate(store, source, taxonomy, now)
            if reason is not None:
                log.info("not due, skipping: %s", reason)
                print(f"Skipped:  {reason}")
                _write_errors(args, None, mode, [])
                return 0
        elif mode == "send":
            deliver = schedule.is_send_day(local_today)
            if deliver:
                loaded = load_subscribers(source, taxonomy)
            else:
                print(f"Note:     no issues go out on {local:%A}s; collecting only")
        elif mode == "preview":
            loaded = load_subscribers(source, taxonomy)
            if loaded.error:
                print(f"error: could not read the subscribers: {loaded.error}", file=sys.stderr)
                _write_errors(args, None, mode, [])
                return 1
            if find_subscriber(loaded.subscribers, args.preview_as) is None:
                print("error: no subscriber matches --as (give a profile_id, uid or email)", file=sys.stderr)
                _write_errors(args, None, mode, [])
                return 1
        else:  # dry-run
            if source is None:
                print(f"Note:     no --subscribers (or ${SUBSCRIBERS_ENV_VAR}); collecting only, no issues are built")
            else:
                loaded = load_subscribers(source, taxonomy)
                if not schedule.is_send_day(local_today):
                    print(f"Note:     no issues go out on {local:%A}s; collecting only")

        import digest.sources  # noqa: F401  (registers the rss and scraper fetchers)

        enrich_opts = _enrich_options(args, taxonomy)
        report = run_digest(
            sources, store, now, args.out,
            mode=mode, enrichment=enrich_opts, taxonomy=taxonomy, subscribers=loaded, deliver=deliver,
            sender=sender, admin_email=admin_email, preview_as=args.preview_as,
            log_path=args.log, source_names=all_names, sleep=throttle_sleep, deadline=deadline,
        )
        db_kind = store.db_kind

    _print_report(report, mode, db_path, db_kind)
    _write_errors(args, report.run_id, mode, report.errors)
    return 1 if report.status == "failed" else 0


def _usd(v) -> str:
    return "$%.4f" % v if v is not None else "n/a"


def _print_report(report: RunReport, mode: str, db_path: str, db_kind: str) -> None:
    """The run summary for the console / Actions log: never an email address."""
    print(f"Mode:     {mode}")
    print(f"Status:   {report.status}")
    if report.error:
        print(f"Error:    {report.error}")
    print(f"New items: {report.items_inserted}")
    en = report.stats.get("enrichment")
    ex = report.stats.get("extraction")
    total = report.stats.get("claude_total") or {}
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

    d = report.stats.get("delivery") or {}
    if d.get("delivered"):
        line = (f"Delivery: {d['subscribers']} subscriber(s), {d['due']} due: {d['sent']} sent, "
                f"{d['empty']} empty, {d['failed']} failed, {d['waiting']} waiting, {d['deferred']} deferred")
        if mode == "dry-run":
            line += f", {d.get('dry_run', 0)} dry-run"
            if db_kind != "dry-run":
                line += " (live DB: dry runs record nothing)"
        print(line)
        for r in report.issues:
            bits = f"  - {r.profile_id}: {r.kind} {r.status}, {r.n_shown} item(s)"
            if r.html_path is not None:
                bits += f", {r.html_path}"
            if r.error:
                bits += f" ({r.error})"
            print(bits)
    elif mode != "preview":
        why = "not a send day" if not d.get("send_day") else "collect only"
        print(f"Delivery: none ({why})")
    if d.get("subscribers_error"):
        print(f"Subscribers: could not be read: {d['subscribers_error']}")
    elif d.get("problems"):
        print(f"Subscribers: {d['problems']} record problem(s), see the admin email")
    if report.preview is not None:
        p = report.preview
        line = f"Preview:  {p.profile_id}: {p.kind} {p.status}, {p.n_shown} item(s)"
        if p.message_id:
            line += f", Message-ID {p.message_id}"
        print(line)
        if p.html_path is not None:
            print(f"HTML:     {p.html_path}")
            print(f"Text:     {p.text_path}")
    a = report.admin
    if a is not None:
        line = f"Admin:    {a['status']}"
        if a.get("message_id"):
            line += f", Message-ID {a['message_id']}"
        if a.get("reason"):
            line += f" ({a['reason']})"
        if a.get("error"):
            line += f" ({a['error']})"
        if a.get("html_path") is not None and a["status"] == "written":
            line += f", {a['html_path']}"
        print(line)
    if report.alerts:
        print("Alerts:")
        for al in report.alerts:
            print(f"  - [{al.kind}] {al.source_name}: {al.detail}")
    else:
        print("Alerts:   none")
    print("Sources:")
    for sid, st in report.stats["sources"].items():
        state = ("degraded" if st["warnings"] else "ok") if st["ok"] else "FAILED"
        print(f"  - {sid}: {state} found={st['found']} new={st['new']} {st['duration_s']:.1f}s")
    if report.out_dir is not None and report.out_dir.is_dir():
        print(f"Out:      {report.out_dir}")
    print(f"DB:       {db_path}")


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
    if args.command == "subscribers":
        return admin_cmd.run(args)
    if args.command == "fetch":
        return fetch_cmd.run(args)
    return 2
