"""Per-subscriber selection: which candidate items one subscriber's issue shows.

Pure functions (no I/O, no store access). The caller loads the candidates (items in the
issue's window not yet delivered to the subscriber, each with its shared Claude output from
``Store.get_shared``), the subscriber's expanded sub-topic ids (``Taxonomy.resolve``) and the
gated sources they let through (``Taxonomy.included_sources``), then records the outcome:

- ``shown``: the issue's items, in display order (score desc, then newest published first,
  undated last, then url). Delivered with shown=1.
- ``cut``: urls that met ``min_score`` but lost to the per-source or total cap, in ranking
  order. Delivered with shown=0, so they don't come back in a later issue.
- ``n_below_min``: scored candidates under ``min_score``, including score 0 (no sub-topic of
  the subscriber matched). They are neither shown nor cut and must NOT be marked delivered:
  if the subscriber later adds topics, they can still appear.
- ``n_unscored``: candidates without shared enrichment (Claude could not score them yet).
  Never shown, never delivered; a later run may score them.
- ``n_filtered``: candidates from a gated source (``Taxonomy.gated_sources``, e.g. GitHub) that
  the subscriber did not let through, scored or not. Skipped before anything else: neither
  shown, cut nor counted above, and NOT marked delivered, so if the subscriber later adds the
  filter group, the ones still inside the window can appear.

Language: an item Claude reports as written in a language other than English (``ENGLISH``)
qualifies only with the top score, MAX_SCORE, whatever ``min_score`` is, and otherwise counts in
``n_below_min``. Language editions (SAS Latin America posts every article in Spanish and
Portuguese) would otherwise reach readers as twins of one post; a truly excellent non-English
item still gets through. An unknown language ("", e.g. scored before schema v9) counts as English.

Duplicate urls among the candidates are a caller bug in principle; the first occurrence is
kept and later ones are ignored (not counted anywhere).
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from digest.sources.base import RawItem
from digest.store import SharedEnrichment
from digest.topics import Taxonomy

MIN_SCORE, MAX_SCORE = 1, 3
ENGLISH = "en"  # any other SharedEnrichment.language needs MAX_SCORE; "" (unknown) counts as English


def _min_score_for(shared: SharedEnrichment, min_score: int) -> int:
    return min_score if shared.language in ("", ENGLISH) else MAX_SCORE


@dataclass(frozen=True)
class Pick:
    item: RawItem
    shared: SharedEnrichment
    score: int  # best score over the subscriber's sub-topics, 1..3
    group_id: str  # the group of that best sub-topic (tie rule: see subscriber_score)


@dataclass(frozen=True)
class Selection:
    shown: tuple[Pick, ...]  # display order: score desc, newest published first (undated last), url
    cut: tuple[str, ...]  # urls that met min_score but were cut by the per-source or total cap (ranking order)
    n_below_min: int  # scored candidates under min_score (incl. 0 = no matching sub-topic)
    n_unscored: int  # candidates with no shared enrichment (never shown, never delivered)
    n_filtered: int = 0  # candidates from a gated source not let through (never shown, never delivered)


def subscriber_score(
    shared: SharedEnrichment, topics: frozenset[str], taxonomy: Taxonomy
) -> tuple[int, str | None]:
    """(best score of ``shared`` over the subscriber's sub-topics ``topics``, the group id of
    that best sub-topic), or (0, None) when none of them is scored.

    On a tie between sub-topics of different groups, Claude's primary group
    (``shared.group_id``) wins if it is one of them, else the first in taxonomy order.
    Sub-topic ids the taxonomy does not know (e.g. scored under a since-removed id) are
    ignored, as are non-positive scores.
    """
    if isinstance(topics, str):  # `t in "some-id"` would be a substring test
        raise TypeError("topics must be a set of sub-topic ids, not a str")
    order = {t: n for n, t in enumerate(taxonomy.topic_ids)}
    scores = {t: s for t, s in shared.scores.items() if t in topics and t in order and s >= MIN_SCORE}
    if not scores:
        return 0, None
    best = max(scores.values())
    tied = sorted((t for t, s in scores.items() if s == best), key=order.__getitem__)
    tied_groups = [taxonomy.group_of(t).id for t in tied]
    return best, (shared.group_id if shared.group_id in tied_groups else tied_groups[0])


def _rank_key(p: Pick) -> tuple:
    published = p.item.published_at
    return (-p.score, published is None, -(published.timestamp() if published else 0.0), p.item.url)


def _check_int(name: str, value: object, low: int, high: int | None = None) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value < low or (high is not None and value > high):
        bounds = f">= {low}" if high is None else f"between {low} and {high}"
        raise ValueError(f"{name} must be an int {bounds}, got {value!r}")


def pick(
    candidates: Iterable[tuple[RawItem, SharedEnrichment | None]],
    topics: frozenset[str],
    taxonomy: Taxonomy,
    *,
    cap: int,
    per_source_cap: int,
    min_score: int,
    sources: frozenset[str] = frozenset(),
) -> Selection:
    """Select one subscriber's issue from ``candidates`` (see the module docstring).

    A candidate whose source is gated (``taxonomy.gated_sources``) and not in ``sources`` (the
    subscriber's ``Subscriber.sources``) is skipped and counted in ``n_filtered``. The others
    qualify with score >= ``min_score`` (non-English items: score == MAX_SCORE, see the module
    docstring) and are ranked by score desc, then newest published
    first (undated last), then url. Walking the ranking, an item whose source already has
    ``per_source_cap`` items shown is cut; once ``cap`` items are shown, every remaining
    qualifying item is cut. The per-source count covers shown items only.

    ValueError if cap < 1, per_source_cap < 1, min_score is not in 1..3, or a candidate's
    shared enrichment belongs to a different url than its item. TypeError if ``sources`` is a str.
    """
    _check_int("cap", cap, 1)
    _check_int("per_source_cap", per_source_cap, 1)
    _check_int("min_score", min_score, MIN_SCORE, MAX_SCORE)
    if isinstance(sources, str):  # `s in "gh-x"` would be a substring test
        raise TypeError("sources must be a set of source ids, not a str")
    blocked = {s for s in taxonomy.gated_sources if s not in sources}

    seen: set[str] = set()
    qualifying: list[Pick] = []
    n_below_min = n_unscored = n_filtered = 0
    for item, shared in candidates:
        if item.url in seen:
            continue
        seen.add(item.url)
        if item.source_id in blocked:  # before the unscored check: never makes anyone wait
            n_filtered += 1
            continue
        if shared is None:
            n_unscored += 1
            continue
        if shared.item_url != item.url:
            raise ValueError(f"shared enrichment of {shared.item_url!r} paired with item {item.url!r}")
        score, group_id = subscriber_score(shared, topics, taxonomy)
        if score < _min_score_for(shared, min_score) or group_id is None:
            n_below_min += 1
            continue
        qualifying.append(Pick(item, shared, score, group_id))

    shown: list[Pick] = []
    cut: list[str] = []
    per_source: dict[str, int] = {}
    for p in sorted(qualifying, key=_rank_key):
        source = p.item.source_id
        if len(shown) >= cap or per_source.get(source, 0) >= per_source_cap:
            cut.append(p.item.url)
        else:
            shown.append(p)
            per_source[source] = per_source.get(source, 0) + 1
    return Selection(shown=tuple(shown), cut=tuple(cut), n_below_min=n_below_min, n_unscored=n_unscored,
                     n_filtered=n_filtered)
