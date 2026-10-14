"""Source contract: RawItem, FetchResult, SourceConfig, Fetcher protocol and registry."""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, Protocol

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


class Fetcher(Protocol):
    type: ClassVar[str]

    def fetch(self, source: SourceConfig, since: datetime) -> FetchResult: ...


FETCHERS: dict[str, Fetcher] = {}


def register(fetcher_cls):
    """Class decorator: instantiate the fetcher and store it under ``fetcher_cls.type``."""
    FETCHERS[fetcher_cls.type] = fetcher_cls()
    return fetcher_cls


def run_fetcher(source: SourceConfig, since: datetime) -> FetchResult:
    """Look up FETCHERS[source.type]; call fetch(); time it; never raises."""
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
