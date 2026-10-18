"""Source contract: RawItem, FetchResult, SourceConfig, Fetcher protocol and registry."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, ClassVar, Protocol

import pydantic

SNIPPET_MAX = 800


@dataclass(frozen=True)
class RawItem:
    url: str  # canonical URL (dedupe key)
    title: str
    source_id: str  # id from sources.yaml
    published_at: datetime | None  # tz-aware UTC, None if unknown
    author: str = ""
    snippet: str = ""  # UNTRUSTED text, <= SNIPPET_MAX chars; only for the enrichment call, never rendered in the email
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.published_at is not None and self.published_at.tzinfo is None:
            raise ValueError("published_at must be timezone-aware (UTC), got naive datetime")
        if len(self.snippet) > SNIPPET_MAX:
            object.__setattr__(self, "snippet", self.snippet[:SNIPPET_MAX])


@dataclass
class FetchResult:
    source_id: str
    items: list[RawItem]
    ok: bool
    error: str | None = None
    duration_s: float = 0.0
    # Set on an ok result that is only partly trustworthy (some requests failed, a page
    # parsed to nothing). The pipeline turns these into a "degraded" alert.
    warnings: list[str] = field(default_factory=list)
    # Claude calls made while fetching (claude_extract), one dict per request with the shape
    # of digest.enrich.CallRecord.as_dict(). The pipeline adds their tokens/cost to the run.
    calls: list[dict] = field(default_factory=list)
    # Did the source's primary fetcher succeed? None = same as ``ok`` (no fallback involved).
    # run_fetcher sets False when the primary failed, whether or not a fallback then succeeded;
    # the store keeps it per run (source_runs.primary_ok) to tell how long a primary has been down.
    primary_ok: bool | None = None
    # Set by run_fetcher when the primary failed and the fallback produced this (ok) result.
    fallback_used: bool = False
    primary_error: str | None = None


class SourceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow")

    id: str = pydantic.Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    type: str  # must be a key of FETCHERS at run time (validated by the loader, not here)
    url: str | None = None
    topics: list[str] = []
    lookback_days: int = 1
    silent_after_days: int = 14
    enabled: bool = True
    # Optional single fallback fetch used when the primary fails: {type: ..., <type-specific keys>}.
    # See run_fetcher. One level only.
    fallback: dict[str, Any] | None = None
    # A fallback that succeeds raises no alert (it is only logged in the run stats) until the
    # primary has failed on every run for this many calendar days; then a "degraded" alert.
    fallback_alert_after_days: int = pydantic.Field(default=7, ge=1)

    @pydantic.field_validator("fallback")
    @classmethod
    def _check_fallback(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is None:
            return v
        if not isinstance(v.get("type"), str) or not v["type"]:
            raise ValueError("fallback needs a 'type'")
        if "fallback" in v:
            raise ValueError("fallback cannot have its own fallback (one level only)")
        return v


class Fetcher(Protocol):
    type: ClassVar[str]

    def fetch(self, source: SourceConfig, since: datetime) -> FetchResult: ...


FETCHERS: dict[str, Fetcher] = {}


def register(fetcher_cls):
    """Class decorator: instantiate the fetcher and store it under ``fetcher_cls.type``."""
    FETCHERS[fetcher_cls.type] = fetcher_cls()
    return fetcher_cls


def _run_one(source: SourceConfig, since: datetime) -> FetchResult:
    """Look up FETCHERS[source.type]; call fetch(); time it; never raises. No fallback handling."""
    start = time.monotonic()
    fetcher = FETCHERS.get(source.type)
    if fetcher is None:
        return FetchResult(
            source_id=source.id,
            items=[],
            ok=False,
            error=f"UnknownSourceType: no fetcher registered for type {source.type!r}",
            duration_s=time.monotonic() - start,
        )
    try:
        result = fetcher.fetch(source, since)
    except Exception as e:  # noqa: BLE001 - contract: never raise
        calls = getattr(e, "calls", None)  # Claude calls made before the failure still cost money
        return FetchResult(
            source_id=source.id,
            items=[],
            ok=False,
            error=f"{type(e).__name__}: {e}",
            duration_s=time.monotonic() - start,
            calls=list(calls) if isinstance(calls, list) else [],
        )
    result.duration_s = time.monotonic() - start
    return result


def _fetcher_label(type_: str, scraper: str | None = None) -> str:
    return f"{type_}/{scraper}" if scraper else type_


def _fallback_source(source: SourceConfig) -> SourceConfig:
    """The fallback as its own SourceConfig: same id/name/windows, the fallback's type + keys.

    Primary-only keys (url, scraper, ...) are deliberately not carried over."""
    return SourceConfig(
        id=source.id,
        name=source.name,
        topics=source.topics,
        lookback_days=source.lookback_days,
        silent_after_days=source.silent_after_days,
        enabled=source.enabled,
        **(source.fallback or {}),
    )


# How fetchers are named in "primary unavailable" alerts; anything else uses its type/scraper label.
_KIND_NAMES = {
    "rss": "feed",
    "scraper/youtube_page": "channel-page",
    "scraper/sas_blogs": "blog-page",
    "scraper/sas_communities": "library-page",
}


def kind_name(type_: str, scraper: str | None = None) -> str:
    label = _fetcher_label(type_, scraper)
    return _KIND_NAMES.get(label, label)


def fallback_unavailable_message(source: SourceConfig, days: int) -> str:
    """Alert text for a primary that has been failing for ``days`` days while the fallback works,
    e.g. "Feed unavailable for 7 days; using the channel-page fallback"."""
    primary = kind_name(source.type, getattr(source, "scraper", None))
    fb = source.fallback or {}
    fallback = kind_name(str(fb.get("type")), fb.get("scraper"))
    return f"{primary[:1].upper()}{primary[1:]} unavailable for {days} day{'s' if days != 1 else ''}; using the {fallback} fallback"


def run_fetcher(source: SourceConfig, since: datetime) -> FetchResult:
    """Run the source's fetcher; never raises.

    If the primary fetch fails (exception or ok=False) and ``source.fallback`` is set, run that
    once. A fallback that succeeds gives an ok result (source_id unchanged) with
    ``fallback_used=True``, ``primary_ok=False`` and ``primary_error`` set; its warnings are only
    the fallback's own, so a working fallback alone raises no alert (the pipeline alerts once the
    primary has been down for ``fallback_alert_after_days``). If the fallback fails too the result
    is not ok and carries both errors. Claude calls of both attempts are kept.
    """
    start = time.monotonic()
    result = _run_one(source, since)
    result.primary_ok = result.ok
    if result.ok or not source.fallback:
        return result

    primary_label = _fetcher_label(source.type, getattr(source, "scraper", None))
    primary_error = result.error or "unknown error"
    try:
        fb_source = _fallback_source(source)
    except Exception as e:  # noqa: BLE001 - a bad fallback config must not raise either
        fb = FetchResult(source_id=source.id, items=[], ok=False, error=f"invalid fallback config: {e}")
    else:
        fb = _run_one(fb_source, since)
    fb_label = _fetcher_label(
        str(source.fallback.get("type")), source.fallback.get("scraper")
    )
    calls = list(result.calls) + list(fb.calls)

    if fb.ok:
        fb.primary_ok = False
        fb.fallback_used = True
        fb.primary_error = primary_error
        fb.calls = calls
        fb.source_id = source.id
        fb.duration_s = time.monotonic() - start
        return fb
    return FetchResult(
        source_id=source.id,
        items=[],
        ok=False,
        error=f"primary ({primary_label}) failed: {primary_error}; fallback ({fb_label}) failed: {fb.error}",
        duration_s=time.monotonic() - start,
        calls=calls,
        primary_ok=False,
    )
