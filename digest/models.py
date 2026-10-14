"""Data model handed to the composer (topic/score/reason/description come from the Claude step)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal


@dataclass(frozen=True)
class DigestItem:
    title: str
    url: str
    source_id: str
    source_name: str
    published_at: datetime | None
    author: str = ""
    topic: str | None = None  # from Claude; None = not enriched
    score: int | None = None  # 0..3 from Claude; None = not scored
    reason: str | None = None  # one line, from Claude
    description: str | None = None  # 1-2 sentences in Claude's own words


@dataclass(frozen=True)
class SourceAlert:
    source_id: str
    source_name: str
    # "enrichment" = the Claude step failed for some items (source_id "claude")
    kind: Literal["failed", "silent", "degraded", "enrichment"]
    detail: str  # e.g. "HTTPError: 503", "no new items for 16 days", "Summaries unavailable for 3 items: …"


@dataclass(frozen=True)
class Digest:
    run_date: date  # local date in Asia/Jerusalem
    items: list[DigestItem]
    alerts: list[SourceAlert]
    sources_checked: int
    enriched: bool  # True when the Claude step ran and every item got a summary
