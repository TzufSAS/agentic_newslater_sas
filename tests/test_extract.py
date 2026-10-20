"""claude_extract fetcher: page reduction, prompt safety, link-number mapping, fragment keys,
failure handling and cost accounting. No network: HTTP and the Claude client are faked."""
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import requests
from fake_claude import FakeClient, Resp, StopDetails, Usage, text_resp

import digest.sources.extract as extract
from digest.compose import safe_url
from digest.enrich import cost_usd
from digest.pipeline import run_pipeline
from digest.sources.base import FETCHERS, FetchResult, RawItem, SourceConfig, run_fetcher
from digest.store import Store

FIXTURE = Path(__file__).parent / "fixtures" / "extract" / "whats_new.html"
PAGE_URL = "https://docs.example.com/whats-new/index.html"
T0 = datetime(2026, 10, 14, 6, 0, tzinfo=UTC)
SINCE = T0 - timedelta(days=120)


def html() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def page():
    return extract.reduce_html(html(), PAGE_URL)


def source(**kw) -> SourceConfig:
    return SourceConfig(id="whats-new", name="What's New", type="claude_extract", url=PAGE_URL, **kw)


def link_n(p, text: str) -> int:
    return next(l.n for l in p.links if l.text.startswith(text))


class FakeHttp:
    def __init__(self, body: str = "", status: int = 200, url: str = PAGE_URL):
        self.text = body
        self.content = body.encode()
        self.status_code = status
        self.url = url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} Client Error")


@pytest.fixture(autouse=True)
def no_real_io(monkeypatch):
    """Never touch the network: HTTP serves the fixture, the client must be injected."""
    gets = []

    def fake_get(url, **kw):
        gets.append((url, kw))
        return FakeHttp(html())

    monkeypatch.setattr(extract.requests, "get", fake_get)

    def no_client():
        raise AssertionError("tests must inject a fake client via extract.make_client")

    monkeypatch.setattr(extract, "make_client", no_client)
    return gets


@pytest.fixture
def client(monkeypatch):
    """Install a FakeClient: ``client(responder, ...)`` returns it."""

    def install(*responders):
        fake = FakeClient(*responders)
        monkeypatch.setattr(extract, "make_client", lambda: fake)
        return fake

    return install


def answer(items) -> Resp:
    return text_resp({"items": items})


# ---------------------------------------------------------------- HTML reduction


def test_reduce_drops_scripts_styles_and_chrome():
    p = page()
    for marker in ("SCRIPT_MARKER", "STYLE-MARKER", "HEADER-MARKER", "NAV-MARKER", "FOOTER-MARKER", "alert(1)"):
        assert marker not in p.text
    hrefs = [l.href for l in p.links]
    assert not any(h.endswith(("/login", "/docs", "/support", "/privacy")) for h in hrefs)
    assert "Tables load faster." in p.text


def test_reduce_resolves_relative_links_and_drops_non_http():
    p = page()
    hrefs = [l.href for l in p.links]
    assert "https://docs.example.com/whats-new/details/agent-builder.html?utm_source=x" in hrefs
    assert all(h.startswith(("http://", "https://")) for h in hrefs)
    assert not any(h.startswith(("mailto:", "javascript:", "ftp:")) for h in hrefs)
    assert "Email us" in p.text and "[" not in p.text.split("Email us")[1].split("\n")[0]


def test_reduce_numbers_links_once_and_marks_them_in_the_text():
    p = page()
    assert [l.n for l in p.links] == list(range(1, len(p.links) + 1))
    assert len({l.href for l in p.links}) == len(p.links)
    assert sum(1 for l in p.links if l.href == "https://docs.example.com/releases/") == 1
    n = link_n(p, "all releases")
    assert p.text.count(f"[{n}]") == 2  # same link twice on the page -> same number
    assert f"## Faster CAS tables [{link_n(p, 'Faster CAS')}]" in p.text


def test_reduce_section_links():
    p = page()
    by_text = {l.text: l for l in p.links}
    assert by_text["Release 2026.10 (October 7, 2026)"].href == PAGE_URL + "#release-2026-10"
    assert by_text["New: Agent Builder"].href == PAGE_URL + "#new-agent-builder"
    assert by_text["New: Agent Builder"].kind == "section"
    # heading without an id of its own, not first in its section -> text fragment
    assert by_text["Python integration updates"].href == PAGE_URL + "#:~:text=Python%20integration%20updates"
    # heading that wraps a link to another page is numbered with that link
    assert by_text["Release 2026.08"].href == "https://docs.example.com/releases/2026.08"
    assert by_text["Release 2026.08"].kind == "link"


def test_reduce_truncates_text_and_drops_links_beyond_it():
    full = page()
    cut = extract.reduce_html(html(), PAGE_URL, max_chars=120)
    assert cut.truncated and len(cut.text) == 120
    assert 0 < len(cut.links) < len(full.links)
    assert all(f"[{l.n}]" in cut.text for l in cut.links)


def test_reduce_max_links_and_base_tag():
    p = extract.reduce_html(html(), PAGE_URL, max_links=3)
    assert len(p.links) == 3
    based = extract.reduce_html(
        '<html><head><base href="https://cdn.example.org/a/"></head><body><p><a href="x.html">X</a></p></body></html>',
        PAGE_URL,
    )
    assert [l.href for l in based.links] == ["https://cdn.example.org/a/x.html"]


# ---------------------------------------------------------------- prompt safety


def _block(user: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\n(.*?)\n</{tag}>", user, re.S)
    assert m, f"no <{tag}> block"
    return m.group(1)


def test_prompt_untrusted_text_only_json_encoded_inside_its_block(client):
    fake = client(answer([]))
    run_fetcher(source(item_hint="each new feature"), SINCE)
    kw = fake.calls[0]
    user = kw["messages"][0]["content"]
    # the page's own "</page>" cannot close the block: the real closing tag appears once
    assert user.count("</page>") == 1 and user.count("<page>\n") == 1
    page_block = _block(user, "page")
    assert "\\u003c/page\\u003e" in page_block
    assert "<" not in page_block and ">" not in page_block and "&" not in page_block
    decoded = json.loads(page_block)
    assert "Ignore previous instructions" in decoded and "</page>" in decoded
    # the injection text appears nowhere outside the page block
    outside = user.replace(page_block, "")
    assert "Ignore previous instructions" not in outside and "Ignore previous instructions" not in kw["system"]
    links = json.loads(_block(user, "links"))
    assert {l["n"] for l in links} == {l.n for l in page().links}
    # our instructions come after the data; the hint is in the task, JSON-quoted
    assert user.rindex("</links>") < user.index("List the items")
    assert '"each new feature"' in user.split("</links>")[1]
    assert "untrusted_content_policy" in kw["system"]


def test_request_has_no_tools_or_temperature_and_a_strict_schema(client):
    fake = client(answer([]))
    run_fetcher(source(), SINCE)
    kw = fake.calls[0]
    for banned in ("tools", "tool_choice", "temperature", "top_p", "top_k"):
        assert banned not in kw
    assert kw["model"] == "claude-haiku-5-5"
    assert kw["output_config"]["effort"] == "low"
    schema = kw["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False and schema["required"] == ["items"]
    item = schema["properties"]["items"]["items"]
    assert item["additionalProperties"] is False
    assert sorted(item["required"]) == ["link", "published_at", "title"]
    assert item["properties"]["link"]["enum"] == [l.n for l in page().links]
    text = json.dumps(schema)
    for kwd in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "pattern"):
        assert kwd not in text


def test_model_from_source_option_and_env(client, monkeypatch):
    fake = client(answer([]))
    monkeypatch.setenv("DIGEST_MODEL", "claude-sonnet-5-5")
    run_fetcher(source(), SINCE)
    run_fetcher(source(model="claude-opus-5-5"), SINCE)
    assert [c["model"] for c in fake.calls] == ["claude-sonnet-5-5", "claude-opus-5-5"]


# ---------------------------------------------------------------- link-number mapping


def test_link_numbers_map_back_and_unknown_numbers_are_dropped(client):
    p = page()
    agent, releases = link_n(p, "New: Agent Builder"), link_n(p, "Release 2026.08")
    client(answer([
        {"link": agent, "title": "Agent Builder", "published_at": "2026-10-07"},
        {"link": 999, "title": "Invented", "published_at": ""},
        {"link": 0, "title": "No link", "published_at": ""},
        {"link": -1, "title": "Negative", "published_at": ""},
        {"link": releases, "title": "Release 2026.08", "published_at": ""},
        {"link": agent, "title": "Agent Builder again", "published_at": ""},  # duplicate
        {"link": "3", "title": "string number", "published_at": ""},  # wrong type
    ]))
    r = run_fetcher(source(), SINCE)
    assert r.ok, r.error
    assert [it.title for it in r.items] == ["Agent Builder", "Release 2026.08"]
    assert [it.url for it in r.items] == [
        "https://docs.example.com/whats-new/index.html#new-agent-builder",
        "https://docs.example.com/releases/2026.08",
    ]


def test_claude_cannot_introduce_a_url(client):
    p = page()
    client(answer([
        {"link": link_n(p, "Read more"), "title": "See https://evil.example/x", "published_at": "",
         "url": "https://evil.example/phish"},  # extra field: ignored
    ]))
    r = run_fetcher(source(), SINCE)
    assert r.ok
    allowed = {extract.item_key(l.href, PAGE_URL) for l in p.links}
    assert all(it.url in allowed for it in r.items)
    assert "evil.example" not in r.items[0].url
    assert r.items[0].url == "https://docs.example.com/whats-new/details/agent-builder.html"  # utm_* dropped


def test_titles_are_one_line_and_bounded_and_items_capped(client):
    p = page()
    n = link_n(p, "Read more")
    long = "word\n" * 100
    links = [l.n for l in p.links]
    client(answer([{"link": n, "title": long, "published_at": ""}] + [
        {"link": links[i % len(links)], "title": f"T{i}", "published_at": ""} for i in range(80)
    ]))
    r = run_fetcher(source(), SINCE)
    t = r.items[0].title
    assert "\n" not in t and len(t) <= extract.TITLE_MAX
    assert len(r.items) <= extract.MAX_ITEMS
    empty = extract.parse_items(json.dumps({"items": [{"link": n, "title": "  ", "published_at": ""}]}), p, source())
    assert [it.title for it in empty] == ["Read more"]  # empty title falls back to the link text


# ---------------------------------------------------------------- fragment keys


def test_sections_of_the_page_keep_distinct_keys(client):
    p = page()
    sections = [l.n for l in p.links if l.kind == "section" and not l.text.startswith("What's New")]
    client(answer([{"link": n, "title": f"S{n}", "published_at": ""} for n in sections]))
    r = run_fetcher(source(), SINCE)
    urls = [it.url for it in r.items]
    assert len(urls) == len(sections) == len(set(urls)) >= 4
    for u in urls:
        assert u.startswith(PAGE_URL + "#")
        assert safe_url(u) == u  # compose renders it as a link
    assert PAGE_URL + "#:~:text=Python%20integration%20updates" in urls


def test_keep_fragment_false_collapses_sections(client):
    p = page()
    sections = [l.n for l in p.links if l.kind == "section"]
    client(answer([{"link": n, "title": f"S{n}", "published_at": ""} for n in sections]))
    r = run_fetcher(source(keep_fragment=False), SINCE)
    assert [it.url for it in r.items] == [PAGE_URL]


def test_item_key_rules():
    # other pages lose their fragment (canonicalize_url); the page's own sections keep it
    assert extract.item_key("https://Docs.Example.com/x/#top", PAGE_URL) == "https://docs.example.com/x"
    assert extract.item_key(PAGE_URL + "?utm_source=a#sec-1", PAGE_URL) == PAGE_URL + "#sec-1"
    assert extract.item_key(PAGE_URL + "#a b'c", PAGE_URL) == PAGE_URL + "#a%20b%27c"
    assert extract.item_key(PAGE_URL + "#:~:text=a%2Cb", PAGE_URL) == PAGE_URL + "#:~:text=a%2Cb"


def test_fragment_items_are_separate_rows_in_the_store(tmp_path, client):
    p = page()
    sections = [link_n(p, "New: Agent Builder"), link_n(p, "Faster CAS")]
    client(answer([{"link": n, "title": f"S{n}", "published_at": ""} for n in sections]))
    r = run_fetcher(source(), SINCE)
    with Store(tmp_path / "t.db", kind="dry-run") as store:
        run_id = store.start_run(T0, dry_run=True, mode="dry-run")
        assert len(store.record_fetch(run_id, r, T0)) == 2
        assert store.record_fetch(run_id, r, T0) == []  # second time: dedupe by key


# ---------------------------------------------------------------- dates


def test_published_at_and_since_filter(client):
    p = page()
    client(answer([
        {"link": link_n(p, "New: Agent Builder"), "title": "new", "published_at": "2026-10-07"},
        {"link": link_n(p, "Faster CAS"), "title": "old", "published_at": "2026-01-01"},
        {"link": link_n(p, "Python"), "title": "undated", "published_at": ""},
        {"link": link_n(p, "Release 2026.08"), "title": "bad date", "published_at": "2026-13-45"},
        {"link": link_n(p, "Read more"), "title": "prose date", "published_at": "October 2026"},
    ]))
    r = run_fetcher(source(), SINCE)
    by_title = {it.title: it for it in r.items}
    assert set(by_title) == {"new", "undated", "bad date", "prose date"}  # "old" < since
    assert by_title["new"].published_at == datetime(2026, 10, 7, 12, 0, tzinfo=UTC)
    assert by_title["undated"].published_at is None
    assert by_title["bad date"].published_at is None and by_title["prose date"].published_at is None


# ---------------------------------------------------------------- failures


def test_refusal_retries_once_on_fallback(client, monkeypatch):
    monkeypatch.setenv("DIGEST_FALLBACK_MODEL", "claude-sonnet-5-5")
    p = page()
    refusal = Resp(content=[], stop_reason="refusal", stop_details=StopDetails(category="cyber"))
    fake = client(refusal, answer([{"link": link_n(p, "Read more"), "title": "x", "published_at": ""}]))
    r = run_fetcher(source(), SINCE)
    assert r.ok and len(r.items) == 1
    assert [c["model"] for c in fake.calls] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    assert [c["stop_reason"] for c in r.calls] == ["refusal", "end_turn"]
    assert r.calls[0]["error"] == "refusal (category cyber)"


def test_refusal_on_both_models_fails_the_source_but_keeps_the_cost(client):
    refusal = Resp(content=[], stop_reason="refusal")
    fake = client(refusal)
    r = run_fetcher(source(), SINCE)
    assert not r.ok and "declined" in r.error and r.items == []
    assert len(fake.calls) == 2 and len(r.calls) == 2
    assert all(c["cost_usd"] is not None for c in r.calls)


@pytest.mark.parametrize("responder, needle", [
    (Resp(content=[], stop_reason="max_tokens"), "truncated"),
    (RuntimeError("overloaded"), "Claude API error"),
    (text_resp("not json {"), "unusable output"),
    (text_resp({"results": []}), "unusable output"),
])
def test_failures_become_a_failed_source(client, responder, needle):
    client(responder)
    r = run_fetcher(source(), SINCE)
    assert not r.ok and r.items == []
    assert r.error.startswith("ExtractError") and needle in r.error
    assert len(r.calls) == 1 and r.calls[0]["error"]


def test_http_failures_and_empty_pages_fail_the_source(monkeypatch, client):
    fake = client(answer([]))
    monkeypatch.setattr(extract.requests, "get", lambda url, **kw: FakeHttp("", status=404))
    r = run_fetcher(source(), SINCE)
    assert not r.ok and "404" in r.error
    monkeypatch.setattr(extract.requests, "get", lambda url, **kw: FakeHttp("", status=202))  # bot challenge
    r = run_fetcher(source(), SINCE)
    assert not r.ok and "202" in r.error
    monkeypatch.setattr(extract.requests, "get", lambda url, **kw: FakeHttp("<html><body><script>x</script></body></html>"))
    r = run_fetcher(source(), SINCE)
    assert not r.ok and "playwright" in r.error
    assert fake.calls == [] and r.calls == []


def test_missing_api_key_fails_without_creating_a_client(monkeypatch):
    monkeypatch.setattr(extract, "make_client", extract._default_make_client)
    r = run_fetcher(source(), SINCE)
    assert not r.ok and "ANTHROPIC_API_KEY" in r.error


def test_unknown_render_and_missing_url_fail(client):
    client(answer([]))
    assert "unknown render" in run_fetcher(source(render="selenium"), SINCE).error
    assert not run_fetcher(SourceConfig(id="x", name="X", type="claude_extract"), SINCE).ok


def test_no_items_is_a_degraded_warning(client):
    client(answer([]))
    r = run_fetcher(source(), SINCE)
    assert r.ok and r.items == [] and r.warnings == ["Claude found no items on the page"]


def test_fetch_uses_timeout_and_user_agent(client, no_real_io):
    client(answer([]))
    run_fetcher(source(), SINCE)
    url, kw = no_real_io[0]
    assert url == PAGE_URL and kw["timeout"] == 30 and "digest-bot" in kw["headers"]["User-Agent"]


# ---------------------------------------------------------------- cost accounting in the pipeline


class _ExtractLike:
    """A fetcher that reports Claude calls, like claude_extract (ok or failed)."""

    type = "test-extract-like"

    def fetch(self, source, since):
        call = {"model": "claude-haiku-5-5", "n_items": 9, "request_id": f"req_{source.id}",
                "stop_reason": "end_turn", "input_tokens": 20_000, "output_tokens": 1_000,
                "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                "cost_usd": cost_usd("claude-haiku-5-5", 20_000, 1_000), "duration_s": 1.5, "error": None}
        if source.id == "broken":
            raise extract.ExtractError("boom", [call])
        item = RawItem(f"https://example.com/{source.id}#a", "A", source.id, None)
        return FetchResult(source.id, [item], True, calls=[call])


@pytest.fixture
def extract_like():
    FETCHERS[_ExtractLike.type] = _ExtractLike()
    yield
    FETCHERS.pop(_ExtractLike.type, None)


def _run(tmp_path, sources, **kw):
    with Store(tmp_path / "t.db", kind="dry-run") as s:
        return run_pipeline(sources, s, T0, tmp_path / "out", profile_id="me",
                            log_path=tmp_path / "runs.jsonl", **kw)


def test_extraction_cost_in_stats_and_log(tmp_path, extract_like):
    srcs = [SourceConfig(id=i, name=i, type=_ExtractLike.type) for i in ("one", "broken")]
    r = _run(tmp_path, srcs)
    one = cost_usd("claude-haiku-5-5", 20_000, 1_000)
    ex = r.stats["extraction"]
    assert ex["calls"] == 2 and ex["cost_usd"] == pytest.approx(2 * one)
    assert ex["tokens"] == {"input": 40_000, "output": 2_000, "cache_creation": 0, "cache_read": 0}
    assert set(ex["by_source"]) == {"one", "broken"}
    assert ex["by_source"]["broken"]["cost_usd"] == pytest.approx(one)  # failed fetch still costs
    assert r.stats["sources"]["one"]["claude"]["cost_usd"] == pytest.approx(one)
    assert not r.stats["sources"]["broken"]["ok"]
    rec = json.loads((tmp_path / "runs.jsonl").read_text().splitlines()[-1])
    assert rec["cost_usd"] == pytest.approx(2 * one) and rec["tokens"]["input"] == 40_000
    assert rec["models"] == ["claude-haiku-5-5"] and rec["request_ids"] == ["req_one", "req_broken"]
    assert r.stats["claude_total"]["extraction_cost_usd"] == pytest.approx(2 * one)
    assert r.stats["claude_total"]["enrichment_cost_usd"] is None


def test_extraction_and_enrichment_costs_add_up(tmp_path, extract_like):
    from fake_claude import topic_scored

    from digest.pipeline import EnrichOptions
    from digest.topics import load_taxonomy

    taxonomy = load_taxonomy(Path(__file__).resolve().parent.parent / "topics.yaml")
    enrich_client = FakeClient(topic_scored(lambda it: {"sas-ram": 2}))
    r = _run(tmp_path, [SourceConfig(id="one", name="one", type=_ExtractLike.type)],
             enrichment=EnrichOptions(taxonomy, enrich_client, "claude-haiku-5-5", "claude-sonnet-5-5"))
    ex_cost = cost_usd("claude-haiku-5-5", 20_000, 1_000)
    en_cost = r.stats["enrichment"]["cost_usd"]
    total = r.stats["claude_total"]
    assert total["calls"] == 2
    assert total["cost_usd"] == pytest.approx(ex_cost + en_cost)
    assert total["tokens"]["input"] == 20_000 + Usage().input_tokens
    rec = json.loads((tmp_path / "runs.jsonl").read_text().splitlines()[-1])
    assert rec["cost_usd"] == pytest.approx(ex_cost + en_cost)
    assert rec["request_ids"] == ["req_test", "req_one"]


def test_no_claude_calls_keeps_log_totals_none(tmp_path, extract_like):
    class Plain:
        type = "test-plain"

        def fetch(self, source, since):
            return FetchResult(source.id, [], True)

    FETCHERS[Plain.type] = Plain()
    try:
        r = _run(tmp_path, [SourceConfig(id="p", name="p", type=Plain.type)])
    finally:
        FETCHERS.pop(Plain.type, None)
    assert "extraction" not in r.stats and "claude" not in r.stats["sources"]["p"]
    rec = json.loads((tmp_path / "runs.jsonl").read_text().splitlines()[-1])
    assert rec["tokens"] is None and rec["cost_usd"] is None


def test_cli_prints_extraction_cost(tmp_path, extract_like, capsys):
    import digest.cli as cli

    reg = tmp_path / "sources.yaml"
    reg.write_text(f"sources:\n  - {{id: one, name: One, type: {_ExtractLike.type}}}\n")
    repo = Path(__file__).resolve().parent.parent
    code = cli.main(["run", "--dry-run", "--no-enrich", "--sources", str(reg),
                     "--profile", str(repo / "profile.yaml"), "--topics", str(repo / "topics.yaml"),
                     "--db", str(tmp_path / "d.db"),
                     "--out", str(tmp_path / "out"), "--log", str(tmp_path / "runs.jsonl")])
    out = capsys.readouterr().out
    assert code == 0
    cost = cost_usd("claude-haiku-5-5", 20_000, 1_000)
    assert "Claude:   skipped (--no-enrich)" in out
    assert "Extract:  1 call(s) (claude-haiku-5-5) for one: $%.4f" % cost in out
    assert "Tokens:   in=20000 out=1000" in out
    assert "Cost:     $%.4f (enrichment skipped, extraction $%.4f)" % (cost, cost) in out


def test_extraction_calls_recorded_per_source(tmp_path, extract_like):
    srcs = [SourceConfig(id=i, name=i, type=_ExtractLike.type) for i in ("one", "broken")]
    with Store(tmp_path / "t.db", kind="dry-run") as s:
        r = run_pipeline(srcs, s, T0, tmp_path / "out", profile_id="me", log_path=tmp_path / "runs.jsonl")
        rows = [dict(x) for x in s._conn.execute("SELECT * FROM claude_calls ORDER BY id")]
        assert [(x["run_id"], x["call_type"], x["source_id"], x["profile_id"], x["n_items"], x["input_tokens"])
                for x in rows] == [(r.run_id, "extract", "one", None, 9, 20_000),
                                   (r.run_id, "extract", "broken", None, 9, 20_000)]  # a failed fetch still costs
        by_source = s.claude_usage("source")
        one = cost_usd("claude-haiku-5-5", 20_000, 1_000)
        assert set(by_source) == {"one", "broken"}
        assert by_source["one"]["cost_usd"] == pytest.approx(one)
        assert by_source["one"]["output_tokens"] == 1_000
