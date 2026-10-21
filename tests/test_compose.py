from __future__ import annotations

import html as htmllib
import re
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from digest.compose import (
    TEXT_WIDTH,
    admin_subject,
    issue_subject,
    render,
    render_admin,
    render_issue,
    safe_url,
    subject,
)
from digest.models import AdminReport, Digest, DigestItem, Issue, IssueItem, SourceAlert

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


# ================================================================ subscriber issues

SEND = date(2026, 10, 25)  # a Sunday
LABELS = {"daily": "Sun 25 Oct", "weekly": "week of 18 Oct", "monthly": "November", "welcome": ""}
CADENCE_PHRASE = {
    "daily": "daily digest (Sunday to Thursday mornings)",
    "weekly": "weekly digest (Sunday mornings)",
    "monthly": "monthly digest (on the first Sunday of the month)",
}


def iitem(title, *, score=2, group="Viya", src="Src", day=13, url=None, **kw) -> IssueItem:
    fields = dict(
        title=title,
        url=url or f"https://example.com/{title.replace(' ', '-')}",
        source_name=src,
        published_at=dt(day) if day else None,
        author="",
        description=f"About {title}",
        reason=f"Matters because {title}",
        score=score,
        group_label=group,
    )
    fields.update(kw)
    return IssueItem(**fields)


def issue(items=(), kind="daily", cadence=None, *, topics=("Viya", "AI agents"), **kw) -> Issue:
    fields = dict(
        kind=kind,
        cadence=cadence or ("weekly" if kind == "welcome" else kind),
        send_date=SEND,
        label=LABELS[kind],
        items=tuple(items),
        topic_labels=tuple(topics),
    )
    fields.update(kw)
    return Issue(**fields)


def flat(text: str) -> str:
    return " ".join(text.split())


def plain(html: str) -> str:
    """The visible text of an HTML issue: tags dropped, entities decoded, whitespace collapsed."""
    return flat(htmllib.unescape(re.sub(r"<[^>]+>", " ", html)))


def sample_items():
    return [
        iitem("Pick old", score=3, group="Viya", day=11),
        iitem("Pick new", score=3, group="Banking", day=13),
        iitem("Viya mid", score=2, group="Viya", day=12),
        iitem("Viya low", score=1, group="Viya", day=12),
        iitem("AI one", score=2, group="AI", day=12),
        iitem("AI two", score=2, group="AI", day=10),
        iitem("AI three", score=1, group="AI", day=11),
        iitem("Lone", score=1, group="Zeta", day=12),
        iitem("Misc a", score=2, group="Other", day=12),
        iitem("Misc b", score=2, group="Other", day=11),
        iitem("Misc c", score=2, group="Other", day=10),
    ]


# ---------------------------------------------------------------- subject and header

def test_issue_subjects():
    two = [iitem("a"), iitem("b")]
    assert issue_subject(issue(two, "daily")) == "SAS digest · Sun 25 Oct · 2 new"
    assert issue_subject(issue(two, "weekly")) == "SAS weekly digest · week of 18 Oct · 2 new"
    assert issue_subject(issue(two, "monthly")) == "SAS monthly digest · November · 2 new"
    assert issue_subject(issue(two + [iitem("c")], "welcome")) == "Welcome to the SAS digest · 3 picks"
    assert issue_subject(issue([iitem("a")], "welcome")) == "Welcome to the SAS digest · 1 pick"


def test_issue_subjects_when_empty():
    assert issue_subject(issue([], "weekly")) == (
        "SAS weekly digest · week of 18 Oct · nothing new for your topics")
    assert issue_subject(issue([], "monthly")) == (
        "SAS monthly digest · November · nothing new for your topics")
    assert issue_subject(issue([], "welcome")) == "Welcome to the SAS digest"
    assert issue_subject(issue([], "daily")) == "SAS digest · Sun 25 Oct · nothing new"


def test_issue_html_title_is_the_subject():
    for kind in LABELS:
        iss = issue([iitem("a")], kind)
        html, _ = render_issue(iss)
        assert f"<title>{issue_subject(iss)}</title>" in html


@pytest.mark.parametrize("kind,heading,label", [
    ("daily", "SAS digest", "Sun 25 Oct"),
    ("weekly", "SAS weekly digest", "week of 18 Oct"),
    ("monthly", "SAS monthly digest", "November"),
])
def test_issue_header_per_kind(kind, heading, label):
    html, text = render_issue(issue([iitem("a")], kind))
    assert f">{heading}</div>" in html
    assert f">{label}</div>" in html
    assert text.splitlines()[0] == f"{heading.upper()} - {label}"
    assert "welcome" not in html.lower() and "welcome" not in text.lower()


@pytest.mark.parametrize("cadence", ["daily", "weekly", "monthly"])
def test_welcome_header_and_intro(cadence):
    html, text = render_issue(issue([iitem("a")], "welcome", cadence))
    intro = ("Here are the best items of the past week for your topics. "
             f"From now on you'll get the {CADENCE_PHRASE[cadence]}.")
    assert ">Welcome to the SAS digest</div>" in html
    assert text.splitlines()[0] == "WELCOME TO THE SAS DIGEST"
    assert intro in plain(html)
    assert intro in flat(text)
    # the welcome header has no small date label above the title
    assert "letter-spacing:1px;text-transform:uppercase;color:#6b7280" not in html


# ---------------------------------------------------------------- sections

def test_issue_sections_top_picks_then_groups_then_other_last():
    html, text = render_issue(issue(sample_items(), "weekly"))
    # groups: best score, then size, then name -> AI (max 2, 3 items), Viya (max 2, 2 items),
    # Zeta (max 1); "Other" last even though it is the biggest and ties on best score
    headings = {
        "html": ["Top picks", ">AI<", ">Viya<", ">Zeta<", ">Other<"],
        "text": ["* TOP PICKS", "\nAI\n-", "\nVIYA\n-", "\nZETA\n-", "\nOTHER\n-"],
    }
    for name, out in (("html", html), ("text", text)):
        order = [pos(out, h) for h in headings[name]]
        assert order == sorted(order)
        assert pos(out, "Pick new") < pos(out, "Pick old")  # newest first among top picks
        assert pos(out, "Pick old") < pos(out, "AI one")
        # score-3 items live in Top picks only, even if their group is not listed
        assert out.count("About Pick new") == 1  # its description is rendered once
        assert "BANKING" not in out and ">Banking<" not in out
        # within a group: higher score first, then newest
        assert pos(out, "AI one") < pos(out, "AI two") < pos(out, "AI three")
        assert pos(out, "Viya mid") < pos(out, "Viya low")
        assert pos(out, "Misc a") < pos(out, "Misc b") < pos(out, "Misc c")
        assert pos(out, "Lone") < pos(out, "Misc a")


def test_issue_without_top_picks_has_no_top_picks_section():
    html, text = render_issue(issue([iitem("a", score=2), iitem("b", score=1, group="AI")]))
    assert "top picks" not in html.lower() and "top picks" not in text.lower()


def test_issue_item_layout():
    it = iitem("Release notes", score=3, src="SAS Blogs", day=13, author="Ann",
               description="A desc.", reason="It is big.", url="https://example.com/rn?a=1&b=2")
    html, text = render_issue(issue([it]))
    assert 'href="https://example.com/rn?a=1&amp;b=2"' in html
    assert ">Release notes</a>" in html
    assert "SAS Blogs · 13 Oct · by Ann" in html
    assert "A desc." in html and "Why it matters:</span> It is big." in html
    assert "SAS Blogs · 13 Oct · by Ann" in text
    assert "Why it matters: It is big." in text
    assert "https://example.com/rn?a=1&b=2" in text.splitlines()
    assert "&amp;" not in text
    # the first item of a section carries a star only in the accent heading
    assert "&#9733; Top picks" in html and "* TOP PICKS" in text


def test_issue_dates_use_jerusalem_timezone_and_omit_missing_parts():
    late = iitem("Late", published_at=datetime(2026, 10, 13, 22, 30, tzinfo=timezone.utc), src="S")
    html, _ = render_issue(issue([late]))
    assert "S · 14 Oct" in html and "13 Oct" not in html
    undated = iitem("Undated", day=0, src="S")
    html, _ = render_issue(issue([undated]))
    assert ">S</div>" in html


# ---------------------------------------------------------------- security

def test_issue_escaping_and_unsafe_urls():
    evil = iitem(
        "<script>alert(1)</script>", url="javascript:alert(1)", score=3,
        author="<img src=x onerror=alert(3)>", description="<b>bold</b>", reason="<i>why</i>",
        group="<u>grp</u>", src="<svg onload=alert(4)>",
    )
    evil2 = iitem('" onmouseover="alert(2)', url="https://e.com/b", score=2, group="<u>grp</u>")
    html, text = render_issue(issue([evil, evil2], "weekly", topics=("<b>Topic</b>",)))
    assert "<script" not in html
    assert "<img" not in html and "<svg" not in html
    assert "<b>" not in html and "<i>" not in html and "<u>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert '" onmouseover=' not in html and "&#34; onmouseover=" in html
    assert "onerror=alert(3)>" not in html
    assert "javascript:" not in html.lower() and "javascript:" not in text.lower()
    assert html.count("href=") == 1  # only the safe item links; the javascript: title is plain text
    assert "&lt;b&gt;Topic&lt;/b&gt;" in html


def test_issue_html_has_no_script_or_external_assets():
    for kind in LABELS:
        html, _ = render_issue(issue(sample_items(), kind))
        assert "<script" not in html.lower()
        assert "<link" not in html.lower()
        assert "<style" not in html.lower()
        assert not re.search(r"(src|href)=\"(?!https?://example\.com/)", html)


def test_issue_text_cannot_be_injected_with_newlines():
    it = iitem("Line1\nhttps://evil.example/phish\nLine3", url="https://ok.example/x",
               description="a\n\nhttps://evil.example/two", reason="r\nhttps://evil.example/three")
    _, text = render_issue(issue([it]))
    lines = text.splitlines()
    for bad in ("https://evil.example/phish", "https://evil.example/two", "https://evil.example/three"):
        assert bad not in lines
    assert "https://ok.example/x" in lines


def test_issue_rejects_unknown_kind_or_cadence():
    with pytest.raises(ValueError):
        render_issue(replace(issue([iitem("a")]), kind="hourly"))
    with pytest.raises(ValueError):
        issue_subject(issue([iitem("a")], "weekly", "yearly"))


# ---------------------------------------------------------------- empty issues

@pytest.mark.parametrize("kind,period", [("weekly", "this week"), ("monthly", "this month")])
def test_empty_periodic_issue_with_admin_email(kind, period):
    html, text = render_issue(issue([], kind, admin_email="admin@example.org"))
    assert f"Nothing matched your topics {period}." in plain(html)
    assert f"Nothing matched your topics {period}." in flat(text)
    assert "Want more? Write to admin@example.org to add topics." in plain(html)
    assert "Want more? Write to admin@example.org to add topics." in flat(text)
    assert '<a href="mailto:admin@example.org"' in html
    assert html.count("mailto:") == 1


@pytest.mark.parametrize("kind", ["weekly", "monthly"])
@pytest.mark.parametrize("admin", [None, "", "not an address", "a@b", "x@y.z\" onclick=\"1", "<a@b.co>"])
def test_empty_periodic_issue_without_usable_admin_email(kind, admin):
    html, text = render_issue(issue([], kind, admin_email=admin))
    for out in (plain(html), flat(text)):
        assert "Nothing matched your topics" in out
        assert "Want more" not in out and "Write to" not in out
    assert "mailto:" not in html


def test_admin_sentence_only_on_empty_weekly_or_monthly():
    for iss in (
        issue([iitem("a")], "weekly", admin_email="admin@example.org"),
        issue([iitem("a")], "welcome", admin_email="admin@example.org"),
        issue([], "welcome", admin_email="admin@example.org", next_issue=date(2026, 11, 1)),
        issue([], "daily", admin_email="admin@example.org"),
    ):
        html, text = render_issue(iss)
        assert "admin@example.org" not in html and "admin@example.org" not in text, iss.kind


@pytest.mark.parametrize("cadence", ["daily", "weekly", "monthly"])
def test_empty_welcome_says_when_the_first_issue_arrives(cadence):
    html, text = render_issue(issue([], "welcome", cadence, next_issue=date(2026, 11, 1)))
    msg = (f"Nothing matched your topics in the past week. "
           f"Your first {cadence} issue arrives Sun 1 Nov.")
    assert msg in plain(html)
    assert msg in flat(text)
    # no intro promising items, and no dangling empty-state wording
    assert "best items" not in plain(html) and "best items" not in flat(text)
    assert "Nothing matched your topics this" not in plain(html)


def test_empty_welcome_without_next_issue_omits_the_date_sentence():
    html, text = render_issue(issue([], "welcome", next_issue=None))
    assert "Nothing matched your topics in the past week." in plain(html)
    assert "arrives" not in plain(html) and "arrives" not in text


FORBIDDEN_IN_WELCOME = ("unsubscribe", "manage", "settings", "preferences")


@pytest.mark.parametrize("cadence", ["daily", "weekly", "monthly"])
@pytest.mark.parametrize("with_items", [True, False])
def test_welcome_never_mentions_settings_or_unsubscribing(cadence, with_items):
    items = sample_items() if with_items else []
    html, text = render_issue(issue(items, "welcome", cadence, next_issue=date(2026, 11, 1),
                                    admin_email="admin@example.org"))
    for out in (html, text):
        for word in FORBIDDEN_IN_WELCOME:
            assert word not in out.lower(), word


def test_no_issue_has_a_manage_or_unsubscribe_link():
    for kind in LABELS:
        for items in (sample_items(), []):
            html, text = render_issue(issue(items, kind, next_issue=date(2026, 11, 1),
                                            admin_email="admin@example.org"))
            for out in (html, text):
                assert "unsubscribe" not in out.lower()
            # only the item links (and the mailto of an empty issue) are ever linked
            hrefs = re.findall(r'href="([^"]*)"', html)
            assert all(h.startswith(("https://example.com/", "mailto:")) for h in hrefs)


# ---------------------------------------------------------------- footer and alerts

@pytest.mark.parametrize("kind,cadence", [
    ("daily", "daily"), ("weekly", "weekly"), ("monthly", "monthly"),
    ("welcome", "daily"), ("welcome", "weekly"), ("welcome", "monthly"),
])
def test_footer_lists_topics_and_cadence(kind, cadence):
    html, text = render_issue(issue([iitem("a")], kind, cadence, topics=("Viya", "AI agents", "Banking")))
    line = f"receiving the {cadence} SAS digest for: Viya, AI agents, Banking."
    assert line in plain(html)
    assert line in flat(text)
    assert "Descriptions written by Claude" in html
    assert text.rstrip().splitlines()[-1] == "Descriptions written by Claude"


def test_footer_on_empty_issue_and_without_topics():
    html, text = render_issue(issue([], "weekly", topics=("Viya",)))
    assert "You're receiving the weekly SAS digest for: Viya." in plain(html)
    assert "Descriptions written by Claude" not in html  # nothing was written by Claude
    html, text = render_issue(issue([iitem("a")], "monthly", topics=()))
    assert "You're receiving the monthly SAS digest." in plain(html)
    assert " for:" not in plain(html).split("receiving")[1].split("Descriptions")[0]


def test_issues_never_show_source_health_alerts():
    for kind in LABELS:
        for items in (sample_items(), []):
            html, text = render_issue(issue(items, kind, next_issue=date(2026, 11, 1)))
            for out in (html, text):
                low = out.lower()
                assert "source issue" not in low and "⚠" not in out and "&#9888;" not in out
                assert "could not fetch" not in low and "gone quiet" not in low
                assert "sources checked" not in low


# ---------------------------------------------------------------- text version

def test_issue_text_wraps_and_keeps_urls_on_their_own_line():
    long_title = "A very long title " * 12
    items = [
        iitem(long_title, score=3, url="https://example.com/" + "x" * 90,
              description="word " * 80, reason="because " * 40, author="Ann Author " * 6),
        iitem("One", url="https://example.com/one?a=1&b=2"),
        iitem("Three", url="http://example.com/three", group="Other"),
    ]
    for kind in LABELS:
        iss = issue(items, kind, admin_email="admin@example.org")
        _, text = render_issue(iss)
        lines = text.splitlines()
        for it in items:
            assert it.url in lines
        assert "&amp;" not in text
        for ln in lines:
            assert len(ln) <= TEXT_WIDTH or ln.startswith("http"), ln
    for iss in (issue([], "weekly", admin_email="admin-with-a-fairly-long-name@example.org",
                      topics=tuple(f"Topic number {i}" for i in range(20))),
                issue([], "welcome", next_issue=date(2026, 11, 1),
                      topics=tuple(f"Topic number {i}" for i in range(20)))):
        for ln in render_issue(iss)[1].splitlines():
            assert len(ln) <= TEXT_WIDTH, ln


def test_issue_text_layout_snapshot():
    it = iitem("Release notes", score=3, src="SAS Blogs", day=13, author="Ann",
               description="A desc.", reason="It is big.", url="https://example.com/rn")
    _, text = render_issue(issue([it], "weekly", topics=("Viya",)))
    bar, rule = "=" * 72, "-" * 72
    assert text == (
        f"SAS WEEKLY DIGEST - week of 18 Oct\n{bar}\n"
        f"\n* TOP PICKS\n{rule}\n"
        "\nRelease notes\n  SAS Blogs · 13 Oct · by Ann\n  A desc.\n  Why it matters: It is big.\n"
        "https://example.com/rn\n"
        f"\n{rule}\nYou're receiving the weekly SAS digest for: Viya.\nDescriptions written by Claude\n"
    )


# ================================================================ admin email

def report(**kw) -> AdminReport:
    fields = dict(
        run_date=SEND, run_id=42, alerts=(), problems=(), failed=(), subscribers_error=None,
        counts={"subscribers": 12, "due": 5, "sent": 4, "empty": 1, "failed": 0},
    )
    fields.update(kw)
    return AdminReport(**fields)


def full_report() -> AdminReport:
    return report(
        alerts=(SourceAlert("f", "Flaky Blog", "failed", "HTTPError: 503"),
                SourceAlert("s", "Quiet Blog", "silent", "no new items for 16 days"),
                SourceAlert("b", "SAS Blogs", "degraded", "3 of 40 requests failed")),
        problems=("uid abc123: cadence must be daily, weekly or monthly",
                  "uid def456: duplicate of profile_id fb-1"),
        failed=(("fb-0123456789abcdef", "SendError: connection lost"),),
        subscribers_error="PermissionDenied: missing credentials",
        counts={"subscribers": 12, "due": 5, "sent": 4, "empty": 1, "failed": 1},
    )


def test_admin_subject_counts_every_kind_of_issue():
    assert admin_subject(full_report()) == "SAS digest health · Sun 25 Oct · 7 issues"
    assert admin_subject(report()) == "SAS digest health · Sun 25 Oct · 0 issues"
    one = report(failed=(("p1", "boom"),))
    assert admin_subject(one) == "SAS digest health · Sun 25 Oct · 1 issue"
    assert admin_subject(report(subscribers_error="down")) == "SAS digest health · Sun 25 Oct · 1 issue"
    assert admin_subject(report(problems=("a", "b"))).endswith("· 2 issues")
    alerts = (SourceAlert("x", "X", "failed", "e"),)
    assert admin_subject(report(alerts=alerts)).endswith("· 1 issue")


def test_admin_sections_and_wording():
    html, text = render_admin(full_report())
    assert "<title>SAS digest health · Sun 25 Oct · 7 issues</title>" in html
    for out in (plain(html), flat(text)):
        # sections in order
        heads = ["Subscriber source", "Failed sends", "Subscriber record problems", "Source alerts"]
        low = out.lower()
        order = [pos(low, h.lower()) for h in heads]
        assert order == sorted(order)
        assert "Could not read the subscribers: PermissionDenied: missing credentials" in out
        assert "fb-0123456789abcdef: SendError: connection lost" in out
        assert "uid abc123: cadence must be daily, weekly or monthly" in out
        assert "uid def456: duplicate of profile_id fb-1" in out
        # same alert wording as the digest
        assert "Could not fetch Flaky Blog: HTTPError: 503" in out
        assert "Quiet Blog has gone quiet: no new items for 16 days" in out
        assert "SAS Blogs partly failed: 3 of 40 requests failed" in out
        assert "12 subscribers · 5 due · 4 sent · 1 empty · 1 failed" in out
        assert "Run #42" in out
    assert "SAS DIGEST HEALTH - Sun 25 Oct" in text.splitlines()[0]


def test_admin_omits_empty_sections_and_reports_all_clear():
    html, text = render_admin(report(failed=(("p1", "boom"),)))
    for out in (plain(html).lower(), flat(text).lower()):
        assert "failed sends" in out
        assert "subscriber source" not in out
        assert "record problems" not in out
        assert "source alerts" not in out
        assert "nothing to report" not in out
    html, text = render_admin(report())
    for out in (plain(html), flat(text)):
        assert "Nothing to report." in out
        assert "12 subscribers · 5 due · 4 sent · 1 empty · 0 failed" in out


def test_admin_counts_line_edge_cases():
    html, text = render_admin(report(counts={"subscribers": 1, "due": 0, "sent": 0, "empty": 0, "failed": 0}))
    assert "1 subscriber · 0 due" in plain(html)
    html, text = render_admin(report(counts={"sent": 2, "zebra": 3, "subscribers": 7}))
    assert "7 subscribers · 2 sent · 3 zebra" in plain(html)
    html, text = render_admin(report(counts={}))
    assert "Nothing to report." in html and "Nothing to report." in text


def test_admin_escapes_and_collapses_text():
    r = report(
        problems=("<script>alert(1)</script>\nuid x: https://evil.example/p",),
        failed=(("<b>pid</b>", "err\n\nhttps://evil.example/f"),),
        subscribers_error="<img src=x onerror=alert(3)>",
        alerts=(SourceAlert("x", "<svg onload=alert(4)>", "failed", "<script>boom</script>"),),
    )
    html, text = render_admin(r)
    assert "<script" not in html and "<img" not in html and "<svg" not in html and "<b>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "href=" not in html
    for ln in text.splitlines():
        assert not ln.startswith("https://evil.example")


def test_admin_text_wraps_and_has_no_address_unless_given():
    long = "word " * 60
    html, text = render_admin(report(problems=(long,), failed=(("fb-1", long),),
                                     subscribers_error=long))
    for ln in text.splitlines():
        assert len(ln) <= TEXT_WIDTH, ln
    html, text = render_admin(full_report())
    assert "@" not in html and "@" not in text
    assert "mailto:" not in html
