import pytest

from digest.cli import main
from digest.registry import load_profile_id, load_registry


def _write(tmp_path, text):
    p = tmp_path / "sources.yaml"
    p.write_text(text)
    return p


def test_defaults_merged_source_wins(tmp_path):
    p = _write(tmp_path, """
defaults:
  lookback_days: 3
  topics: [sas]
sources:
  - {id: a, name: A, type: rss, url: "http://a"}
  - {id: b, name: B, type: rss, lookback_days: 7, scraper: x}
""")
    a, b = load_registry(p)
    assert a.lookback_days == 3 and a.topics == ["sas"]
    assert b.lookback_days == 7 and b.scraper == "x"


def test_duplicate_ids_rejected(tmp_path):
    p = _write(tmp_path, """
sources:
  - {id: a, name: A, type: rss}
  - {id: a, name: A2, type: rss}
""")
    with pytest.raises(ValueError, match="duplicate"):
        load_registry(p)


def test_disabled_filtered(tmp_path):
    p = _write(tmp_path, """
sources:
  - {id: a, name: A, type: rss}
  - {id: b, name: B, type: rss, enabled: false}
""")
    assert [s.id for s in load_registry(p)] == ["a"]


def test_bad_yaml_and_shape(tmp_path):
    with pytest.raises(ValueError):
        load_registry(_write(tmp_path, "sources: [unclosed"))
    with pytest.raises(ValueError):
        load_registry(_write(tmp_path, "- just a list"))
    with pytest.raises(ValueError):
        load_registry(_write(tmp_path, "sources:\n  - {id: BAD ID, name: x, type: rss}"))


def test_load_profile_id(tmp_path):
    p = tmp_path / "profile.yaml"
    p.write_text("id: tzuf\nname: Tzuf\n")
    assert load_profile_id(p) == "tzuf"


def test_repo_profile_has_id():
    from pathlib import Path

    assert load_profile_id(Path(__file__).parent.parent / "profile.yaml") == "tzuf"


@pytest.mark.parametrize("text", ["name: x\n", "id: ''\n", "id: Has Spaces\n", "- a\n", "id: [x\n"])
def test_load_profile_id_rejects_bad(tmp_path, text):
    p = tmp_path / "profile.yaml"
    p.write_text(text)
    with pytest.raises(ValueError):
        load_profile_id(p)
    with pytest.raises(ValueError, match="Cannot read"):
        load_profile_id(tmp_path / "missing.yaml")


def test_cli_no_longer_reads_profile_yaml(tmp_path):
    # M7.2: subscribers replace profile.yaml; --profile is gone (argparse exits 2)
    with pytest.raises(SystemExit) as ei:
        main(["run", "--dry-run", "--profile", str(tmp_path / "profile.yaml"), "--db", str(tmp_path / "x.db")])
    assert ei.value.code == 2
    assert not (tmp_path / "x.db").exists()


# ---------------------------------------------------------------- full profile (milestone 3)

from digest.registry import load_profile  # noqa: E402


def test_repo_profile_loads_with_topics():
    from pathlib import Path

    p = load_profile(Path(__file__).parent.parent / "profile.yaml")
    assert p.id == "tzuf"
    assert p.topics[0] == "AI agents" and p.topics[-1] == "Other"
    assert "AI Agents" in p.interests


def test_profile_topics_normalised(tmp_path):
    p = tmp_path / "profile.yaml"
    p.write_text("id: x\ninterests: stuff\ntopics: [other, ' A  b ', C]\n")
    assert load_profile(p).topics == ["A b", "C", "Other"]


@pytest.mark.parametrize("text", [
    "id: x\ninterests: stuff\n",  # no topics
    "id: x\ninterests: '  '\ntopics: [A]\n",  # blank interests
    "id: x\ninterests: s\ntopics: [A, a]\n",  # duplicate
    "id: x\ninterests: s\ntopics: [Other]\n",  # nothing but Other
    "id: x\ninterests: s\ntopics: [A, '']\n",
])
def test_profile_rejects_bad(tmp_path, text):
    p = tmp_path / "profile.yaml"
    p.write_text(text)
    with pytest.raises(ValueError):
        load_profile(p)


def _args(**kw):
    import argparse

    return argparse.Namespace(**{"no_enrich": False, "model": None, **kw})


def test_cli_enrich_options(monkeypatch, capsys):
    import digest.cli as cli
    from digest.topics import load_taxonomy

    prof = load_taxonomy()  # the real topics.yaml
    assert cli._enrich_options(_args(no_enrich=True), prof) is None

    # no key: clear warning, client None, run continues
    o = cli._enrich_options(_args(), prof)
    assert o.taxonomy is prof
    assert o.client is None and o.unavailable_reason == "ANTHROPIC_API_KEY is not set"
    assert "ANTHROPIC_API_KEY is not set" in capsys.readouterr().err

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.setattr(cli, "make_client", lambda: "CLIENT")
    o = cli._enrich_options(_args(), prof)
    assert (o.client, o.model, o.fallback_model) == ("CLIENT", "claude-haiku-5-5", "claude-sonnet-5-5")
    monkeypatch.setenv("DIGEST_MODEL", "claude-opus-5-5")
    assert cli._enrich_options(_args(), prof).model == "claude-opus-5-5"
    o = cli._enrich_options(_args(model="claude-sonnet-5-5"), prof)  # --model wins; same as fallback -> none
    assert o.model == "claude-sonnet-5-5" and o.fallback_model is None
    monkeypatch.setenv("DIGEST_FALLBACK_MODEL", "")
    assert cli._enrich_options(_args(), prof).fallback_model is None
    assert "sk-test-not-real" not in capsys.readouterr().err


def test_nested_fallback_mapping_accepted(tmp_path):
    p = _write(tmp_path, """
sources:
  - {id: a, name: A, type: rss, url: "http://a", fallback: {type: scraper, scraper: youtube_page, url: "http://b"}}
  - id: b
    name: B
    type: rss
""")
    a, b = load_registry(p)
    assert a.fallback == {"type": "scraper", "scraper": "youtube_page", "url": "http://b"}
    assert b.fallback is None


def test_bad_fallback_rejected(tmp_path):
    with pytest.raises(ValueError, match="fallback"):
        load_registry(_write(tmp_path, "sources:\n  - {id: a, name: A, type: rss, fallback: {url: x}}"))


def test_repo_sources_youtube_are_page_first_with_feed_fallback():
    from pathlib import Path

    by_id = {s.id: s for s in load_registry(Path(__file__).parent.parent / "sources.yaml")}
    for sid, handle, channel_id in [
        ("yt-sassoftware", "SASSoftware", "UCtOiaxdcY_6RsRUpBg_2LoQ"),
        ("yt-sasusers", "SASUsers", "UCWOfmTlbeesYiDJNflqsWQA"),
        ("yt-davidweik", "DavidWeik", "UCnWSs3FDzdvJF8G4HuiteAw"),
    ]:
        src = by_id[sid]
        assert (src.type, src.scraper, src.url) == (
            "scraper", "youtube_page", f"https://www.youtube.com/@{handle}/videos",
        )
        assert src.fallback == {
            "type": "rss", "url": f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}",
        }
