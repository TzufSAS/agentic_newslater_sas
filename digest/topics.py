"""The topic taxonomy (``topics.yaml``): what subscribers choose from and what Claude scores.

Two levels: groups (today's top-level topics, e.g. "AI agents") and their sub-topics. Claude
gives every item one primary group and a 1-3 score for each sub-topic it is relevant to
(sparse: a sub-topic it doesn't list scores 0). A subscriber picks sub-topic ids and/or group
ids; a group id means all of that group's sub-topics, present and future.

A group with ``include_source`` (e.g. ``github`` -> ``gh-sassoftware``) is a source filter, not
a subject: it has no sub-topics, Claude never scores against it, and choosing it only lets that
source's items through. Items of such a gated source reach only the subscribers who chose its
group, and only when they score on their other (subject) sub-topics. Choosing filter groups and
nothing else selects no sub-topic, which subscribers.py rejects.

Group and sub-topic ids share one namespace and are permanent once live (they are stored in
subscriber records): never rename or delete one, map it in ``retired`` instead. Bump
``version`` when the meaning of existing topics changes; items scored under an older version
are scored again.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any

import pydantic
import yaml

DEFAULT_TOPICS_PATH = Path("topics.yaml")
OTHER_GROUP = "other"  # catch-all group: Claude may pick it, nobody can subscribe to it

_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_SOURCE_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")  # as SourceConfig.id (digest/sources/base.py)


@dataclass(frozen=True)
class Topic:
    """A sub-topic: the unit Claude scores and subscribers pick."""

    id: str
    group_id: str
    label: str  # English, used in emails
    label_he: str  # Hebrew (product terms stay English), used on the subscription page and Hebrew emails
    description: str  # one line for Claude: what belongs here

    def label_for(self, lang: str) -> str:
        """The label in an email language: Hebrew for "he", else English."""
        return self.label_he if lang == "he" else self.label


@dataclass(frozen=True)
class Group:
    id: str
    label: str  # English, used in emails
    label_he: str  # Hebrew, used on the subscription page and Hebrew emails
    topics: tuple[Topic, ...]
    subscribable: bool = True  # False only for OTHER_GROUP
    # A source filter group (no sub-topics): choosing it lets this source id's items through.
    include_source: str | None = None
    note_he: str = ""  # optional one-line Hebrew note shown under the group on the page

    @property
    def is_filter(self) -> bool:
        return self.include_source is not None

    def label_for(self, lang: str) -> str:
        """The label in an email language: Hebrew for "he", else English."""
        return self.label_he if lang == "he" else self.label


@dataclass(frozen=True)
class Taxonomy:
    version: int
    guidance: str  # general scoring guidance for Claude, incl. what is relevant to nobody
    groups: tuple[Group, ...]  # file order; OTHER_GROUP last
    retired: Mapping[str, str]  # old id -> live id (group or sub-topic)

    @property
    def topics(self) -> tuple[Topic, ...]:
        """All sub-topics, in file order."""
        return tuple(t for g in self.groups for t in g.topics)

    @property
    def topic_ids(self) -> tuple[str, ...]:
        return tuple(t.id for t in self.topics)

    @property
    def group_ids(self) -> tuple[str, ...]:
        """Every group id, source filter groups included (one id namespace)."""
        return tuple(g.id for g in self.groups)

    @property
    def scored_groups(self) -> tuple[Group, ...]:
        """The groups Claude may pick as an item's primary group: all but the source filter
        groups (OTHER_GROUP included). File order."""
        return tuple(g for g in self.groups if not g.is_filter)

    @property
    def filter_groups(self) -> tuple[Group, ...]:
        """The source filter groups (those with ``include_source``), file order."""
        return tuple(g for g in self.groups if g.is_filter)

    @cached_property
    def gated_sources(self) -> Mapping[str, str]:
        """Source id -> the filter group that lets its items through. A source listed here
        reaches only the subscribers who chose that group (see ``included_sources``)."""
        return MappingProxyType({g.include_source: g.id for g in self.filter_groups})

    # Lookup tables, built on first use. cached_property writes to the instance __dict__
    # directly, so it works on a frozen (non-slots) dataclass and stays out of eq/repr.
    @cached_property
    def _groups_by_id(self) -> dict[str, Group]:
        return {g.id: g for g in self.groups}

    @cached_property
    def _topics_by_id(self) -> dict[str, tuple[Topic, Group]]:
        return {t.id: (t, g) for g in self.groups for t in g.topics}

    def topic(self, topic_id: str) -> Topic:
        """The sub-topic with this id. KeyError if unknown."""
        return self._topics_by_id[topic_id][0]

    def group(self, group_id: str) -> Group:
        """The group with this id. KeyError if unknown."""
        return self._groups_by_id[group_id]

    def group_of(self, topic_id: str) -> Group:
        """The group a sub-topic belongs to. KeyError if unknown."""
        return self._topics_by_id[topic_id][1]

    def resolve(self, ids: Iterable[str]) -> tuple[frozenset[str], tuple[str, ...]]:
        """(sub-topic ids selected by ``ids``, ids that are unknown).

        Retired ids are first mapped to their replacement. A group id selects all its
        sub-topics; a source filter group id is known but selects none (see
        ``included_sources``); OTHER_GROUP (not subscribable) counts as unknown. Never raises.
        """
        if isinstance(ids, str):  # a lone id, not an iterable of one-letter ids
            ids = (ids,)
        selected: set[str] = set()
        unknown: dict[str, None] = {}  # insertion-ordered set
        for raw in ids:
            if not isinstance(raw, str):
                unknown[_text(raw)] = None
                continue
            live = self.retired.get(raw, raw)
            group = self._groups_by_id.get(live)
            if group is not None and group.subscribable:
                selected.update(t.id for t in group.topics)
            elif group is None and live in self._topics_by_id:
                selected.add(live)
            else:
                unknown[raw] = None
        return frozenset(selected), tuple(unknown)

    def _chosen_filters(self, ids: Iterable[str]) -> list[Group]:
        """The source filter groups named by ``ids`` (retired ids mapped), file order. Ids
        that are not filter group ids (unknown, non-strings, subjects) are ignored."""
        if isinstance(ids, str):
            ids = (ids,)
        live = {self.retired.get(raw, raw) for raw in ids if isinstance(raw, str)}
        return [g for g in self.filter_groups if g.id in live]

    def included_sources(self, ids: Iterable[str]) -> frozenset[str]:
        """The gated source ids (``gated_sources``) that ``ids`` let through: the
        ``include_source`` of every source filter group among them. Never raises."""
        return frozenset(g.include_source for g in self._chosen_filters(ids))

    def expand(self, ids: Iterable[str]) -> frozenset[str]:
        """Like ``resolve`` but raises ValueError naming the unknown ids, if any."""
        selected, unknown = self.resolve(ids)
        if unknown:
            raise ValueError(f"unknown topic ids: {', '.join(repr(u) for u in unknown)}")
        return selected

    def summarize(self, choices: Iterable[str], lang: str = "en") -> list[str]:
        """Labels for an email footer, in the email language ``lang`` (Hebrew for "he", else
        English): what a subscriber's ``choices`` cover.

        Taxonomy order. A group whose sub-topics are all chosen (via its group id or one by
        one) shows its group label once; otherwise each chosen sub-topic shows its own label.
        Chosen source filter groups (e.g. "GitHub code updates") follow, after the subjects.
        Retired ids are mapped; unknown ids and OTHER_GROUP are skipped. No duplicates.
        """
        if isinstance(choices, str):
            choices = (choices,)
        choices = list(choices)  # read twice below
        selected, _ = self.resolve(choices)
        labels: dict[str, None] = {}  # insertion-ordered set
        for group in self.groups:
            chosen = [t for t in group.topics if t.id in selected]
            if group.topics and len(chosen) == len(group.topics):
                labels[group.label_for(lang)] = None
            else:
                labels.update((t.label_for(lang), None) for t in chosen)
        labels.update((g.label_for(lang), None) for g in self._chosen_filters(choices))
        return list(labels)


def _text(value: object) -> str:
    """str(value) for reporting, even if its __str__ is broken."""
    try:
        return str(value)
    except Exception:
        return object.__repr__(value)


# --- topics.yaml validation -----------------------------------------------------------------

_Id = Annotated[pydantic.StrictStr, pydantic.StringConstraints(pattern=_ID.pattern)]


def _one_line(v: str) -> str:
    v = " ".join(v.split())
    if not v:
        raise ValueError("must not be blank")
    return v


class _Spec(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")  # unknown keys are typos


class _TopicSpec(_Spec):
    id: _Id
    label: pydantic.StrictStr
    label_he: pydantic.StrictStr
    description: pydantic.StrictStr

    @pydantic.field_validator("label", "label_he", "description")
    @classmethod
    def _clean(cls, v: str) -> str:
        return _one_line(v)


class _GroupSpec(_Spec):
    id: _Id
    label: pydantic.StrictStr
    label_he: pydantic.StrictStr
    note_he: pydantic.StrictStr | None = None
    subscribable: pydantic.StrictBool = True
    include_source: Annotated[pydantic.StrictStr, pydantic.StringConstraints(pattern=_SOURCE_ID.pattern)] | None = None
    topics: list[_TopicSpec] = []

    @pydantic.field_validator("label", "label_he")
    @classmethod
    def _clean(cls, v: str) -> str:
        return _one_line(v)

    @pydantic.field_validator("note_he")
    @classmethod
    def _clean_note(cls, v: str | None) -> str | None:
        if v is None:
            return v
        try:
            return _one_line(v)
        except ValueError:
            raise ValueError("must not be blank (leave the key out for no note)") from None


class _FileSpec(_Spec):
    version: pydantic.StrictInt = pydantic.Field(ge=1)
    guidance: pydantic.StrictStr
    groups: list[_GroupSpec] = pydantic.Field(min_length=1)
    retired: dict[_Id, _Id] = {}

    @pydantic.field_validator("guidance")
    @classmethod
    def _guidance_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("must not be blank")
        return v.strip()

    @pydantic.field_validator("retired", mode="before")
    @classmethod
    def _retired_null_is_empty(cls, v: Any) -> Any:
        return {} if v is None else v


def _where(data: Any, loc: tuple) -> str:
    """Readable location of a pydantic error, naming ids: ``groups[2] ('x').topics[0] ('y').label``."""
    if len(loc) >= 2 and loc[0] == "retired":  # ('retired', old) or ('retired', old, '[key]')
        return f"retired[{loc[1]!r}]" + (" (the old id)" if loc[2:] == ("[key]",) else "")
    parts: list[str] = []
    node = data
    for key in loc:
        if isinstance(key, int):
            node = node[key] if isinstance(node, list) and 0 <= key < len(node) else None
            ident = node.get("id") if isinstance(node, dict) else None
            step = f"[{key}]" + (f" ({ident!r})" if isinstance(ident, str) else "")
            if parts:
                parts[-1] += step
            else:
                parts.append(step)
        else:
            parts.append(str(key))
            node = node.get(key) if isinstance(node, dict) else None
    return ".".join(parts) or "(top level)"


def _problem(err: Mapping[str, Any]) -> str:
    if err["type"] == "extra_forbidden":
        return "unknown key (typo?)"
    if err["type"] == "missing":
        return "required field is missing"
    if err["type"] in ("model_type", "dict_type"):
        return "must be a mapping"
    return str(err["msg"]).removeprefix("Value error, ")


def _check(path: Path, spec: _FileSpec) -> None:
    """The rules that span entries: one id namespace, the catch-all group, retired ids."""
    owner: dict[str, str] = {}

    def claim(id_: str, what: str) -> None:
        if id_ in owner:
            raise ValueError(f"{path}: duplicate id {id_!r}: used by {owner[id_]} and by {what}")
        owner[id_] = what

    for g in spec.groups:
        claim(g.id, f"group {g.id!r}")
        for t in g.topics:
            claim(t.id, f"a sub-topic of group {g.id!r}")

    if OTHER_GROUP not in owner:
        raise ValueError(
            f"{path}: missing the catch-all group {OTHER_GROUP!r} "
            "(last group, with subscribable: false and topics: [])"
        )
    if spec.groups[-1].id != OTHER_GROUP:
        raise ValueError(f"{path}: group {OTHER_GROUP!r} must be the last group")
    gate: dict[str, str] = {}  # include_source -> the group that has it
    for g in spec.groups:
        if g.id == OTHER_GROUP:
            if g.subscribable:
                raise ValueError(f"{path}: group {OTHER_GROUP!r} must have subscribable: false")
            if g.topics:
                raise ValueError(f"{path}: group {OTHER_GROUP!r} must have no sub-topics (topics: [])")
            if g.include_source is not None:
                raise ValueError(f"{path}: group {OTHER_GROUP!r} cannot have include_source")
        elif g.include_source is not None:
            if not g.subscribable:
                raise ValueError(
                    f"{path}: group {g.id!r} has include_source, so it must be subscribable "
                    "(it is a choice on the subscription page)"
                )
            if g.topics:
                raise ValueError(
                    f"{path}: group {g.id!r} has include_source, so it must have no sub-topics "
                    "(topics: []): it filters a source and is never scored"
                )
            if g.include_source in gate:
                raise ValueError(
                    f"{path}: groups {gate[g.include_source]!r} and {g.id!r} both have "
                    f"include_source {g.include_source!r} (at most one group per source)"
                )
            gate[g.include_source] = g.id
        elif not g.subscribable:
            raise ValueError(f"{path}: group {g.id!r}: only {OTHER_GROUP!r} may have subscribable: false")
        elif not g.topics:
            raise ValueError(f"{path}: group {g.id!r} has no sub-topics (a subscribable group needs at least one)")

    for old, new in spec.retired.items():
        if old in owner:
            raise ValueError(
                f"{path}: retired id {old!r} is still live ({owner[old]}); "
                "only ids removed from 'groups' can be retired"
            )
        if new in spec.retired:
            raise ValueError(
                f"{path}: retired id {old!r} maps to {new!r}, which is itself retired; "
                "map it straight to a live id"
            )
        if new == OTHER_GROUP:
            raise ValueError(f"{path}: retired id {old!r} cannot map to {OTHER_GROUP!r} (not subscribable)")
        if new not in owner:
            raise ValueError(f"{path}: retired id {old!r} maps to unknown id {new!r}")


def load_taxonomy(path: str | Path = DEFAULT_TOPICS_PATH) -> Taxonomy:
    """Read and validate topics.yaml. Raises ValueError on any problem."""
    path = Path(path)
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ValueError(f"Invalid YAML in {path}: {e}") from e
    except (OSError, UnicodeDecodeError) as e:
        raise ValueError(f"Cannot read taxonomy {path}: {e}") from e

    if not isinstance(data, dict):
        raise ValueError(f"{path}: top level must be a mapping with 'version', 'guidance' and 'groups'")
    try:
        spec = _FileSpec(**{str(k): v for k, v in data.items()})
    except pydantic.ValidationError as e:
        problems = "; ".join(f"{_where(data, err['loc'])}: {_problem(err)}" for err in e.errors())
        raise ValueError(f"{path}: invalid taxonomy: {problems}") from e
    _check(path, spec)

    groups = tuple(
        Group(
            id=g.id,
            label=g.label,
            label_he=g.label_he,
            topics=tuple(
                Topic(id=t.id, group_id=g.id, label=t.label, label_he=t.label_he, description=t.description)
                for t in g.topics
            ),
            subscribable=g.subscribable,
            include_source=g.include_source,
            note_he=g.note_he or "",
        )
        for g in spec.groups
    )
    return Taxonomy(version=spec.version, guidance=spec.guidance, groups=groups, retired=dict(spec.retired))
