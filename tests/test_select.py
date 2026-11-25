from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from digest.select import Pick, Selection, pick, subscriber_score
from digest.sources.base import RawItem
from digest.store import SharedEnrichment
from digest.topics import OTHER_GROUP, Group, Taxonomy, Topic

T0 = datetime(2026, 10, 1, tzinfo=UTC)


def _topic(id_: str, group: str) -> Topic:
    return Topic(id=id_, group_id=group, label=id_.title(), label_he=f"{id_} (he)", description=f"About {id_}.")


TAXONOMY = Taxonomy(
    version=7,
    guidance="Readers are SAS practitioners.",
    groups=(
        Group("ai-agents", "AI agents", "סוכני AI", (
            _topic("sas-ram", "ai-agents"),
            _topic("agent-frameworks", "ai-agents"),
            _topic("genai-llms", "ai-agents"),
        )),
        Group("ml", "ML & MLOps", "למידת מכונה", (
            _topic("mlops", "ml"),
            _topic("forecasting", "ml"),
        )),
        Group(OTHER_GROUP, "Other", "אחר", (), subscribable=False),
    ),
    retired={},
)
ALL = frozenset(TAXONOMY.topic_ids)


def shared(url: str, scores: dict[str, int], group: str = "ai-agents", language: str = "") -> SharedEnrichment:
    return SharedEnrichment(
        item_url=url, description=f"About {url}.", group_id=group, group_label=group, reason="Because.",
        scores=scores, model="claude-haiku-5-5", enriched_at=T0, taxonomy_version=TAXONOMY.version,
        language=language,
    )


def item(name: str, source: str = "a", hours: float | None = 0) -> RawItem:
    """An item from ``source`` published ``hours`` after T0 (None = undated); higher = newer."""
    published = None if hours is None else T0 + timedelta(hours=hours)
    return RawItem(f"https://example.com/{name}", name, source, published)


def cand(name: str, score: int, source: str = "a", hours: float | None = 0, topic: str = "agent-frameworks",
         group: str = "ai-agents"):
    it = item(name, source, hours)
    return it, shared(it.url, {topic: score} if score else {}, group)


def names(urls) -> list[str]:
    return [u.rsplit("/", 1)[-1] for u in urls]


def shown(sel: Selection) -> list[str]:
    return names(p.item.url for p in sel.shown)


def run(candidates, topics=ALL, *, cap=10, per_source_cap=10, min_score=1) -> Selection:
    return pick(candidates, topics, TAXONOMY, cap=cap, per_source_cap=per_source_cap, min_score=min_score)


# --- subscriber_score -------------------------------------------------------------------------

def test_score_is_restricted_to_the_subscribers_topics():
    e = shared("u", {"sas-ram": 3, "mlops": 2, "forecasting": 1})
    assert subscriber_score(e, frozenset({"mlops", "forecasting"}), TAXONOMY) == (2, "ml")
    assert subscriber_score(e, frozenset({"forecasting"}), TAXONOMY) == (1, "ml")
    assert subscriber_score(e, frozenset({"sas-ram"}), TAXONOMY) == (3, "ai-agents")


def test_best_score_wins_and_names_its_group_even_against_claudes_group():
    e = shared("u", {"sas-ram": 1, "agent-frameworks": 2, "mlops": 3}, group="ai-agents")
    assert subscriber_score(e, ALL, TAXONOMY) == (3, "ml")


@pytest.mark.parametrize("claude_group, expected", [("ml", "ml"), ("ai-agents", "ai-agents")])
def test_tie_across_groups_prefers_claudes_group_when_it_is_tied(claude_group, expected):
    e = shared("u", {"mlops": 2, "sas-ram": 2, "forecasting": 1}, group=claude_group)
    assert subscriber_score(e, ALL, TAXONOMY) == (2, expected)


@pytest.mark.parametrize("claude_group", [OTHER_GROUP, "unknown-group"])
def test_tie_across_groups_otherwise_takes_taxonomy_order(claude_group):
    # dict order puts ml first; taxonomy order (ai-agents before ml) decides
    e = shared("u", {"forecasting": 2, "genai-llms": 2}, group=claude_group)
    assert subscriber_score(e, ALL, TAXONOMY) == (2, "ai-agents")


def test_tie_rule_only_considers_the_subscribers_tied_topics():
    # Claude's group (ai-agents) has the top score overall, but not among this subscriber's topics
    e = shared("u", {"sas-ram": 3, "genai-llms": 1, "mlops": 1}, group="ai-agents")
    assert subscriber_score(e, frozenset({"genai-llms", "mlops"}), TAXONOMY) == (1, "ai-agents")
    assert subscriber_score(e, frozenset({"mlops"}), TAXONOMY) == (1, "ml")


def test_unknown_sub_topic_ids_are_ignored():
    e = shared("u", {"retired-topic": 3, "mlops": 1})
    assert subscriber_score(e, ALL | {"retired-topic"}, TAXONOMY) == (1, "ml")
    assert subscriber_score(shared("u", {"retired-topic": 3}), frozenset({"retired-topic"}), TAXONOMY) == (0, None)


@pytest.mark.parametrize("scores, topics", [
    ({}, ALL),  # Claude found no sub-topic
    ({"sas-ram": 3}, frozenset({"mlops"})),  # scored, but not on the subscriber's topics
    ({"sas-ram": 3}, frozenset()),  # a subscriber without topics
    ({"mlops": 0}, ALL),  # a stray zero is no match
])
def test_nothing_matching_is_zero_and_no_group(scores, topics):
    assert subscriber_score(shared("u", scores), topics, TAXONOMY) == (0, None)


def test_topics_given_as_a_string_is_rejected():
    with pytest.raises(TypeError):
        subscriber_score(shared("u", {"sas-ram": 3}), "sas-ram", TAXONOMY)  # type: ignore[arg-type]


# --- pick: caps ---------------------------------------------------------------------------------

@pytest.mark.parametrize("cap", [1, 8, 10, 15])
def test_total_cap_shows_the_best_and_cuts_the_rest_in_ranking_order(cap):
    # 20 items over 10 sources, two each; item k is k hours newer, so newest = highest k
    cands = [cand(f"i{k:02}", 2, source=f"s{k % 10}", hours=k) for k in range(1, 21)]
    sel = run(cands, cap=cap, per_source_cap=2)
    newest_first = [f"i{k:02}" for k in range(20, 0, -1)]
    assert shown(sel) == newest_first[:cap]
    assert names(sel.cut) == newest_first[cap:]
    assert (sel.n_below_min, sel.n_unscored) == (0, 0)


def test_cap_above_the_candidates_shows_everything():
    sel = run([cand("x", 3), cand("y", 1, hours=1)], cap=15)
    assert shown(sel) == ["x", "y"] and sel.cut == ()


def test_per_source_cap_cuts_the_extra_and_other_sources_still_fill():
    cands = (
        [cand(f"a{k}", 3, source="a", hours=10 + k) for k in range(5)]  # best and newest: a4..a0
        + [cand(f"b{k}", 2, source="b", hours=k) for k in range(3)]
        + [cand(f"c{k}", 1, source="c", hours=k) for k in range(2)]
    )
    sel = run(cands, cap=8, per_source_cap=3)
    assert shown(sel) == ["a4", "a3", "a2", "b2", "b1", "b0", "c1", "c0"]
    assert names(sel.cut) == ["a1", "a0"]


def test_per_source_cap_counts_shown_items_only_and_the_total_cap_cuts_everything_after():
    cands = (
        [cand(f"a{k}", 3, source="a", hours=k) for k in range(3)]
        + [cand(f"b{k}", 2, source="b", hours=k) for k in range(3)]
        + [cand("c0", 1, source="c")]
    )
    sel = run(cands, cap=4, per_source_cap=2)
    assert shown(sel) == ["a2", "a1", "b2", "b1"]
    # a0: its source is full; b0 and c0: the issue is full (c had nothing shown)
    assert names(sel.cut) == ["a0", "b0", "c0"]


# --- pick: minimum score, unscored, ordering ------------------------------------------------------

def test_min_score_keeps_low_scores_out_of_shown_and_cut():
    cands = [cand("one", 1, hours=3), cand("two", 2, hours=2), cand("three", 3, hours=1), cand("zero", 0, hours=4)]
    sel = run(cands, min_score=2)
    assert shown(sel) == ["three", "two"]
    assert sel.cut == () and sel.n_below_min == 2

    sel = run(cands, min_score=1, cap=2)
    assert shown(sel) == ["three", "two"] and names(sel.cut) == ["one"] and sel.n_below_min == 1

    sel = run(cands, min_score=3)
    assert shown(sel) == ["three"] and sel.n_below_min == 3


def test_items_off_the_subscribers_topics_count_as_below_min():
    cands = [cand("ram", 3, topic="sas-ram"), cand("ops", 3, topic="mlops", group="ml")]
    sel = run(cands, frozenset({"mlops"}))
    assert shown(sel) == ["ops"] and sel.cut == () and sel.n_below_min == 1


def test_unscored_candidates_are_counted_and_take_no_slot():
    cands = [(item("new", hours=9), None), cand("old", 1), (item("undated", hours=None), None)]
    sel = run(cands, cap=1)
    assert shown(sel) == ["old"] and sel.cut == ()
    assert (sel.n_unscored, sel.n_below_min) == (2, 0)


def test_ordering_score_then_newest_then_undated_then_url():
    cands = [
        cand("b-undated", 2, hours=None),
        cand("old-3", 3, hours=0),
        cand("b-same", 2, hours=5),
        cand("a-undated", 2, hours=None),
        cand("newest-2", 2, hours=9),
        cand("a-same", 2, hours=5),
        cand("undated-3", 3, hours=None),
        cand("new-1", 1, hours=99),
    ]
    expected = ["old-3", "undated-3", "newest-2", "a-same", "b-same", "a-undated", "b-undated", "new-1"]
    assert shown(run(cands)) == expected
    assert shown(run(list(reversed(cands)))) == expected  # independent of input order
    # the cut keeps ranking order too
    assert names(run(cands, cap=2).cut) == expected[2:]


def test_pick_carries_the_item_its_enrichment_and_the_subscribers_score_and_group():
    it = item("x")
    e = shared(it.url, {"sas-ram": 1, "mlops": 3}, group="ai-agents")
    (p,) = run([(it, e)], frozenset({"sas-ram"})).shown
    assert p == Pick(item=it, shared=e, score=1, group_id="ai-agents")
    (p,) = run([(it, e)], frozenset({"sas-ram", "mlops"})).shown
    assert (p.score, p.group_id) == (3, "ml") and p.item is it and p.shared is e


def test_a_subscriber_with_a_whole_group_sees_all_its_sub_topics():
    topics = TAXONOMY.expand(["ai-agents"])  # the caller expands groups; pick gets sub-topic ids
    cands = [
        cand("ram", 2, topic="sas-ram", hours=3),
        cand("frameworks", 2, topic="agent-frameworks", hours=2),
        cand("llms", 2, topic="genai-llms", hours=1, group=OTHER_GROUP),
        cand("ops", 3, topic="mlops", group="ml"),
    ]
    sel = run(cands, topics)
    assert shown(sel) == ["ram", "frameworks", "llms"]
    assert {p.group_id for p in sel.shown} == {"ai-agents"}
    assert sel.n_below_min == 1


# --- pick: edge cases ---------------------------------------------------------------------------

def test_no_candidates_is_an_empty_selection():
    assert run([]) == Selection(shown=(), cut=(), n_below_min=0, n_unscored=0)


def test_duplicate_urls_keep_the_first_occurrence():
    it = item("dup")
    first, second = shared(it.url, {"sas-ram": 1}), shared(it.url, {"sas-ram": 3})
    sel = run([(it, first), (it, second), (it, None)])
    assert [(p.shared, p.score) for p in sel.shown] == [(first, 1)]
    assert (sel.cut, sel.n_below_min, sel.n_unscored) == ((), 0, 0)

    sel = run([(it, None), (it, second)])  # first unscored: the later scored copy is ignored too
    assert (sel.shown, sel.n_unscored) == ((), 1)


def test_enrichment_of_another_url_is_rejected():
    with pytest.raises(ValueError, match="paired with item"):
        run([(item("x"), shared("https://example.com/y", {"sas-ram": 3}))])


@pytest.mark.parametrize("kw", [
    {"cap": 0}, {"cap": -1}, {"cap": 2.5}, {"cap": True},
    {"per_source_cap": 0}, {"per_source_cap": None},
    {"min_score": 0}, {"min_score": 4}, {"min_score": "2"},
])
def test_invalid_arguments_raise(kw):
    args = {"cap": 8, "per_source_cap": 3, "min_score": 1} | kw
    with pytest.raises(ValueError, match=next(iter(kw))):
        pick([cand("x", 3)], ALL, TAXONOMY, **args)


def test_selection_is_immutable():
    sel = run([cand("x", 3)])
    assert isinstance(sel.shown, tuple) and isinstance(sel.cut, tuple)
    with pytest.raises(AttributeError):
        sel.cut = ()  # type: ignore[misc]


# --- gated sources (a source filter group, e.g. github -> gh-sassoftware) ----------------------

GATED = replace(TAXONOMY, groups=(
    *TAXONOMY.groups[:2],
    Group("code", "Code updates", "קוד", (), include_source="gh"),
    TAXONOMY.groups[2],
))


def gated(candidates, topics=ALL, sources=frozenset(), **kw) -> Selection:
    kw = {"cap": 10, "per_source_cap": 10, "min_score": 1, **kw}
    return pick(candidates, topics, GATED, sources=sources, **kw)


def test_a_gated_source_is_skipped_for_a_subscriber_who_did_not_let_it_through():
    cands = [cand("blog", 2, source="a"), cand("commit", 3, source="gh"), cand("commit-low", 1, source="gh")]
    sel = gated(cands, min_score=2)
    assert shown(sel) == ["blog"]
    assert sel.cut == () and (sel.n_below_min, sel.n_unscored, sel.n_filtered) == (0, 0, 2)


def test_a_gated_source_is_ranked_like_any_other_for_a_subscriber_who_let_it_through():
    cands = [cand("blog", 2, source="a"), cand("commit", 3, source="gh"), cand("commit-low", 1, source="gh"),
             cand("commit-off", 3, source="gh", topic="mlops")]
    sel = gated(cands, topics=frozenset({"agent-frameworks"}), sources=frozenset({"gh"}), min_score=2)
    assert shown(sel) == ["commit", "blog"]
    assert sel.cut == () and (sel.n_below_min, sel.n_unscored, sel.n_filtered) == (2, 0, 0)  # low + off-topic


def test_the_per_source_cap_applies_to_a_gated_source():
    cands = [cand(f"c{n}", 3, source="gh", hours=n) for n in range(4)] + [cand("blog", 1, source="a")]
    sel = gated(cands, sources=frozenset({"gh"}), per_source_cap=2)
    assert shown(sel) == ["c3", "c2", "blog"]
    assert names(sel.cut) == ["c1", "c0"] and sel.n_filtered == 0


def test_unscored_items_of_a_blocked_source_are_filtered_not_waited_for():
    it = item("commit", source="gh")
    sel = gated([(it, None), cand("blog", 2)])
    assert shown(sel) == ["blog"] and (sel.n_unscored, sel.n_filtered) == (0, 1)
    sel = gated([(it, None)], sources=frozenset({"gh"}))
    assert (sel.n_unscored, sel.n_filtered) == (1, 0)


def test_ungated_sources_are_never_filtered_and_unknown_sources_in_sources_do_nothing():
    cands = [cand("blog", 2, source="a"), cand("video", 2, source="yt")]
    assert shown(gated(cands)) == shown(gated(cands, sources=frozenset({"zz", "gh"}))) == ["blog", "video"]


def test_duplicate_filtered_urls_count_once():
    c = cand("commit", 3, source="gh")
    assert gated([c, c]).n_filtered == 1


def test_without_gated_sources_nothing_is_filtered():
    sel = run([cand("commit", 3, source="gh")])
    assert shown(sel) == ["commit"] and sel.n_filtered == 0
    assert Selection(shown=(), cut=(), n_below_min=0, n_unscored=0).n_filtered == 0


def test_sources_given_as_a_string_is_rejected():
    with pytest.raises(TypeError, match="sources"):
        gated([cand("commit", 3, source="gh")], sources="gh")  # type: ignore[arg-type]


# ---------------------------------------------------------------- language: non-English needs the top score

SASLA = "https://blogs.sas.com/content/sasla/2026/11/24/"


def lang_cand(url: str, title: str, score: int, language: str):
    it = RawItem(url, title, "sas-blogs", T0)
    return it, shared(url, {"genai-llms": score}, language=language)


def _picks(cands, min_score):
    return pick(cands, ALL, TAXONOMY, cap=10, per_source_cap=10, min_score=min_score)


def test_language_twins_of_one_post_are_not_shown_at_daily_min_score():
    # 2026-11-24: SAS Latin America posts every article in Spanish and Portuguese; both scored 1
    es = lang_cand(SASLA + "de-los-datos-a-la-accion-con-marketing-decisioning",
                   "De los datos a la acción: Cómo elegir la mejor experiencia para cada cliente con SAS 360 "
                   "Marketing Decisioning", 1, "es")
    pt = lang_cand(SASLA + "dos-dados-a-acao-com-o-sas-360-marketing-decisioning",
                   "Dos dados à ação Como escolher a melhor experiência para cada cliente com o SAS 360 "
                   "Marketing Decisioning", 1, "pt")
    sel = _picks([es, pt], min_score=1)
    assert sel.shown == () and sel.cut == () and sel.n_below_min == 2


def test_a_non_english_item_with_the_top_score_is_shown():
    sel = _picks([lang_cand("https://e.com/es", "es", 3, "es"), lang_cand("https://e.com/pt", "pt", 2, "pt")],
                 min_score=1)
    assert names(p.item.url for p in sel.shown) == ["es"] and sel.n_below_min == 1


def test_a_score_2_non_english_item_is_not_shown_at_min_score_2_either():
    sel = _picks([lang_cand("https://e.com/ja", "ja", 2, "ja"), lang_cand("https://e.com/en", "en", 2, "en")],
                 min_score=2)
    assert names(p.item.url for p in sel.shown) == ["en"] and sel.n_below_min == 1


@pytest.mark.parametrize("language", ["", "en"])
def test_unknown_and_english_items_keep_the_min_score(language):
    sel = _picks([lang_cand("https://e.com/x", "x", 1, language)], min_score=1)
    assert names(p.item.url for p in sel.shown) == ["x"] and sel.n_below_min == 0
    assert _picks([lang_cand("https://e.com/x", "x", 1, language)], min_score=2).n_below_min == 1
