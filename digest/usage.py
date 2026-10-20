"""Split the tokens and cost of one Claude call between the sources it served.

Pure functions only (no store, no API), used by the pipeline when it records a run's
calls and by the store's v6 migration when it backfills older runs.

The rule for a batched call (``allocate``):
  * Input side (input, cache-write and cache-read tokens, all split with the same weights):
    each item's own payload is charged by size, its share of the prompt text
    (``input_chars / prompt_chars``); what is left (system prompt, profile, topics, the
    request after the items) is shared equally by every item of the call.
  * Output tokens: by each item's share of the answer (the length of its result entry).
    When the answer is unusable (refused, truncated, unparsable, API error) output is split
    like the input.
  * Item weights are summed per source and integer token counts are split with the
    largest-remainder method, so the shares of a call always add up to its totals exactly.
  * Cost: the call's cost (in units of 1e-8 USD, the precision of ``digest.enrich.cost_usd``)
    is split, again by largest remainder, in proportion to each source's tokens priced at the
    call's per-token rates. Without rates (unknown model) it is split by token counts.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
INPUT_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
COST_UNITS_PER_USD = 100_000_000  # cost_usd is rounded to 8 decimals


@dataclass(frozen=True)
class ItemSize:
    """How much of one call's prompt and answer belongs to one item."""

    source_id: str
    input_chars: int  # its JSON payload as it appears in the prompt
    output_chars: int | None = None  # its entry in the answer; None when the answer was unusable


@dataclass(frozen=True)
class SourceShare:
    """The estimated part of one call that one source accounts for."""

    source_id: str
    n_items: int
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    cost_usd: float | None = None


def split_int(total: int, weights: Sequence[float]) -> list[int]:
    """Split ``total`` (>= 0) into integer parts proportional to ``weights`` that sum to exactly
    ``total`` (largest-remainder method; ties go to the earlier weight). All-zero weights split
    equally; no weights give []."""
    if not weights:
        return []
    if total < 0:
        raise ValueError(f"total must be >= 0, got {total}")
    w = [max(0.0, float(x)) for x in weights]
    s = sum(w)
    if s <= 0:
        w, s = [1.0] * len(w), float(len(w))
    exact = [total * x / s for x in w]
    parts = [int(e) for e in exact]
    by_remainder = sorted(range(len(w)), key=lambda i: (-(exact[i] - parts[i]), i))
    for i in by_remainder[: total - sum(parts)]:
        parts[i] += 1
    return parts


def _int(call: Mapping, name: str) -> int:
    return max(0, int(call.get(name) or 0))


def _split_cost(
    cost: float | None, shares: list[dict], rates: Mapping[str, float] | None
) -> list[float | None]:
    if cost is None:
        return [None] * len(shares)
    weights = [
        sum(s[f] * (rates.get(f, 0.0) if rates is not None else 1.0) for f in TOKEN_FIELDS) for s in shares
    ]
    units = split_int(max(0, round(float(cost) * COST_UNITS_PER_USD)), weights)
    return [round(u / COST_UNITS_PER_USD, 8) for u in units]


def allocate(
    call: Mapping,
    items: Sequence[ItemSize],
    prompt_chars: int,
    rates: Mapping[str, float] | None = None,
) -> list[SourceShare]:
    """Shares of one batched call per source, in order of first appearance in ``items``.

    ``call`` has the token fields, ``cost_usd`` and ``n_items`` of a CallRecord.as_dict();
    ``prompt_chars`` is the length of the whole prompt (system + user message); ``rates`` is
    USD per token for each of TOKEN_FIELDS at this call's price tier. No items -> [].
    """
    if not items:
        return []
    n = len(items)
    chars = [max(0, int(it.input_chars)) for it in items]
    total_chars = max(int(prompt_chars), sum(chars))
    if total_chars > 0:
        shared = (1.0 - sum(chars) / total_chars) / n
        in_w = [c / total_chars + shared for c in chars]
    else:
        in_w = [1.0 / n] * n
    outs = [it.output_chars for it in items]
    if all(o is not None for o in outs) and sum(outs) > 0:
        out_w = [float(max(0, o)) for o in outs]
    else:
        out_w = in_w

    order: list[str] = []
    in_s: dict[str, float] = {}
    out_s: dict[str, float] = {}
    count: dict[str, int] = {}
    for it, wi, wo in zip(items, in_w, out_w):
        if it.source_id not in count:
            order.append(it.source_id)
            in_s[it.source_id] = out_s[it.source_id] = 0.0
            count[it.source_id] = 0
        in_s[it.source_id] += wi
        out_s[it.source_id] += wo
        count[it.source_id] += 1

    shares: list[dict] = [{} for _ in order]
    for f in TOKEN_FIELDS:
        weights = [(out_s if f == "output_tokens" else in_s)[sid] for sid in order]
        for s, part in zip(shares, split_int(_int(call, f), weights)):
            s[f] = part
    # The call may have had more items than ``items`` describes (backfill): spread its count.
    n_items = split_int(_int(call, "n_items") or n, [count[sid] for sid in order])
    costs = _split_cost(call.get("cost_usd"), shares, rates)
    return [
        SourceShare(source_id=sid, n_items=k, cost_usd=c, **s)
        for sid, k, c, s in zip(order, n_items, costs, shares)
    ]


def whole_call(call: Mapping, source_id: str) -> list[SourceShare]:
    """A call made for one source only (claude_extract): all of it is that source's."""
    cost = call.get("cost_usd")
    return [SourceShare(
        source_id=source_id,
        n_items=_int(call, "n_items"),
        cost_usd=None if cost is None else round(float(cost), 8),
        **{f: _int(call, f) for f in TOKEN_FIELDS},
    )]
