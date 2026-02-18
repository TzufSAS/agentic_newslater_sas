"""Scrapers for SAS content sources."""

from dataclasses import dataclass, field
from typing import List


@dataclass
class Article:
    """Represents a scraped article from any SAS source."""
    title: str
    url: str
    date: str
    author: str
    excerpt: str
    source: str  # "SAS Blogs" or "SAS Communities"
    topics: List[str] = field(default_factory=list)

    # Populated by LLM analysis
    is_relevant: bool = False
    relevance_score: int = 0
    relevance_reason: str = ""
    llm_summary: str = ""
