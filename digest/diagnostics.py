"""Diagnostics for source errors: the HTTP a fetch made, and errors.json for the investigator.

The admin email only carries one-line source alerts. To reproduce and explain a failed or
degraded source, the investigator (a CI job running Claude Code after a run with source errors)
needs more: which request failed, with what status, what the server sent back, and the traceback.

* ``HttpRecorder`` records every HTTP request made through ``requests`` while it is active
  (``with HttpRecorder() as rec: ...``). ``requests.adapters.HTTPAdapter.send`` is wrapped once,
  at import; with no recorder active the wrapper just calls the original. It never changes
  behaviour: the same response object comes back and the same exception is re-raised. Per
  request it keeps method, URL, status, content type, elapsed time and a short body sample. The
  sample is taken from the body requests itself downloaded, later (the wrapper never reads a
  body), so a ``stream=True`` request gets none. ``run_fetcher`` runs each attempt (primary,
  fallback) under its own recorder; recorders nest, and an outer one also sees those requests.
* ``ErrorRecord`` / ``build_error_record``: one failed or degraded source, structured.
* ``write_errors_json`` / ``read_errors_json``: the file ``run --errors-json`` writes and
  ``fetch --from-errors`` reads (schema_version 1).

Everything that is written out is scrubbed (``scrub``): values of secret environment variables
(and the two email-address variables) are replaced, control characters removed, and URLs lose
their userinfo and the values of query parameters whose name looks secret. Response samples
are UNTRUSTED text from the web: whoever reads them must treat them as data, never instructions.
"""
from __future__ import annotations

import contextvars
import dataclasses
import json
import logging
import os
import re
import tempfile
import time
import traceback as traceback_mod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote_plus, urlsplit, urlunsplit

from requests.adapters import HTTPAdapter

if TYPE_CHECKING:
    from digest.sources.base import FetchResult, SourceConfig

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
SAMPLE_MAX = 2_000  # characters of a response body kept per request
TEXT_MAX = 4_000  # characters of an error text or a traceback
FULL_BODY_MAX = 5 * 1024 * 1024  # bytes of a body kept per response with keep_bodies (fetch --dump)
MAX_FAILED_EVENTS = 20  # per attempt: the first failed requests ...
MAX_LAST_EVENTS = 10  # ... plus the last ones (see cap_events)
KINDS = ("failed", "degraded")

# ---------------------------------------------------------------- scrubbing

REDACTED = "REDACTED"
# Values of these variables are replaced wherever they appear, plus any variable whose name ends
# like a secret (_SECRET_ENV_NAME). The email-address variables are not secrets, but addresses
# must not reach errors.json or a console either.
SENSITIVE_ENV_VARS = (
    "GITHUB_TOKEN", "GH_TOKEN", "ANTHROPIC_API_KEY", "FIXER_ANTHROPIC_API_KEY", "EMAIL_PASSWORD",
    "FIREBASE_SERVICE_ACCOUNT", "ACTIONS_RUNTIME_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "EMAIL_USERNAME", "ADMIN_EMAIL",
)
_SECRET_ENV_NAME = re.compile(r"(TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|SERVICE_ACCOUNT)$")
MIN_SECRET_LEN = 8  # shorter values are too likely to match ordinary text
# Keys of a service-account JSON (FIREBASE_SERVICE_ACCOUNT) whose values are scrubbed on their own.
_JSON_SECRET_KEYS = ("private_key", "private_key_id", "client_email", "client_id")

# Query parameter names that look secret, matched per word of the name ("access_token",
# "X-Amz-Signature", "apiKey"), so "author" or "keyword" are left alone.
_SECRET_WORDS = frozenset({"token", "key", "sig", "signature", "password", "passwd", "secret", "auth",
                           "authorization", "apikey", "credential", "credentials"})
_SECRET_SUFFIXES = ("token", "key", "secret", "password", "signature")

# C0/C1 controls except tab and newline, bidi overrides (trojan-source tricks) and lone surrogates.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f‪-‮⁦-⁩\ud800-\udfff]")
_USERINFO = re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@?#]+@")
_QUERY_PARAM = re.compile(r"([?&;])([^=&;\s#'\"<>?]+)=([^&;\s#'\"<>]*)")


def is_secret_name(name: str) -> bool:
    """Does a query parameter name look like it carries a secret?"""
    words = [w for w in re.split(r"[^a-z0-9]+", unquote_plus(name).lower()) if w]
    return any(w in _SECRET_WORDS or w.endswith(_SECRET_SUFFIXES) for w in words)


def _candidates(value: str) -> list[str]:
    value = value.strip()
    out = [value]
    if value.startswith("{"):
        try:
            data = json.loads(value)
        except ValueError:
            data = None
        if isinstance(data, dict):
            out.extend(str(data[k]).strip() for k in _JSON_SECRET_KEYS if data.get(k))
    return out


def _secret_values() -> list[tuple[str, str]]:
    """(variable name, value) of every set sensitive variable, longest value first. Read each
    time, so a scrub always sees the current environment."""
    found: dict[str, str] = {}
    for name, value in os.environ.items():
        if not value or not (name in SENSITIVE_ENV_VARS or _SECRET_ENV_NAME.search(name.upper())):
            continue
        for v in _candidates(value):
            if len(v) >= MIN_SECRET_LEN:
                found.setdefault(v, name)
    return sorted(((n, v) for v, n in found.items()), key=lambda nv: -len(nv[1]))


def _redact_param(m: re.Match) -> str:
    sep, name, _value = m.groups()
    return f"{sep}{name}={REDACTED}" if is_secret_name(name) else m.group(0)


def truncate(text: str, limit: int) -> str:
    """Keep the head (error messages start with what matters)."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def truncate_tail(text: str, limit: int) -> str:
    """Keep the tail (a traceback ends with the innermost frame and the exception)."""
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


def shorten(text: str | None, limit: int = 200) -> str:
    """One line of at most ``limit`` characters (console lines and fetch alerts)."""
    return truncate(" ".join((text or "").split()), limit)


def scrub(text: str | None, limit: int | None = None, *, tail: bool = False) -> str | None:
    """``text`` without control characters, secret env values, URL userinfo and secret query
    values; then cut to ``limit`` (keeping the head, or the tail with ``tail=True``)."""
    if text is None:
        return None
    text = _CONTROL.sub("", str(text))
    for name, value in _secret_values():
        if value in text:
            text = text.replace(value, f"[{REDACTED}:{name}]")
    text = _USERINFO.sub(r"\1", text)
    text = _QUERY_PARAM.sub(_redact_param, text)
    if limit is not None:
        text = truncate_tail(text, limit) if tail else truncate(text, limit)
    return text


def scrub_bytes(body: bytes) -> bytes:
    """A full response body (fetch --dump) with the secret env values replaced; nothing else is
    changed, so the body stays usable as a test fixture."""
    for name, value in _secret_values():
        raw = value.encode("utf-8", "ignore")
        if raw and raw in body:
            body = body.replace(raw, f"[{REDACTED}:{name}]".encode())
    return body


def redact_url(url: str) -> str:
    """``url`` without userinfo and with the values of secret-looking query parameters replaced."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return scrub(url) or ""
    pairs = []
    for pair in parts.query.split("&") if parts.query else []:
        name, eq, _value = pair.partition("=")
        pairs.append(f"{name}={REDACTED}" if eq and is_secret_name(name) else pair)
    netloc = parts.netloc.rpartition("@")[2]
    return scrub(urlunsplit((parts.scheme, netloc, parts.path, "&".join(pairs), parts.fragment))) or ""


def format_traceback(exc: BaseException) -> str:
    """The exception's full traceback, at most TEXT_MAX characters (the tail)."""
    return truncate_tail("".join(traceback_mod.format_exception(exc)), TEXT_MAX)


def utc_iso(at: datetime) -> str:
    """``2026-10-25T04:10:07Z``; a naive datetime is taken as UTC."""
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------- HTTP recording

_ACTIVE: contextvars.ContextVar[tuple[HttpRecorder, ...]] = contextvars.ContextVar(
    "digest_http_recorders", default=()
)


def _sample(content: bytes, encoding: str | None) -> str:
    # Only the first bytes are decoded, with the encoding the headers gave (requests' charset
    # detection would scan the whole body). Scrubbed before the cut, so a secret that straddles
    # the cut is still replaced.
    head = content[: SAMPLE_MAX * 4]
    try:
        text = head.decode(encoding or "utf-8", errors="replace")
    except LookupError:
        text = head.decode("utf-8", errors="replace")
    return (scrub(text) or "")[:SAMPLE_MAX]


class _Entry:
    """One request, shared by every recorder that was active when it was made. The body part
    (``bytes``, ``sample``, the kept body) is filled in by ``settle``, once requests has
    downloaded the body; until then the entry holds the response."""

    __slots__ = ("event", "response", "stream", "keep_body", "body", "settled")

    def __init__(self, event: dict, response: Any, stream: bool, keep_body: bool):
        self.event = event
        self.response = response
        self.stream = stream
        self.keep_body = keep_body
        self.body: bytes | None = None
        self.settled = response is None

    def settle(self) -> None:
        if self.settled:
            return
        self.settled = True
        response, self.response = self.response, None
        if self.stream:
            return
        try:
            content = getattr(response, "_content", None)  # what requests downloaded; never trigger a read
            if not isinstance(content, bytes):
                return
            self.event["bytes"] = len(content)
            self.event["sample"] = _sample(content, response.encoding)
            if self.keep_body:
                self.body = content[:FULL_BODY_MAX]
        except Exception:  # noqa: BLE001 - recording must never break a fetch
            logger.debug("could not sample a response body", exc_info=True)


class HttpRecorder:
    """Records every request made through ``requests`` while active (a context manager).

    ``events`` is one dict per request, in order: method, url (redacted), status, content_type,
    elapsed_s, bytes, sample (at most SAMPLE_MAX characters, scrubbed) and error ("Type: message"
    when the request raised; then status and the body fields are None). Recorders nest: a request
    is recorded by every active recorder, and ``children`` lists the recorders started directly
    inside this one (run_fetcher starts one per attempt, ``label`` = the fetcher). With
    ``keep_bodies`` (inherited by children when None) ``bodies`` holds each response body, at
    most FULL_BODY_MAX bytes, unscrubbed (``scrub_bytes`` before writing one out).
    """

    def __init__(self, label: str | None = None, *, keep_bodies: bool | None = None):
        self.label = label
        self.keep_bodies = keep_bodies
        self.children: list[HttpRecorder] = []
        self._entries: list[_Entry] = []
        self._pending: list[_Entry] = []
        self._token: contextvars.Token | None = None

    def __enter__(self) -> HttpRecorder:
        stack = _ACTIVE.get()
        if stack:
            stack[-1].children.append(self)
            if self.keep_bodies is None:
                self.keep_bodies = stack[-1].keep_bodies
        self.keep_bodies = bool(self.keep_bodies)
        self._token = _ACTIVE.set((*stack, self))
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._settle()
        if self._token is not None:
            _ACTIVE.reset(self._token)
            self._token = None

    def _add(self, entry: _Entry) -> None:
        self._entries.append(entry)
        if not entry.settled:
            self._pending.append(entry)

    def _settle(self) -> None:
        for entry in self._pending:
            entry.settle()
        self._pending.clear()

    @property
    def events(self) -> list[dict]:
        self._settle()
        return [dict(e.event) for e in self._entries]

    @property
    def bodies(self) -> list[bytes | None]:
        self._settle()
        return [e.body if self.keep_bodies else None for e in self._entries]


def _new_event(request: Any) -> dict:
    return {
        "method": str(request.method or "GET").upper(),
        "url": redact_url(str(request.url)),
        "status": None,
        "content_type": None,
        "elapsed_s": None,
        "bytes": None,
        "sample": None,
        "error": None,
    }


def _record(stack: tuple[HttpRecorder, ...], event: dict, response: Any, stream: bool) -> None:
    entry = _Entry(event, response, stream, keep_body=any(r.keep_bodies for r in stack))
    for rec in stack:
        rec._add(entry)


def _recording_send(self: HTTPAdapter, request: Any, *args: Any, **kwargs: Any) -> Any:
    """The HTTPAdapter.send wrapper (see the module docstring)."""
    stack = _ACTIVE.get()
    if not stack:
        return _original_send(self, request, *args, **kwargs)
    try:
        # Every earlier request of this thread is finished by now (requests reads a body before
        # it returns or follows a redirect), so their responses can be sampled and let go.
        for rec in stack:
            rec._settle()
        event: dict | None = _new_event(request)
        stream = bool(kwargs.get("stream", args[0] if args else False))
    except Exception:  # noqa: BLE001 - recording must never break a request
        logger.debug("could not record a request", exc_info=True)
        event = None
    start = time.monotonic()
    try:
        response = _original_send(self, request, *args, **kwargs)
    except Exception as e:
        if event is not None:
            try:
                event["elapsed_s"] = round(time.monotonic() - start, 3)
                event["error"] = scrub(f"{type(e).__name__}: {e}", TEXT_MAX)
                _record(stack, event, None, stream)
            except Exception:  # noqa: BLE001
                logger.debug("could not record a failed request", exc_info=True)
        raise
    if event is not None:
        try:
            event["elapsed_s"] = round(time.monotonic() - start, 3)
            event["status"] = getattr(response, "status_code", None)
            event["content_type"] = scrub(response.headers.get("Content-Type"), 200)
            _record(stack, event, response, stream)
        except Exception:  # noqa: BLE001
            logger.debug("could not record a response", exc_info=True)
    return response


_original_send = HTTPAdapter.send


def install() -> None:
    """Wrap ``HTTPAdapter.send`` (done at import). Idempotent: a second call, or a reload of
    this module, finds the wrapper in place and keeps the true original underneath it."""
    global _original_send
    current = HTTPAdapter.send
    original = getattr(current, "_digest_original", current)
    _original_send = original
    _recording_send._digest_original = original  # type: ignore[attr-defined]
    HTTPAdapter.send = _recording_send  # type: ignore[method-assign]


install()


# ---------------------------------------------------------------- attempts and error records


def is_failed_event(event: dict) -> bool:
    status = event.get("status")
    return bool(event.get("error")) or (isinstance(status, int) and status >= 400)


def cap_events(events: Sequence[dict]) -> list[dict]:
    """At most MAX_FAILED_EVENTS failed requests (the first ones) plus the last MAX_LAST_EVENTS,
    in their order: the failures and how the attempt ended, without every request of a big
    scrape."""
    n = len(events)
    keep = set(range(max(0, n - MAX_LAST_EVENTS), n))
    keep.update([i for i, ev in enumerate(events) if is_failed_event(ev)][:MAX_FAILED_EVENTS])
    return [events[i] for i in sorted(keep)]


def attempt_record(
    fetcher: str,
    *,
    ok: bool,
    error: str | None,
    traceback: str | None,
    events: Sequence[dict],
    duration_s: float,
    warnings: Iterable[str] = (),
) -> dict:
    """One entry of FetchResult.attempts. ``http_total`` counts every request, ``http`` keeps
    the ones cap_events picks."""
    return {
        "fetcher": fetcher,
        "ok": bool(ok),
        "error": error,
        "traceback": traceback,
        "warnings": list(warnings),
        "duration_s": round(duration_s, 3),
        "http_total": len(events),
        "http": cap_events(events),
    }


@dataclass
class ErrorRecord:
    """One failed or degraded source, as errors.json carries it (see build_error_record)."""

    source_id: str
    source_name: str
    kind: str  # failed | degraded
    fetcher: str  # "rss", "scraper/youtube_page", ...: the attempt the endpoint comes from
    endpoint: str | None  # "GET <url>" of the main failing request
    status_code: int | None
    error: str  # the full error text (not the 200-character alert), scrubbed, <= TEXT_MAX
    traceback: str | None  # <= TEXT_MAX (the tail)
    response_sample: str | None  # UNTRUSTED, <= SAMPLE_MAX
    response_content_type: str | None
    timestamp: str  # UTC ISO-8601 ("...Z"), when the fetch finished
    alert: str  # the text of the admin email's alert (or fetch's own short description)
    attempts: list[dict] = field(default_factory=list)  # primary, then fallback: attempt_record()

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def _fetcher_label(type_: str, scraper: Any = None) -> str:
    return f"{type_}/{scraper}" if scraper else str(type_)


def _clean_attempt(a: dict) -> dict:
    return {
        "fetcher": str(a.get("fetcher") or "?"),
        "ok": bool(a.get("ok")),
        "error": scrub(a.get("error"), TEXT_MAX),
        "traceback": scrub(a.get("traceback"), TEXT_MAX, tail=True),
        "warnings": [scrub(w, TEXT_MAX) for w in a.get("warnings") or []],
        "duration_s": a.get("duration_s"),
        "http_total": a.get("http_total", len(a.get("http") or [])),
        "http": [dict(ev) for ev in a.get("http") or []],
    }


def main_event(attempts: Sequence[dict]) -> tuple[dict | None, dict | None]:
    """(attempt, request) the record is about.

    The first attempt that failed and made requests; within it the last failed request (status
    >= 400 or an exception), else its last request (e.g. a 200 that was not a feed). Without such
    an attempt, the last request of the last attempt that made any (with the first failed
    attempt, if there is one, still naming the fetcher)."""
    for a in attempts:
        if not a["ok"] and a["http"]:
            failed = [ev for ev in a["http"] if is_failed_event(ev)]
            return a, (failed[-1] if failed else a["http"][-1])
    first_failed = next((a for a in attempts if not a["ok"]), None)
    for a in reversed(attempts):
        if a["http"]:
            return first_failed or a, a["http"][-1]
    return first_failed, None


def _default_error(result: FetchResult, kind: str, primary: str) -> str:
    if kind == "failed":
        return result.error or "unknown error"
    parts = []
    if result.fallback_used:
        parts.append(f"primary ({primary}) failed: {result.primary_error or 'unknown error'}")
    parts.extend(result.warnings)
    return "; ".join(parts) or "degraded"


def build_error_record(
    source: SourceConfig,
    result: FetchResult,
    *,
    kind: str,
    alert: str,
    at: datetime,
    error: str | None = None,
    traceback: str | None = None,
) -> ErrorRecord:
    """The record of ``source``'s ``result`` (FetchResult with ``attempts``, see run_fetcher).

    ``error`` defaults to the result's full error (failed) or the primary's error plus the
    warnings (degraded); ``traceback`` to that of the attempt the endpoint comes from, else the
    first failed attempt's. Pass both for a failure outside the fetch (a store error)."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    primary = _fetcher_label(source.type, getattr(source, "scraper", None))
    attempts = [_clean_attempt(a) for a in result.attempts or []]
    chosen, event = main_event(attempts)
    if traceback is None:
        traceback = (chosen or {}).get("traceback") or next(
            (a["traceback"] for a in attempts if not a["ok"] and a["traceback"]), None
        )
    return ErrorRecord(
        source_id=source.id,
        source_name=source.name,
        kind=kind,
        fetcher=chosen["fetcher"] if chosen else primary,
        endpoint=f"{event['method']} {event['url']}" if event else None,
        status_code=event.get("status") if event else None,
        error=scrub(error if error is not None else _default_error(result, kind, primary), TEXT_MAX) or "",
        traceback=scrub(traceback, TEXT_MAX, tail=True),
        response_sample=event.get("sample") if event else None,
        response_content_type=event.get("content_type") if event else None,
        timestamp=utc_iso(at),
        alert=scrub(alert) or "",
        attempts=attempts,
    )


# ---------------------------------------------------------------- errors.json


def write_json_atomic(path: str | Path, doc: Any) -> Path:
    """Write ``doc`` as JSON to ``path`` through a temporary file in the same directory, so a
    reader never sees half a file. Creates the parent directories."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.chmod(tmp, 0o644)  # mkstemp makes it 0600; this is an ordinary output file
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def write_errors_json(
    path: str | Path,
    *,
    run_id: int | None,
    mode: str,
    errors: Iterable[ErrorRecord | dict],
    now: datetime | None = None,
) -> Path:
    """``{schema_version, run_id, mode, git_sha ($GITHUB_SHA), generated_at, errors: [...]}``."""
    doc = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "mode": mode,
        "git_sha": os.environ.get("GITHUB_SHA") or None,
        "generated_at": utc_iso(now or datetime.now(UTC)),
        "errors": [e.as_dict() if isinstance(e, ErrorRecord) else dict(e) for e in errors],
    }
    return write_json_atomic(path, doc)


def read_errors_json(path: str | Path) -> dict:
    """An errors.json (schema_version 1). Raises ValueError, naming the problem, if it is not one."""
    path = Path(path)
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ValueError(f"cannot read {path}: {e.strerror or e}") from e
    except ValueError as e:
        raise ValueError(f"{path} is not valid JSON: {e}") from e
    if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"{path} is not an errors file with schema_version {SCHEMA_VERSION}")
    errors = doc.get("errors")
    if not isinstance(errors, list) or not all(
        isinstance(e, dict) and isinstance(e.get("source_id"), str) and e["source_id"] for e in errors
    ):
        raise ValueError(f"{path}: 'errors' must be a list of records with a source_id")
    return doc


def error_source_ids(doc: dict) -> list[str]:
    """The source ids of an errors.json, each once, in file order."""
    return list(dict.fromkeys(e["source_id"] for e in doc["errors"]))
