import pytest

from digest.registry import load_registry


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
