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
