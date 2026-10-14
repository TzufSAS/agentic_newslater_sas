"""Data model handed to the composer (and later filled in by the Claude step)."""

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
    topic: str | None = None  # from Claude later
    score: int | None = None  # 0..3 from Claude later
    reason: str | None = None  # one line, from Claude later
    description: str | None = None  # 1-2 sentences in Claude's own words, later


@dataclass(frozen=True)
class SourceAlert:
    source_id: str
    source_name: str
    kind: Literal["failed", "silent", "degraded"]
    detail: str  # e.g. "HTTPError: 503", "no new items for 16 days", "3 of 40 requests failed: …"


@dataclass(frozen=True)
class Digest:
    run_date: date  # local date in Asia/Jerusalem
    items: list[DigestItem]
    alerts: list[SourceAlert]
    sources_checked: int
    enriched: bool  # False in M2
