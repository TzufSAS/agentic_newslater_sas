from __future__ import annotations

import re
from datetime import date, datetime, timezone

from digest.compose import render, safe_url, subject
from digest.models import Digest, DigestItem, SourceAlert

RUN = date(2026, 10, 14)  # a Wednesday


def dt(day: int, hour: int = 8) -> datetime:
    return datetime(2026, 10, day, hour, 0, tzinfo=timezone.utc)


def item(title, *, src="Src", day=13, url=None, **kw) -> DigestItem:
    return DigestItem(
        title=title,
        url=url or f"https://example.com/{title.replace(' ', '-')}",
        source_id=src.lower(),
        source_name=src,
        published_at=dt(day) if day else None,
        **kw,
    )


def digest(items, alerts=(), enriched=False, checked=7) -> Digest:
    return Digest(RUN, list(items), list(alerts), checked, enriched)


def pos(s: str, needle: str) -> int:
    i = s.find(needle)
    assert i >= 0, f"{needle!r} not found"
    return i


# ---------------------------------------------------------------- M2 state

def test_m2_grouped_by_source_newest_first():
    d = digest([
        item("Old B", src="Beta", day=10),
        item("New A", src="Alpha", day=13, author="Ann"),
        item("Old A", src="Alpha", day=11),
        item("New B", src="Beta", day=12),
        item("Undated A", src="Alpha", day=0),
    ])
    html, text = render(d)
    for out in (html, text):
        assert "top picks" not in out.lower()
        # sources alphabetical (the text version upper-cases headings)
        assert pos(out.lower(), "alpha") < pos(out.lower(), "beta")
        # newest first within a source
        assert pos(out, "New A") < pos(out, "Old A") < pos(out, "Undated A") < pos(out, "New B")
        assert pos(out, "New B") < pos(out, "Old B")
    assert "13 Oct" in html and "by Ann" in html
    assert "Why it matters" not in html
    assert "Not summarized by Claude" in html
    assert "Not summarized by Claude" in text
    assert "7 sources checked" in html


def test_dates_use_jerusalem_timezone():
    # 22:30 UTC on the 13th is already the 14th in Asia/Jerusalem (UTC+3 in Oct)
    it = DigestItem("Late", "https://e.com/x", "s", "S",
                    datetime(2026, 10, 13, 22, 30, tzinfo=timezone.utc))
    html, _ = render(digest([it]))
    assert "14 Oct" in html and "13 Oct" not in html


# ---------------------------------------------------------------- scored state

def scored_digest():
    return digest([
        item("Skip me", score=0, topic="Viya", reason="meh", day=13),
        item("Pick old", score=3, topic="Viya", reason="Big deal", description="Desc old", day=11),
        item("Pick new", score=3, topic="Viya", reason="Huge deal", description="Desc new", day=13),
        item("Viya one", score=2, topic="Viya", reason="Reason v1", day=12),
        item("Viya two", score=1, topic="Viya", day=12),
        item("AI one", score=2, topic="AI", reason="Reason a1", day=12),
        item("AI two", score=1, topic="AI", day=11),
        item("AI three", score=2, topic="AI", day=10),
        item("Lone", score=1, topic=None, day=12),
        item("Zeta one", score=1, topic="Zeta", day=12),
    ], enriched=True)


def test_scored_top_picks_first_and_score_zero_omitted():
    html, text = render(scored_digest())
    for out in (html, text):
        assert "Skip me" not in out
        assert "meh" not in out
        assert "top picks" in out.lower()
        assert pos(out.lower(), "top picks") < pos(out, "Pick new")
        assert pos(out, "Pick new") < pos(out, "Pick old")
        # top picks come before any other topic group item
        assert pos(out, "Pick old") < pos(out, "AI one")
        # score-3 items are not repeated in topic groups
        assert out.count("Pick new") == 1 or out.count(">Pick new<") == 1
    assert "Descriptions written by Claude" in html
    assert "Descriptions written by Claude" in text


def test_scored_topic_grouping_order_and_reason():
    html, _ = render(scored_digest())
    # groups by best score, then size, then name: AI(max 2, 3 items), Viya(max 2, 2 items),
    # Zeta(max 1); "Other" is always last
    order = [pos(html, ">AI<"), pos(html, ">Viya<"), pos(html, ">Zeta<"), pos(html, ">Other<")]
    assert order == sorted(order)
    # within a group: higher score first
    assert pos(html, "AI one") < pos(html, "AI three") < pos(html, "AI two")
    assert "Reason v1" in html and "Reason a1" in html
    assert "Why it matters:" in html
    assert "Desc new" in html


def test_other_group_is_last_even_when_largest_and_best():
    d = digest([
        item("Other a", score=2, topic="Other", day=12),
        item("Other b", score=2, topic="Other", day=11),
        item("Other c", score=2, topic="Other", day=10),
        item("Agents one", score=1, topic="AI agents", day=12),
        item("Unsum", day=12),  # unscored
    ], enriched=True)
    html, text = render(d)
    for out in (html, text):
        assert pos(out, "Agents one") < pos(out, "Other a")
        # "Not yet summarized" stays after Other
        assert pos(out, "Other c") < pos(out, "Unsum")


def test_group_with_higher_top_score_beats_bigger_group():
    d = digest([
        item("Big one", score=1, topic="Big", day=12),
        item("Big two", score=1, topic="Big", day=12),
        item("Big three", score=1, topic="Big", day=12),
        item("Small hit", score=2, topic="Small", day=12),
        item("Tie a", score=1, topic="Alpha", day=12),
        item("Tie b", score=1, topic="Alpha", day=12),
    ], enriched=True)
    html, _ = render(d)
    # Small (max 2) first; then equal max-score 1: bigger Big(3) before Alpha(2)
    assert pos(html, ">Small<") < pos(html, ">Big<") < pos(html, ">Alpha<")


# ---------------------------------------------------------------- nothing new / subject

def test_subject_variants():
    assert subject(digest([item("a"), item("b")])) == "SAS digest · Wed 14 Oct · 2 new"
    assert subject(digest([])) == "SAS digest · Wed 14 Oct · nothing new"
    a = SourceAlert("x", "X", "failed", "HTTPError: 503")
    assert subject(digest([item("a")], [a])) == "SAS digest · Wed 14 Oct · 1 new · ⚠ 1 source issue"
    b = SourceAlert("y", "Y", "silent", "no new items for 16 days")
    assert subject(digest([], [a, b])).endswith("nothing new · ⚠ 2 source issues")
    # score-0 items do not count as new
    assert subject(digest([item("a", score=0), item("b", score=2)])) == "SAS digest · Wed 14 Oct · 1 new"


def test_nothing_new_without_alerts():
    html, text = render(digest([], checked=12))
    for out in (html, text):
        assert "Nothing new today" in out
        assert "12 sources checked" in out
        assert "source issue" not in out.lower()
    assert "0 items" in html


def test_nothing_new_with_alerts_failed_vs_silent():
    alerts = [
        SourceAlert("f", "Flaky Blog", "failed", "HTTPError: 503"),
        SourceAlert("s", "Quiet Blog", "silent", "no new items for 16 days"),
    ]
    html, text = render(digest([], alerts, checked=5))
    for out in (html, text):
        assert "Nothing new today" in out
        assert "Could not fetch Flaky Blog" in out
        assert "HTTPError: 503" in out
        assert "Quiet Blog has gone quiet" in out
        assert "no new items for 16 days" in out
        assert "5 sources checked" in out
    assert "2 source issues" in html
    # alerts sit above the body
    assert pos(html, "Flaky Blog") < pos(html, "Nothing new today.")


def test_degraded_alert_wording():
    alerts = [
        SourceAlert("b", "SAS Blogs", "degraded", "3 of 40 requests failed: https://blogs.sas.com/x"),
        SourceAlert("f", "Flaky Blog", "failed", "HTTPError: 503"),
    ]
    html, text = render(digest([item("a")], alerts))
    flat_text = " ".join(text.split())  # the text version wraps long alert lines
    assert "* SAS Blogs partly failed: 3 of 40 requests failed: https://blogs.sas.com/x" in flat_text
    assert "SAS Blogs partly failed</strong>: 3 of 40 requests failed" in html
    for out in (html, text):
        assert "Could not fetch Flaky Blog" in out
    # same alert box as the others, without the failed/silent suffixes
    assert "2 source issues" in html and "2 SOURCE ISSUES" in text
    assert html.count("(fetch failed)") == 1 and "(no recent items)" not in html
    assert subject(digest([item("a")], alerts)).endswith("⚠ 2 source issues")


def test_all_items_score_zero_is_nothing_new():
    html, _ = render(digest([item("Meh", score=0)], enriched=True))
    assert "Nothing new today" in html and "Meh" not in html


# ---------------------------------------------------------------- security

def test_html_escaping_of_titles_and_text_fields():
    evil = '<script>alert(1)</script>'
    evil2 = '" onmouseover="alert(2)'
    d = digest(
        [
            item(evil, url="https://e.com/a", author="<img src=x onerror=alert(3)>",
                 description="<b>bold</b>", reason="<i>why</i>", topic="<u>t</u>", score=2),
            item(evil2, url="https://e.com/b", score=2, topic="<u>t</u>"),
        ],
        [SourceAlert("x", "<svg onload=alert(4)>", "failed", "<script>boom</script>")],
        enriched=True,
    )
    html, _ = render(d)
    assert "<script" not in html
    assert "<img" not in html and "<svg" not in html
    assert "<b>" not in html and "<i>" not in html and "<u>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    # the quote is escaped, so it cannot break out of any attribute
    assert '" onmouseover=' not in html
    assert "&#34; onmouseover=" in html
    assert "onerror=alert(3)>" not in html


def test_html_has_no_script_or_external_assets():
    html, _ = render(scored_digest())
    assert "<script" not in html.lower()
    assert "<link" not in html.lower()
    assert "<style" not in html.lower()
    assert not re.search(r"(src|href)=\"(?!https?://example\.com/)", html)


def test_unsafe_urls_are_not_linked():
    bad = [
        "javascript:alert(1)",
        "  JaVaScRiPt:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:x",
        "//evil.example/x",
        "https://",
        "ftp://example.com/f",
        "https://e.com/a b",
        "https://e.com/\"onclick=x",
        "",
    ]
    for u in bad:
        assert safe_url(u) is None, u
    d = digest([item("Sneaky", url="javascript:alert(1)"), item("Fine", url="https://ok.example/x")])
    html, text = render(d)
    assert "javascript:" not in html.lower()
    assert "javascript:" not in text.lower()
    assert "Sneaky" in html  # title still shown, as plain text
    assert 'href="https://ok.example/x"' in html
    assert html.count("href=") == 1


def test_text_cannot_be_injected_with_newlines():
    d = digest([item("Line1\nhttps://evil.example/phish\nLine3", url="https://ok.example/x")])
    _, text = render(d)
    lines = text.splitlines()
    assert "https://evil.example/phish" not in lines
    assert "https://ok.example/x" in lines


# ---------------------------------------------------------------- text version

def test_text_contains_every_url_on_its_own_line_and_wraps():
    long_title = "A very long title " * 12
    d = digest([
        item("One", src="Alpha", url="https://example.com/one?a=1&b=2"),
        item(long_title, src="Beta", url="https://example.com/" + "x" * 90),
        item("Three", src="Beta", score=None, url="http://example.com/three"),
    ])
    _, text = render(d)
    lines = text.splitlines()
    for it in d.items:
        assert it.url in lines
    assert "&amp;" not in text  # no HTML escaping in plain text
    for ln in lines:
        assert len(ln) <= 72 or ln.startswith("http")


def test_text_scored_has_reason_and_description():
    _, text = render(scored_digest())
    assert "Why it matters: Huge deal" in text
    assert "Desc new" in text


# ---------------------------------------------------------------- sample output

def test_write_sample_html(tmp_path):
    items = [
        item("Viya 2026.10 release notes", src="SAS Communities", day=13, author="SAS Docs"),
        item("Deploying CAS on Kubernetes", src="SAS Blogs", day=13, author="J. Doe"),
        item("Intro to SAS Studio flows", src="SAS Blogs", day=12),
        item("What's new in Model Manager", src="SAS Blogs", day=11, author="A. Smith"),
        item("Fixing a PROC SQL edge case", src="SAS Communities", day=10),
    ]
    alert = SourceAlert("x", "Flaky Blog", "failed", "HTTPError: 503")
    html, text = render(digest(items, [alert]))
    out = tmp_path / "out" / "sample_digest.html"
    out.parent.mkdir()
    out.write_text(html, encoding="utf-8")
    assert out.read_text(encoding="utf-8") == html
    assert "Flaky Blog" in html and "Flaky Blog" in text
