"""Load and validate the source registry (sources.yaml) and the reader profile (profile.yaml)."""
from __future__ import annotations

import re
from pathlib import Path

import pydantic
import yaml

from digest.sources.base import SourceConfig


def load_registry(path: str | Path) -> list[SourceConfig]:
    """Read ``{defaults: {...}, sources: [...]}``; defaults sit under each source.

    Returns only enabled sources. Raises ValueError on bad YAML, bad shape,
    invalid source entries, or duplicate ids.
    """
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML in {path}: {e}") from e
    except OSError as e:
        raise ValueError(f"Cannot read registry {path}: {e}") from e

    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping with 'defaults' and 'sources'")
    defaults = data.get("defaults") or {}
    sources = data.get("sources")
    if not isinstance(defaults, dict):
        raise ValueError(f"{path}: 'defaults' must be a mapping")
    if not isinstance(sources, list):
        raise ValueError(f"{path}: 'sources' must be a list")

    result: list[SourceConfig] = []
    seen: set[str] = set()
    for i, raw in enumerate(sources):
        if not isinstance(raw, dict):
            raise ValueError(f"{path}: sources[{i}] must be a mapping")
        try:
            cfg = SourceConfig(**{**defaults, **raw})
        except pydantic.ValidationError as e:
            raise ValueError(f"{path}: invalid source at index {i} ({raw.get('id', '?')}): {e}") from e
        if cfg.id in seen:
            raise ValueError(f"{path}: duplicate source id {cfg.id!r}")
        seen.add(cfg.id)
        if cfg.enabled:
            result.append(cfg)
    return result


_PROFILE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def load_profile_id(path: str | Path) -> str:
    """Return the ``id`` of a profile.yaml. Raises ValueError if it is missing or invalid."""
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML in {path}: {e}") from e
    except OSError as e:
        raise ValueError(f"Cannot read profile {path}: {e}") from e
    profile_id = data.get("id") if isinstance(data, dict) else None
    if not isinstance(profile_id, str) or not _PROFILE_ID.match(profile_id):
        raise ValueError(f"{path}: 'id' must be a lowercase id like 'tzuf', got {profile_id!r}")
    return profile_id


OTHER_TOPIC = "Other"


class Profile(pydantic.BaseModel):
    """A reader profile. ``interests`` and ``topics`` feed the Claude enrichment call."""

    model_config = pydantic.ConfigDict(extra="ignore")

    id: str = pydantic.Field(pattern=_PROFILE_ID.pattern)
    name: str = ""
    timezone: str = "Asia/Jerusalem"
    interests: str
    topics: list[str]

    @pydantic.field_validator("interests")
    @classmethod
    def _interests_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("interests must not be empty")
        return v.strip()

    @pydantic.field_validator("topics")
    @classmethod
    def _clean_topics(cls, v: list[str]) -> list[str]:
        """Strip, reject blanks and case-insensitive duplicates, and make "Other" the last topic."""
        out: list[str] = []
        seen: set[str] = set()
        for t in v:
            if not isinstance(t, str) or not t.strip():
                raise ValueError("topics must be non-empty strings")
            t = " ".join(t.split())
            if t.lower() in seen:
                raise ValueError(f"duplicate topic {t!r}")
            seen.add(t.lower())
            out.append(t)
        out = [t for t in out if t.lower() != OTHER_TOPIC.lower()] + [OTHER_TOPIC]
        if len(out) < 2:
            raise ValueError("topics needs at least one topic besides 'Other'")
        return out


def load_profile(path: str | Path) -> Profile:
    """Read and validate a full profile.yaml. Raises ValueError on any problem."""
    path = Path(path)
    load_profile_id(path)  # same checks and messages for the id as the id-only loader
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML in {path}: {e}") from e
    except OSError as e:
        raise ValueError(f"Cannot read profile {path}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    try:
        return Profile(**data)
    except pydantic.ValidationError as e:
        raise ValueError(f"{path}: invalid profile: {e}") from e
