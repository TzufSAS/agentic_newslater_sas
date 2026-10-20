import pytest

from digest.enrich import cost_usd, token_rates
from digest.usage import TOKEN_FIELDS, ItemSize, SourceShare, allocate, split_int, whole_call

MODEL = "claude-haiku-5-5"


def call(input_tokens=1000, output_tokens=100, cw=0, cr=0, n_items=None, cost="auto", model=MODEL):
    c = {"model": model, "input_tokens": input_tokens, "output_tokens": output_tokens,
         "cache_creation_input_tokens": cw, "cache_read_input_tokens": cr, "n_items": n_items}
    c["cost_usd"] = cost_usd(model, input_tokens, output_tokens, cw, cr) if cost == "auto" else cost
    return c


def rates(c):
    return token_rates(c["model"], c["input_tokens"], c["cache_creation_input_tokens"], c["cache_read_input_tokens"])


def assert_adds_up(c, shares):
    for f in TOKEN_FIELDS:
        assert sum(getattr(s, f) for s in shares) == c[f], f
    if c["cost_usd"] is None:
        assert all(s.cost_usd is None for s in shares)
    else:
        assert round(sum(s.cost_usd for s in shares), 8) == round(c["cost_usd"], 8)


# ---------------------------------------------------------------- split_int


@pytest.mark.parametrize("total, weights", [
    (10, [1, 1, 1]), (7, [0.2, 0.5, 0.3]), (1, [1, 1]), (0, [3, 4]), (12345, [0.1, 1e-9, 2.5, 0.7]),
    (5, [0, 0, 0]), (100, [1 / 3] * 3),
])
def test_split_int_sums_exactly(total, weights):
    parts = split_int(total, weights)
    assert sum(parts) == total and len(parts) == len(weights) and all(p >= 0 for p in parts)


def test_split_int_largest_remainder_and_edge_cases():
    assert split_int(10, [1, 1, 1]) == [4, 3, 3]  # tie: the earlier weight gets the extra unit
    assert split_int(7, [0.2, 0.5, 0.3]) == [1, 4, 2]  # 1.4, 3.5, 2.1 -> the .5 wins the leftover
    assert split_int(5, [0, 0]) == [3, 2]  # no weight at all: equal
    assert split_int(9, []) == []
    with pytest.raises(ValueError):
        split_int(-1, [1])


# ---------------------------------------------------------------- allocate


def test_single_source_gets_everything():
    c = call(input_tokens=3794, output_tokens=557, n_items=3)
    items = [ItemSize("blogs", 400, 120), ItemSize("blogs", 900, 90), ItemSize("blogs", 50, 100)]
    (share,) = allocate(c, items, 12_000, rates(c))
    assert share == SourceShare("blogs", 3, 3794, 557, 0, 0, c["cost_usd"])


def test_multi_source_split_by_size_plus_equal_shared_part():
    # prompt 1000 chars: a's item is 100 chars, b's 300; the other 600 are shared equally
    # -> a: 0.1 + 0.3 = 0.4, b: 0.3 + 0.3 = 0.6 of every input-side token class
    c = call(input_tokens=1000, output_tokens=100, cw=50, cr=200, n_items=2)
    shares = allocate(c, [ItemSize("a", 100, 10), ItemSize("b", 300, 30)], 1000, rates(c))
    a, b = shares
    assert (a.source_id, b.source_id) == ("a", "b") and (a.n_items, b.n_items) == (1, 1)
    assert (a.input_tokens, b.input_tokens) == (400, 600)
    assert (a.cache_creation_input_tokens, b.cache_creation_input_tokens) == (20, 30)
    assert (a.cache_read_input_tokens, b.cache_read_input_tokens) == (80, 120)
    # output by the size of each item's answer entry: 10 vs 30 chars
    assert (a.output_tokens, b.output_tokens) == (25, 75)
    assert_adds_up(c, shares)
    # cost: each source's tokens at the call's rates, so exact per token class
    r = rates(c)
    assert a.cost_usd == pytest.approx(sum(getattr(a, f) * r[f] for f in TOKEN_FIELDS), abs=1e-8)


def test_items_are_summed_per_source_and_order_is_first_appearance():
    c = call(input_tokens=9999, output_tokens=777, n_items=5)
    items = [ItemSize("y", 120, 40), ItemSize("x", 333, 41), ItemSize("y", 80, 0),
             ItemSize("z", 1, 17), ItemSize("x", 610, 99)]
    shares = allocate(c, items, 5_000, rates(c))
    assert [s.source_id for s in shares] == ["y", "x", "z"]
    assert [s.n_items for s in shares] == [2, 2, 1]
    assert_adds_up(c, shares)


@pytest.mark.parametrize("outputs", [[None, None], [None, 30], [0, 0]])
def test_unusable_answer_splits_output_like_input(outputs):
    c = call(input_tokens=1000, output_tokens=100, n_items=2)
    shares = allocate(c, [ItemSize("a", 100, outputs[0]), ItemSize("b", 300, outputs[1])], 1000, rates(c))
    assert [(s.input_tokens, s.output_tokens) for s in shares] == [(400, 40), (600, 60)]
    assert_adds_up(c, shares)


def test_odd_numbers_still_add_up_exactly():
    c = call(input_tokens=4549, output_tokens=1223, cw=17, cr=3, n_items=10)
    items = [ItemSize(f"s{k % 3}", 100 + 37 * k, 50 + 11 * k) for k in range(10)]
    shares = allocate(c, items, 15_000, rates(c))
    assert sum(s.n_items for s in shares) == 10
    assert_adds_up(c, shares)


def test_unknown_price_and_no_rates():
    c = call(model="claude-mystery-9", cost=None, n_items=2)
    shares = allocate(c, [ItemSize("a", 1, 1), ItemSize("b", 1, 1)], 10, None)
    assert [s.cost_usd for s in shares] == [None, None]
    assert_adds_up(c, shares)
    # a known cost without rates is split by token counts
    c = call(input_tokens=300, output_tokens=100, cost=0.0004, n_items=2)
    shares = allocate(c, [ItemSize("a", 0, 1), ItemSize("b", 0, 3)], 0, None)
    assert [s.cost_usd for s in shares] == [0.000175, 0.000225]
    assert_adds_up(c, shares)


def test_backfill_shapes_more_items_in_call_than_known_and_no_items():
    c = call(n_items=5)
    shares = allocate(c, [ItemSize("a", 10, 1), ItemSize("b", 10, 1)], 100, rates(c))
    assert sum(s.n_items for s in shares) == 5
    assert_adds_up(c, shares)
    assert allocate(c, [], 100, rates(c)) == []


def test_failed_call_with_no_tokens():
    c = call(input_tokens=0, output_tokens=0, cost=None, n_items=2)
    shares = allocate(c, [ItemSize("a", 10), ItemSize("b", 20)], 100, rates(c))
    assert [(s.source_id, s.n_items, s.input_tokens, s.cost_usd) for s in shares] == [("a", 1, 0, None), ("b", 1, 0, None)]


def test_whole_call_for_extraction():
    c = call(input_tokens=20_000, output_tokens=1_000, n_items=9)
    assert whole_call(c, "pg") == [SourceShare("pg", 9, 20_000, 1_000, 0, 0, c["cost_usd"])]
