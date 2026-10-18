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


# ---------------------------------------------------------------- debug capture

DEBUG_DIR_ENV = "DIGEST_DEBUG_DIR"


def debug_dir():
    """The directory named by $DIGEST_DEBUG_DIR (created on demand), or None when unset/empty."""
    import os
    from pathlib import Path

    value = os.environ.get(DEBUG_DIR_ENV, "").strip()
    return Path(value) if value else None


def save_debug(name: str, content) -> None:
    """Write ``content`` (str, or a dict/list saved as JSON) to $DIGEST_DEBUG_DIR/<name>.

    A no-op when the variable is unset. Only public pages and metadata about them are saved
    (no cookies, headers or credentials). Never raises: debug capture must not break a fetch.
    """
    import json
    import logging
    import re

    d = debug_dir()
    if d is None:
        return
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name).lstrip(".") or "debug"
    try:
        d.mkdir(parents=True, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content, indent=2, ensure_ascii=False)
        (d / safe).write_text(text, encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning("debug capture of %s failed: %s", safe, e)
