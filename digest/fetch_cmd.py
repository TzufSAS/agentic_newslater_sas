"""``python -m digest fetch``: run sources' fetchers once, read-only, and say what failed.

The safe way to reproduce a source error. The investigator (the CI job that runs after a run with
source errors) calls it before and after a fix; a maintainer can too. Each selected source runs
through ``run_fetcher`` (fallback included) with the window a first run would use (its
``lookback_days`` plus one day, or the last ``--since-days`` days). One line per source is
printed, and ``--json`` writes an error record per failed or degraded source in the same shape
as ``run --errors-json`` (digest.diagnostics), so before and after compare directly.

It touches nothing else: DIGEST_DRY_RUN=1 is set first (the sender refuses), and there is no
database, no topics, no Claude scoring, no subscribers, no sender and no out/ files; the only
writes are ``--json`` and ``--dump``. (A ``claude_extract`` source still makes its extraction
call: that is how it fetches.)

Stricter than a run, which has the history to judge by: a source counts as degraded when it has
warnings or when its fallback had to be used (the primary failed and the fallback worked).

Selecting: source ids, ``--all`` (every enabled source) or ``--from-errors FILE`` (the sources of
an errors.json), exactly one of them.

``--dump DIR``: per source, ``DIR/<source id>/`` gets every response body
(``http-<attempt>-<n>-<status>.<ext>``, secret env values replaced, at most 5 MB each) with an
``index.json`` of the requests, and the scrapers' own debug pages ($DIGEST_DEBUG_DIR points
there while the source runs). The bodies are UNTRUSTED web content.

Console lines never carry a secret (URLs and errors are scrubbed) or an email address.

Exit codes: 0 every selected source ok, 1 any failed or degraded, 2 usage or configuration error.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from digest.diagnostics import (
    SCHEMA_VERSION,
    TEXT_MAX,
    ErrorRecord,
    HttpRecorder,
    build_error_record,
    error_source_ids,
    main_event,
    read_errors_json,
    scrub,
    scrub_bytes,
    shorten,
    utc_iso,
    write_json_atomic,
)
from digest.registry import load_registry
from digest.send import DRY_RUN_ENV_VAR
from digest.sources.base import FetchResult, SourceConfig, run_fetcher
from scrapers import DEBUG_DIR_ENV

_STATES = {"ok": "ok", "degraded": "degraded", "failed": "FAILED"}
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# Content type (substring) -> extension of a dumped body; anything else is .bin.
_EXTENSIONS = (("html", "html"), ("json", "json"), ("xml", "xml"), ("rss", "xml"), ("atom", "xml"),
               ("javascript", "js"), ("text/", "txt"))

_EPILOG = """\
Read-only: no email (DIGEST_DRY_RUN=1 is set), no database, no Claude scoring, no out/ files.

Examples:
  python -m digest fetch yt-sassoftware
  python -m digest fetch --from-errors out/errors.json --json out/fetch.json
  python -m digest fetch --sources tests/fixtures/sources_broken.yaml --all --dump out/dump
"""


class UsageError(ValueError):
    """Bad arguments or configuration: exit 2."""


def add_parser(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """Register the ``fetch`` subcommand (called by digest.cli.build_parser)."""
    p = sub.add_parser(
        "fetch",
        help="run sources' fetchers once, read-only, and report what failed (no email, no DB)",
        description="Fetch sources once, read-only, to reproduce a source error.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("source_ids", nargs="*", metavar="SOURCE_ID", help="ids of the sources to fetch")
    p.add_argument("--all", action="store_true", help="every enabled source")
    p.add_argument("--from-errors", default=None, metavar="FILE",
                   help="the sources of an errors.json (written by run --errors-json)")
    p.add_argument("--since-days", type=int, default=None, metavar="N",
                   help="fetch the last N days (default: each source's lookback_days + 1, as on a first run)")
    p.add_argument("--json", dest="json_out", default=None, metavar="OUT",
                   help="write the per-source results and the error records to OUT")
    p.add_argument("--dump", default=None, metavar="DIR",
                   help="keep every response body and the scrapers' debug pages under DIR/<source id>/")
    p.add_argument("--sources", default="sources.yaml", help="source registry (default: sources.yaml)")
    return p


@dataclass
class _Outcome:
    source: SourceConfig
    since: datetime
    result: FetchResult
    state: str  # ok | degraded | failed
    record: ErrorRecord | None


def _select(args: argparse.Namespace) -> list[SourceConfig]:
    if bool(args.source_ids) + bool(args.all) + bool(args.from_errors) != 1:
        raise UsageError("give source ids, --all or --from-errors FILE (exactly one of them)")
    if args.since_days is not None and args.since_days < 1:
        raise UsageError("--since-days must be at least 1")
    try:
        registry = load_registry(args.sources)
    except ValueError as e:
        raise UsageError(str(e)) from None
    if args.all:
        if not registry:
            raise UsageError(f"no enabled sources in {args.sources}")
        return registry
    if args.from_errors:
        try:
            wanted = error_source_ids(read_errors_json(args.from_errors))
        except ValueError as e:
            raise UsageError(str(e)) from None
        if not wanted:
            raise UsageError(f"{args.from_errors} lists no source errors; nothing to fetch")
    else:
        wanted = list(dict.fromkeys(args.source_ids))
    by_id = {s.id: s for s in registry}
    unknown = [sid for sid in wanted if sid not in by_id]
    if unknown:
        raise UsageError(f"unknown or disabled source id(s): {shorten(scrub(', '.join(unknown)), 300)}")
    return [by_id[sid] for sid in wanted]


@contextmanager
def _debug_dir(path: Path | None) -> Iterator[None]:
    """$DIGEST_DEBUG_DIR = ``path`` while one source runs (scrapers.save_debug writes there)."""
    if path is None:
        yield
        return
    before = os.environ.get(DEBUG_DIR_ENV)
    os.environ[DEBUG_DIR_ENV] = str(path)
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(DEBUG_DIR_ENV, None)
        else:
            os.environ[DEBUG_DIR_ENV] = before


def _extension(content_type: str | None) -> str:
    ct = (content_type or "").lower()
    return next((ext for key, ext in _EXTENSIONS if key in ct), "bin")


def _write_dump(path: Path, source: SourceConfig, since: datetime, rec: HttpRecorder) -> None:
    """The bodies of every attempt's requests (one child recorder per attempt) plus index.json."""
    path.mkdir(parents=True, exist_ok=True)
    index = []
    for attempt, child in enumerate(rec.children, 1):
        for n, (event, body) in enumerate(zip(child.events, child.bodies), 1):
            name = None
            if body:  # None: the request raised (or streamed); b"": nothing to keep (a redirect)
                name = f"http-{attempt}-{n}-{event['status'] or 'error'}.{_extension(event['content_type'])}"
                (path / name).write_bytes(scrub_bytes(body))
            index.append({"attempt": attempt, "fetcher": child.label, "n": n, **event, "file": name})
    write_json_atomic(path / "index.json", {"source_id": source.id, "since": utc_iso(since), "requests": index})


def _alert(result: FetchResult, state: str) -> str:
    """What fetch saw, in one short line (the record's ``alert``; a run puts the email's text there)."""
    if state == "failed":
        return shorten(f"fetch: failed: {result.error or 'unknown error'}")
    parts = []
    if result.fallback_used and result.attempts:
        primary, fallback = result.attempts[0]["fetcher"], result.attempts[-1]["fetcher"]
        parts.append(f"primary ({primary}) failed, the {fallback} fallback worked "
                     f"(primary error: {shorten(result.primary_error, 120)})")
    parts.extend(result.warnings)
    return shorten(f"fetch: degraded: {'; '.join(parts)}")


def _fetch_one(
    source: SourceConfig, now: datetime, args: argparse.Namespace, when: Callable[[], datetime]
) -> _Outcome:
    days = args.since_days if args.since_days is not None else source.lookback_days + 1
    since = now - timedelta(days=days)
    dump = Path(args.dump) / source.id if args.dump else None
    with _debug_dir(dump), HttpRecorder(keep_bodies=dump is not None) as rec:
        result = run_fetcher(source, since)
    if dump is not None:
        try:
            _write_dump(dump, source, since, rec)
        except OSError as e:
            print(f"warning: could not write the dump of {source.id} to {dump}: {e}", file=sys.stderr)
    if not result.ok:
        state = "failed"
    elif result.warnings or result.fallback_used:
        state = "degraded"
    else:
        state = "ok"
    record = None
    if state != "ok":
        record = build_error_record(source, result, kind=state, alert=_alert(result, state), at=when())
    return _Outcome(source, since, result, state, record)


def _line(o: _Outcome) -> str:
    r = o.result
    line = f"  - {o.source.id}: {_STATES[o.state]} found={len(r.items)} {r.duration_s:.1f}s"
    if r.fallback_used:
        line += " (fallback used)"
    if o.record is not None:
        _, event = main_event(o.record.attempts)
        if event is not None:
            got = event["status"] if event["status"] is not None else (event["error"] or "?").split(":", 1)[0]
            line += f"  {o.record.endpoint} -> {got}"
        line += f" ({shorten(o.record.error)})"
    return _EMAIL.sub("<email>", line)


def _source_entry(o: _Outcome) -> dict:
    r = o.result
    return {
        "source_id": o.source.id,
        "ok": r.ok,
        "degraded": o.state == "degraded",
        "fallback_used": r.fallback_used,
        "found": len(r.items),
        "warnings": [scrub(w, TEXT_MAX) for w in r.warnings],
        "error": scrub(r.error, TEXT_MAX),
        "duration_s": round(r.duration_s, 3),
        "since": utc_iso(o.since),
    }


def run(args: argparse.Namespace) -> int:
    os.environ[DRY_RUN_ENV_VAR] = "1"  # first: nothing in this process may send email
    # Imported here, not at the top: digest.cli imports this module to register the subcommand.
    # Called through the module so that tests can replace utcnow.
    from digest import cli

    try:
        sources = _select(args)
    except UsageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    import digest.sources  # noqa: F401  (registers the rss and scraper fetchers)

    now = cli.utcnow()
    started = time.monotonic()

    def when() -> datetime:
        return now + timedelta(seconds=time.monotonic() - started)

    print(f"Fetch:    {len(sources)} source(s), read-only (no email, no database)")
    outcomes = []
    for source in sources:
        outcomes.append(_fetch_one(source, now, args, when))
        print(_line(outcomes[-1]))
    counts = {state: sum(o.state == state for o in outcomes) for state in _STATES}
    print(f"Result:   {counts['ok']} ok, {counts['degraded']} degraded, {counts['failed']} failed")

    if args.json_out:
        doc = {
            "schema_version": SCHEMA_VERSION,
            "mode": "fetch",
            "generated_at": utc_iso(when()),
            "since": utc_iso(min(o.since for o in outcomes)),  # the earliest; each source has its own
            "sources": [_source_entry(o) for o in outcomes],
            "errors": [o.record.as_dict() for o in outcomes if o.record is not None],
        }
        try:
            path = write_json_atomic(args.json_out, doc)
        except OSError as e:
            print(f"error: could not write --json {args.json_out}: {e}", file=sys.stderr)
            return 2
        print(f"JSON:     {path}")
    if args.dump:
        print(f"Dump:     {args.dump}")
    return 0 if counts["ok"] == len(outcomes) else 1
