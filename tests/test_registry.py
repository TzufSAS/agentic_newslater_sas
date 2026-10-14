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


def test_cli_bad_profile_exits_2(tmp_path, capsys):
    p = tmp_path / "profile.yaml"
    p.write_text("name: no id\n")
    assert main(["run", "--dry-run", "--profile", str(p), "--db", str(tmp_path / "x.db")]) == 2
    assert "'id'" in capsys.readouterr().err
