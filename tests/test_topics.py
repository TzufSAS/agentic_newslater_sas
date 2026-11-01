import copy
import re
from pathlib import Path

import pytest
import yaml

from digest.topics import (
    DEFAULT_TOPICS_PATH,
    OTHER_GROUP,
    Group,
    Taxonomy,
    Topic,
    load_taxonomy,
)

REPO = Path(__file__).parent.parent
HEBREW = re.compile(r"[א-ת]")

EXPECTED_TREE = [
    ("ai-agents", ["sas-ram", "agent-frameworks", "genai-llms"]),
    ("viya-releases", ["platform-releases", "intelligent-decisioning", "visual-analytics", "data-management"]),
    ("viya-integrations", ["cloud", "open-source", "apis-third-party"]),
    ("customer-use-cases", ["banking-insurance", "fraud-risk-compliance", "other-industries"]),
    ("ml-mlops", ["ml-statistics", "mlops-model-manager", "forecasting-optimization"]),
    ("sas-programming", ["sas-language", "sas9-migration"]),
    ("viya-admin", ["deployment-kubernetes", "security-upgrades"]),
    ("learning-events", ["tutorials", "events-training"]),
    ("github", []),  # a source filter, not a subject
    ("other", []),
]


# --- the real topics.yaml -------------------------------------------------------------------


@pytest.fixture(scope="module")
def real():
    return load_taxonomy(REPO / "topics.yaml")


def test_real_taxonomy_tree(real):
    assert [(g.id, [t.id for t in g.topics]) for g in real.groups] == EXPECTED_TREE
    assert real.version >= 1
    assert real.retired == {}


def test_real_other_group_last_and_closed(real):
    other = real.groups[-1]
    assert other.id == OTHER_GROUP
    assert other.subscribable is False and other.topics == ()
    assert all(g.subscribable for g in real.groups[:-1])


def test_real_labels_and_descriptions(real):
    for g in real.groups:
        assert g.label and HEBREW.search(g.label_he), g.id
        for t in g.topics:
            assert t.group_id == g.id
            assert t.label and t.description and "\n" not in t.description, t.id
            assert HEBREW.search(t.label_he), t.id


def test_real_guidance(real):
    assert "SAS 9" in real.guidance
    assert len(real.guidance.splitlines()) <= 12


def test_default_path_is_repo_topics_yaml(monkeypatch, real):
    monkeypatch.chdir(REPO)
    assert DEFAULT_TOPICS_PATH == Path("topics.yaml")
    assert load_taxonomy() == real


def test_real_resolve_group(real):
    assert real.expand(["ai-agents"]) == {"sas-ram", "agent-frameworks", "genai-llms"}


def test_real_github_is_the_only_source_filter(real):
    github = real.group("github")
    assert github.is_filter and github.include_source == "gh-sassoftware"
    assert github.topics == () and github.subscribable
    assert (github.label, github.label_he) == ("GitHub code updates", "עדכוני קוד מ-GitHub")
    assert github.note_he == "מפורט וטכני – מתאים בעיקר למפתחים ולאדמינים. מוסיף עדכוני GitHub רק בנושאים שבחרת."
    assert real.filter_groups == (github,)
    assert real.gated_sources == {"gh-sassoftware": "github"}
    assert [g.id for g in real.scored_groups] == [g for g, _ in EXPECTED_TREE if g != "github"]
    assert all(not g.note_he for g in real.groups if g.id != "github")
    assert real.version == 1  # a source filter changes no scoring meaning: no re-scoring


def test_real_gated_sources_exist_in_sources_yaml(real):
    from digest.registry import load_registry

    ids = {s.id for s in load_registry(REPO / "sources.yaml")}
    assert set(real.gated_sources) <= ids


def test_real_github_selects_no_sub_topic_but_lets_its_source_through(real):
    assert real.resolve(["github"]) == (frozenset(), ())
    assert real.resolve(["github", "cloud"]) == (frozenset({"cloud"}), ())
    assert real.included_sources(["cloud", "github"]) == {"gh-sassoftware"}
    assert real.included_sources(["cloud", "ai-agents"]) == frozenset()
    assert real.summarize(["github", "cloud"]) == ["Cloud providers", "GitHub code updates"]


# --- small taxonomies written to tmp_path ---------------------------------------------------


def _topic(id_, desc="Something."):
    return {"id": id_, "label": id_.title(), "label_he": "נושא", "description": desc}


BASE = {
    "version": 1,
    "guidance": "Score for SAS people.\nNot for marketing.\n",
    "groups": [
        {"id": "alpha", "label": "Alpha", "label_he": "אלפא",
         "topics": [_topic("alpha-one"), _topic("alpha-two")]},
        {"id": "beta", "label": "Beta", "label_he": "בטא", "topics": [_topic("beta-one")]},
        {"id": "other", "label": "Other", "label_he": "אחר", "subscribable": False, "topics": []},
    ],
    "retired": {"old-alpha": "alpha", "old-one": "beta-one"},
}


def _write(tmp_path, data):
    p = tmp_path / "topics.yaml"
    p.write_text(data if isinstance(data, str) else yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return p


def _base():
    return copy.deepcopy(BASE)


@pytest.fixture
def tax(tmp_path):
    return load_taxonomy(_write(tmp_path, _base()))


def test_small_taxonomy_loads(tax):
    assert tax.version == 1
    assert tax.guidance == "Score for SAS people.\nNot for marketing."
    assert tax.group_ids == ("alpha", "beta", "other")
    assert tax.topic_ids == ("alpha-one", "alpha-two", "beta-one")
    assert tax.retired == {"old-alpha": "alpha", "old-one": "beta-one"}
    assert tax.topic("beta-one") == Topic("beta-one", "beta", "Beta-One", "נושא", "Something.")


def test_whitespace_normalised_and_optional_fields(tmp_path):
    d = _base()
    d["groups"][0]["label"] = "  Alpha \n  group "
    d["groups"][0]["topics"][0]["description"] = "Line one\n  line two.  "
    del d["groups"][2]["topics"]  # the catch-all may omit its empty list
    del d["retired"]
    t = load_taxonomy(_write(tmp_path, d))
    assert t.group("alpha").label == "Alpha group"
    assert t.topic("alpha-one").description == "Line one line two."
    assert t.group("other").topics == ()
    assert t.retired == {}


def test_note_he_on_any_group_is_optional_and_one_line(tmp_path):
    d = _base()
    d["groups"][0]["note_he"] = "  שורה\n  אחת "
    t = load_taxonomy(_write(tmp_path, d))
    assert t.group("alpha").note_he == "שורה אחת"
    assert t.group("beta").note_he == "" and not t.group("beta").is_filter


def test_retired_null_is_empty(tmp_path):
    text = yaml.safe_dump(_base(), allow_unicode=True).replace("retired:\n  old-alpha: alpha\n  old-one: beta-one\n", "retired:\n")
    assert load_taxonomy(_write(tmp_path, text)).retired == {}


def _set(path, value):
    """A mutator that sets d[path[0]][path[1]]... = value."""
    def mutate(d):
        node = d
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
    return mutate


def _delete(path):
    def mutate(d):
        node = d
        for key in path[:-1]:
            node = node[key]
        del node[path[-1]]
    return mutate


def _swap_last_groups(d):
    d["groups"][1], d["groups"][2] = d["groups"][2], d["groups"][1]


INVALID = {
    "duplicate id across group and sub-topic": (
        _set(["groups", 1, "topics", 0, "id"], "alpha"), r"duplicate id 'alpha'.*group 'alpha'.*group 'beta'"),
    "duplicate sub-topic across groups": (
        _set(["groups", 1, "topics", 0, "id"], "alpha-two"), r"duplicate id 'alpha-two'"),
    "duplicate group id": (
        _set(["groups", 1, "id"], "alpha"), r"duplicate id 'alpha'"),
    "bad id: uppercase and space": (
        _set(["groups", 0, "topics", 1, "id"], "Alpha Two"), r"groups\[0\] \('alpha'\)\.topics\[1\] \('Alpha Two'\)\.id"),
    "bad id: underscore": (_set(["groups", 0, "id"], "al_pha"), r"\('al_pha'\)\.id: String should match pattern"),
    "bad id: double dash": (_set(["groups", 0, "id"], "al--pha"), r"pattern"),
    "bad id: trailing dash": (_set(["groups", 0, "id"], "alpha-"), r"pattern"),
    "bad id: not a string": (_set(["groups", 0, "id"], 7), r"groups\[0\]\.id"),
    "subscribable group with no sub-topics": (
        _set(["groups", 1, "topics"], []), r"group 'beta' has no sub-topics"),
    "other missing": (lambda d: d["groups"].pop(), r"missing the catch-all group 'other'"),
    "other not last": (_swap_last_groups, r"'other' must be the last group"),
    "other subscribable": (_set(["groups", 2, "subscribable"], True), r"'other' must have subscribable: false"),
    "other subscribable by default": (_delete(["groups", 2, "subscribable"]), r"subscribable: false"),
    "other with sub-topics": (
        _set(["groups", 2, "topics"], [_topic("misc")]), r"'other' must have no sub-topics"),
    "non-subscribable group besides other": (
        _set(["groups", 0, "subscribable"], False), r"group 'alpha': only 'other' may have subscribable: false"),
    "subscribable not a bool": (_set(["groups", 0, "subscribable"], "yes please"), r"subscribable"),
    "unknown top-level key": (_set(["versoin"], 2), r"versoin: unknown key"),
    "unknown group key": (_set(["groups", 1, "lable"], "B"), r"groups\[1\] \('beta'\)\.lable: unknown key"),
    "unknown sub-topic key": (
        _set(["groups", 0, "topics", 0, "descripton"], "x"), r"topics\[0\] \('alpha-one'\)\.descripton: unknown key"),
    "retired points to unknown id": (_set(["retired", "old-two"], "nope"), r"retired id 'old-two' maps to unknown id 'nope'"),
    "retired points to other": (_set(["retired", "old-two"], "other"), r"cannot map to 'other'"),
    "retired key is live": (_set(["retired", "beta-one"], "alpha-one"), r"retired id 'beta-one' is still live"),
    "retired key is live group other": (_set(["retired", "other"], "alpha"), r"retired id 'other' is still live"),
    "chained retired": (_set(["retired", "older-one"], "old-one"), r"'older-one' maps to 'old-one', which is itself retired"),
    "retired key bad format": (
        _set(["retired", "Old One"], "alpha"), r"retired\['Old One'\] \(the old id\): String should match pattern"),
    "retired value bad format": (_set(["retired", "old-two"], "Alpha"), r"retired\['old-two'\]: String should match"),
    "retired not a mapping": (_set(["retired"], ["old-one"]), r"retired: must be a mapping"),
    "blank label_he on sub-topic": (
        _set(["groups", 0, "topics", 1, "label_he"], "   "), r"\('alpha-two'\)\.label_he: must not be blank"),
    "blank label_he on group": (_set(["groups", 1, "label_he"], ""), r"\('beta'\)\.label_he: must not be blank"),
    "blank label": (_set(["groups", 1, "label"], " \n "), r"\('beta'\)\.label: must not be blank"),
    "label not a string": (_set(["groups", 1, "label"], 5), r"\('beta'\)\.label: Input should be a valid string"),
    "missing description": (
        _delete(["groups", 0, "topics", 0, "description"]), r"\('alpha-one'\)\.description: required field is missing"),
    "blank description": (_set(["groups", 0, "topics", 0, "description"], ""), r"description: must not be blank"),
    "missing label_he": (_delete(["groups", 0, "label_he"]), r"\('alpha'\)\.label_he: required field is missing"),
    "version 0": (_set(["version"], 0), r"version: Input should be greater than or equal to 1"),
    "version not an int": (_set(["version"], "1"), r"version"),
    "version bool": (_set(["version"], True), r"version"),
    "version missing": (_delete(["version"]), r"version: required field is missing"),
    "guidance blank": (_set(["guidance"], "  \n "), r"guidance: must not be blank"),
    "guidance missing": (_delete(["guidance"]), r"guidance: required field is missing"),
    "groups empty": (_set(["groups"], []), r"groups: List should have at least 1 item"),
    "groups not a list": (_set(["groups"], {"alpha": 1}), r"groups"),
    "group not a mapping": (_set(["groups", 0], "alpha"), r"groups\[0\]: must be a mapping"),
}


@pytest.mark.parametrize("mutate,pattern", INVALID.values(), ids=INVALID.keys())
def test_invalid_taxonomy_rejected(tmp_path, mutate, pattern):
    d = _base()
    mutate(d)
    p = _write(tmp_path, d)
    with pytest.raises(ValueError) as e:
        load_taxonomy(p)
    assert str(p) in str(e.value)
    assert re.search(pattern, str(e.value)), str(e.value)


# --- source filter groups (include_source) -----------------------------------------------------

FILTER = {"id": "code", "label": "Code updates", "label_he": "קוד", "note_he": "רק בנושאים שבחרת.",
          "include_source": "gh-x", "topics": []}


def _with_filter(**over):
    """BASE plus the filter group ``code`` (source ``gh-x``) before 'other', and a retired id for it."""
    d = _base()
    d["groups"].insert(2, {**FILTER, **over})
    d["retired"]["old-code"] = "code"
    return d


@pytest.fixture
def ftax(tmp_path):
    return load_taxonomy(_write(tmp_path, _with_filter()))


def test_filter_group_loads(ftax):
    code = ftax.group("code")
    assert code == Group("code", "Code updates", "קוד", (), include_source="gh-x", note_he="רק בנושאים שבחרת.")
    assert code.is_filter and code.subscribable
    assert ftax.group_ids == ("alpha", "beta", "code", "other")  # one namespace
    assert ftax.topic_ids == ("alpha-one", "alpha-two", "beta-one")
    assert [g.id for g in ftax.scored_groups] == ["alpha", "beta", "other"]
    assert ftax.filter_groups == (code,)
    assert ftax.gated_sources == {"gh-x": "code"}


def test_filter_group_may_omit_its_empty_topics_and_its_note(tmp_path):
    d = _with_filter()
    del d["groups"][2]["topics"], d["groups"][2]["note_he"]
    t = load_taxonomy(_write(tmp_path, d))
    assert t.group("code").topics == () and t.group("code").note_he == ""


def test_two_filter_groups_for_two_sources(tmp_path):
    d = _with_filter()
    d["groups"].insert(3, {**FILTER, "id": "videos", "label": "Videos", "include_source": "yt-y"})
    t = load_taxonomy(_write(tmp_path, d))
    assert t.gated_sources == {"gh-x": "code", "yt-y": "videos"}
    assert t.included_sources(["videos", "alpha"]) == {"yt-y"}
    assert t.included_sources(["videos", "code"]) == {"gh-x", "yt-y"}
    assert t.summarize(["videos", "beta", "code"]) == ["Beta", "Code updates", "Videos"]  # filters: file order


def test_gated_sources_is_read_only(ftax):
    with pytest.raises(TypeError):
        ftax.gated_sources["gh-y"] = "code"  # type: ignore[index]


def test_resolve_filter_group_is_known_and_selects_nothing(ftax):
    assert ftax.resolve(["code"]) == (frozenset(), ())
    assert ftax.resolve(["code", "alpha-one"]) == (frozenset({"alpha-one"}), ())
    assert ftax.resolve(["old-code"]) == (frozenset(), ())  # retired -> the filter group
    assert ftax.expand(["code", "beta"]) == {"beta-one"}
    assert ftax.expand(["code"]) == frozenset()  # known: no ValueError


@pytest.mark.parametrize("ids, expected", [
    (["code"], {"gh-x"}),
    (["alpha", "code", "beta-one"], {"gh-x"}),
    (["old-code"], {"gh-x"}),  # retired ids are mapped
    ("code", {"gh-x"}),  # a lone id
    (iter(["beta", "code"]), {"gh-x"}),
    (["alpha", "beta-one"], set()),
    (["zeta", "other", None, 3, ["code"]], set()),
    ([], set()),
])
def test_included_sources(ftax, ids, expected):
    assert ftax.included_sources(ids) == frozenset(expected)


def test_included_sources_without_filter_groups(tax):
    assert tax.gated_sources == {} and tax.filter_groups == ()
    assert tax.included_sources(["alpha", "beta"]) == frozenset()


def test_summarize_lists_a_chosen_filter_group_after_the_subjects(ftax):
    assert ftax.summarize(["code", "alpha-one"]) == ["Alpha-One", "Code updates"]
    assert ftax.summarize(["beta", "code", "alpha"]) == ["Alpha", "Beta", "Code updates"]
    assert ftax.summarize(["old-code", "beta"]) == ["Beta", "Code updates"]
    assert ftax.summarize(["code"]) == ["Code updates"]
    assert ftax.summarize(iter(["code", "beta"])) == ["Beta", "Code updates"]  # an iterator is read once
    assert ftax.summarize("code") == ["Code updates"]
    assert ftax.summarize(["alpha"]) == ["Alpha"]  # not chosen: not listed


def _insert(group):
    def mutate(d):
        d["groups"].insert(3, group)
    return mutate


INVALID_FILTER = {
    "filter group with sub-topics": (
        _set(["groups", 2, "topics"], [_topic("code-one")]), r"group 'code' has include_source, so it must have no sub-topics"),
    "filter group not subscribable": (
        _set(["groups", 2, "subscribable"], False), r"group 'code' has include_source, so it must be subscribable"),
    "two groups for one source": (
        _insert({**FILTER, "id": "code-two"}), r"groups 'code' and 'code-two' both have include_source 'gh-x'"),
    "include_source blank": (_set(["groups", 2, "include_source"], ""), r"\('code'\)\.include_source: String should match"),
    "include_source with a space": (_set(["groups", 2, "include_source"], "gh x"), r"include_source: String should match"),
    "include_source upper case": (_set(["groups", 2, "include_source"], "GH-x"), r"include_source: String should match"),
    "include_source not a string": (_set(["groups", 2, "include_source"], 5), r"\('code'\)\.include_source"),
    "include_source null is a subject group without sub-topics": (
        _set(["groups", 2, "include_source"], None), r"group 'code' has no sub-topics"),
    "other with include_source": (_set(["groups", 3, "include_source"], "gh-y"), r"'other' cannot have include_source"),
    "subject group without sub-topics next to a filter": (
        _set(["groups", 1, "topics"], []), r"group 'beta' has no sub-topics"),
    "note_he blank": (_set(["groups", 2, "note_he"], "  \n "), r"\('code'\)\.note_he: must not be blank"),
    "note_he not a string": (_set(["groups", 2, "note_he"], 3), r"\('code'\)\.note_he"),
    "filter id clashes with a sub-topic": (_set(["groups", 2, "id"], "beta-one"), r"duplicate id 'beta-one'"),
    "unknown key on a filter group": (_set(["groups", 2, "include_sources"], "gh-x"), r"include_sources: unknown key"),
}


@pytest.mark.parametrize("mutate,pattern", INVALID_FILTER.values(), ids=INVALID_FILTER.keys())
def test_invalid_filter_group_rejected(tmp_path, mutate, pattern):
    d = _with_filter()
    mutate(d)
    p = _write(tmp_path, d)
    with pytest.raises(ValueError) as e:
        load_taxonomy(p)
    assert str(p) in str(e.value)
    assert re.search(pattern, str(e.value)), str(e.value)


@pytest.mark.parametrize("text,pattern", [
    ("groups: [unclosed\n", r"Invalid YAML in"),
    ("version: 1\n  bad: indent\n", r"Invalid YAML in"),
    ("- just\n- a list\n", r"top level must be a mapping"),
    ("", r"top level must be a mapping"),
])
def test_malformed_files_rejected(tmp_path, text, pattern):
    p = _write(tmp_path, text)
    with pytest.raises(ValueError, match=pattern) as e:
        load_taxonomy(p)
    assert str(p) in str(e.value)


def test_unreadable_file(tmp_path):
    with pytest.raises(ValueError, match="Cannot read taxonomy"):
        load_taxonomy(tmp_path / "missing.yaml")
    with pytest.raises(ValueError, match="Cannot read taxonomy"):
        load_taxonomy(tmp_path)  # a directory
    p = tmp_path / "latin1.yaml"
    p.write_bytes("version: 1\nguidance: caf\xe9\n".encode("latin-1"))
    with pytest.raises(ValueError, match="Cannot read taxonomy"):
        load_taxonomy(p)


# --- lookups --------------------------------------------------------------------------------


def test_lookups(tax):
    assert tax.topic("alpha-two").label == "Alpha-Two"
    assert tax.group("beta").topics == (tax.topic("beta-one"),)
    assert tax.group_of("alpha-two") is tax.group("alpha")
    assert tax.group(OTHER_GROUP).subscribable is False


@pytest.mark.parametrize("method,arg", [
    ("topic", "nope"), ("topic", "alpha"),  # a group id is not a sub-topic
    ("group", "nope"), ("group", "alpha-one"),  # a sub-topic id is not a group
    ("group_of", "nope"), ("group_of", "beta"),
    ("topic", "old-one"),  # retired ids are not looked up
])
def test_lookup_unknown_raises_key_error(tax, method, arg):
    with pytest.raises(KeyError):
        getattr(tax, method)(arg)


# --- resolve / expand -----------------------------------------------------------------------


def test_group_expands_to_its_sub_topics(tax):
    assert tax.resolve(["alpha"]) == (frozenset({"alpha-one", "alpha-two"}), ())


def test_mixed_group_and_sub_topics_dedupe(tax):
    assert tax.resolve(["alpha-one", "alpha", "beta-one", "beta-one"]) == (
        frozenset({"alpha-one", "alpha-two", "beta-one"}), ())


def test_retired_ids_map_to_live_ids(tax):
    assert tax.resolve(["old-alpha"]) == (frozenset({"alpha-one", "alpha-two"}), ())
    assert tax.expand(["old-one", "beta"]) == {"beta-one"}


def test_other_and_unknown_reported_in_order_deduped(tax):
    selected, unknown = tax.resolve(["zeta", "other", "alpha-one", "zeta", "old-nothing", "other"])
    assert selected == {"alpha-one"}
    assert unknown == ("zeta", "other", "old-nothing")


def test_expand_raises_naming_unknown_ids(tax):
    with pytest.raises(ValueError, match=r"unknown topic ids: 'zeta', 'other'"):
        tax.expand(["alpha", "zeta", "other"])


def test_non_string_ids_are_unknown(tax):
    class Broken:
        def __str__(self):
            raise RuntimeError("boom")

    selected, unknown = tax.resolve([None, 3, "beta-one", 3, ["alpha"], Broken()])
    assert selected == {"beta-one"}
    assert unknown[:3] == ("None", "3", "['alpha']")
    assert len(unknown) == 4 and "Broken" in unknown[3]
    with pytest.raises(ValueError, match="None"):
        tax.expand([None])


def test_empty_input(tax):
    assert tax.resolve([]) == (frozenset(), ())
    assert tax.expand(iter(())) == frozenset()


def test_lone_string_is_one_id(tax):
    assert tax.resolve("alpha-one") == (frozenset({"alpha-one"}), ())


def test_taxonomy_built_directly():
    a = Topic("a-one", "a", "A one", "א", "desc")
    t = Taxonomy(
        version=3,
        guidance="g",
        groups=(Group("a", "A", "א", (a,)), Group(OTHER_GROUP, "Other", "אחר", (), subscribable=False)),
        retired={"old": "a-one"},
    )
    assert t.topic("a-one") is a and t.group_of("a-one").id == "a"
    assert t.expand(["a", "old"]) == {"a-one"}
    assert t.resolve(["other"]) == (frozenset(), ("other",))


# --- summarize ------------------------------------------------------------------------------


def test_summarize_group_id_is_its_label(tax):
    assert tax.summarize(["alpha"]) == ["Alpha"]


def test_summarize_sub_topics_that_do_not_fill_a_group(tax):
    assert tax.summarize(["alpha-one"]) == ["Alpha-One"]


def test_summarize_group_not_repeated_by_its_sub_topics(tax):
    assert tax.summarize(["alpha-one", "alpha", "alpha-two"]) == ["Alpha"]


def test_summarize_all_sub_topics_chosen_one_by_one_make_the_group(tax):
    assert tax.summarize(["alpha-two", "alpha-one"]) == ["Alpha"]


def test_summarize_taxonomy_order_not_input_order(tax):
    assert tax.summarize(["beta", "alpha-two"]) == ["Alpha-Two", "Beta"]
    assert tax.summarize(["alpha-two", "beta"]) == ["Alpha-Two", "Beta"]


def test_summarize_maps_retired_ids(tax):
    assert tax.summarize(["old-alpha", "old-one"]) == ["Alpha", "Beta"]
    assert tax.summarize(["old-one", "old-alpha", "beta", "alpha"]) == ["Alpha", "Beta"]


def test_summarize_skips_unknown_and_other(tax):
    assert tax.summarize(["zeta", "other", None, 3]) == []
    assert tax.summarize(["zeta", "alpha-one", "other"]) == ["Alpha-One"]


def test_summarize_no_duplicates_and_empty_input(tax):
    assert tax.summarize(["alpha-one", "alpha-one"]) == ["Alpha-One"]
    assert tax.summarize([]) == []
    assert tax.summarize(iter(())) == []


def test_summarize_lone_string_is_one_id(tax):
    assert tax.summarize("alpha") == ["Alpha"]


def test_summarize_real_taxonomy(real):
    assert real.summarize(["cloud", "ai-agents"]) == ["AI agents", "Cloud providers"]
    assert real.summarize(["sas-ram", "cloud"]) == ["SAS Retrieval Agent Manager (RAM)", "Cloud providers"]


def test_summarize_in_hebrew_real_taxonomy(real):
    labels = real.summarize(["cloud", "ai-agents", "github"], "he")
    assert labels == [real.group("ai-agents").label_he, real.topic("cloud").label_he, real.group("github").label_he]
    assert labels[0] == "סוכני AI"
    assert real.summarize(["cloud", "ai-agents"], "en") == real.summarize(["cloud", "ai-agents"])  # en = default


def test_label_for():
    t = Topic("a-one", "a", "A one", "א אחד", "desc")
    g = Group("a", "A", "א", (t,))
    assert (t.label_for("he"), t.label_for("en")) == ("א אחד", "A one")
    assert (g.label_for("he"), g.label_for("en")) == ("א", "A")
