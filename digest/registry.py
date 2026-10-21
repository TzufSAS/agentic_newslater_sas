"""Load and validate the source registry (sources.yaml)."""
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


# The id shape shared by profile ids (subscribers.py validates both the admin-set ``profile_id``
# field and the per-run override against it).
_PROFILE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
