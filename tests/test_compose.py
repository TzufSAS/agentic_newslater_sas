from __future__ import annotations

import html as htmllib
import re
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from digest.compose import (
    SUBSCRIPTION_URL,
    TEXT_WIDTH,
    admin_subject,
    issue_subject,
    render_admin,
    render_issue,
    safe_url,
)
from digest.models import AdminReport, Issue, IssueItem, SourceAlert, SubscriptionChange


RLM = "\u200f"  # RIGHT-TO-LEFT MARK


def dt(day: int, hour: int = 8) -> datetime:
    return datetime(2026, 10, day, hour, 0, tzinfo=timezone.utc)


def pos(s: str, needle: str) -> int:
    i = s.find(needle)
    assert i >= 0, f"{needle!r} not found"
    return i


# ---------------------------------------------------------------- safe_url

def test_safe_url_accepts_only_plain_http_urls():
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
        None,
    ]
    for u in bad:
        assert safe_url(u) is None, u
    assert safe_url("https://ok.example/x?a=1&b=2") == "https://ok.example/x?a=1&b=2"
    assert safe_url("  http://ok.example/x ") == "http://ok.example/x"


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
    # only the safe item link and the subscription page; the javascript: title is plain text
    assert re.findall(r'href="([^"]*)"', html) == ["https://e.com/b", SUBSCRIPTION_URL]
    assert "&lt;b&gt;Topic&lt;/b&gt;" in html


def test_issue_html_has_no_script_or_external_assets():
    for kind in LABELS:
        html, _ = render_issue(issue(sample_items(), kind))
        assert "<script" not in html.lower()
        assert "<link" not in html.lower()
        assert "<style" not in html.lower()
        hrefs = re.findall(r'(?:src|href)="([^"]*)"', html)
        assert all(h.startswith("https://example.com/") or h == SUBSCRIPTION_URL for h in hrefs)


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


MANAGE = {"en": "Change your topics or frequency, or unsubscribe:",
          "he": "לשינוי הנושאים או התדירות, או לביטול ההרשמה:"}


@pytest.mark.parametrize("lang", ["en", "he"])
@pytest.mark.parametrize("kind", ["welcome", "daily", "weekly", "monthly"])
@pytest.mark.parametrize("with_items", [True, False])
def test_every_issue_links_to_the_subscription_page(kind, lang, with_items):
    items = sample_items() if with_items else []
    html, text = render_issue(issue(items, kind, next_issue=date(2026, 11, 1),
                                    admin_email="admin@example.org", lang=lang))
    assert SUBSCRIPTION_URL == "https://sas-digest-subscribe.web.app"
    link = (f'<a href="{SUBSCRIPTION_URL}" style="color:#6b7280;text-decoration:underline;">'
            "sas-digest-subscribe.web.app</a>")
    if lang == "he":  # the address is an LTR island in the Hebrew line
        link = f'<span dir="ltr">{link}</span>'
    assert f"{MANAGE[lang]} {link}" in html
    # the footer: the subscription line comes after the cadence sentence, before the attribution
    footer = html[pos(html, "border-top:1px solid #e5e7eb;padding-top:12px"):]
    assert pos(footer, "SAS") < pos(footer, MANAGE[lang])
    if with_items:
        assert pos(footer, MANAGE[lang]) < pos(footer, "Claude")
    # text: the line, then the URL alone on its own line (no right-to-left mark on it)
    lines = text.splitlines()
    manage = lines.index((RLM if lang == "he" else "") + MANAGE[lang])
    assert lines[manage + 1] == SUBSCRIPTION_URL
    # only the item links, the mailto of an empty issue and the subscription page are linked
    hrefs = re.findall(r'href="([^"]*)"', html)
    assert hrefs.count(SUBSCRIPTION_URL) == 1
    assert all(h.startswith(("https://example.com/", "mailto:")) or h == SUBSCRIPTION_URL for h in hrefs)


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
        f"\n{rule}\nYou're receiving the weekly SAS digest for: Viya.\n"
        "Change your topics or frequency, or unsubscribe:\nhttps://sas-digest-subscribe.web.app\n"
        "Descriptions written by Claude\n"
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


# ---------------------------------------------------------------- subscription changes

def changes() -> tuple[SubscriptionChange, ...]:
    return (
        SubscriptionChange("new", dt(23, 6), "u1", "dana@example.com", "daily", "he", ("ai-agents", "cloud")),
        SubscriptionChange("updated", dt(24, 15), "u2", "Noam.Levi@Example.org", "weekly", "en",
                           tuple(f"t{i}" for i in range(8))),
        SubscriptionChange("cancelled", dt(24, 18), "u3", "ron@example.com"),
        SubscriptionChange("cancelled", dt(24, 19), "u4", None),  # an inactive record without a valid address
    )


def test_admin_subject_counts_subscription_changes_on_their_own():
    assert admin_subject(report(changes=changes())) == (
        "SAS digest health · Sun 25 Oct · 0 issues · 4 subscription changes")
    assert admin_subject(report(changes=changes()[:1], problems=("p",))) == (
        "SAS digest health · Sun 25 Oct · 1 issue · 1 subscription change")
    assert "@" not in admin_subject(report(changes=changes()))


def test_admin_lists_subscription_changes_by_address_last():
    html, text = render_admin(replace(full_report(), changes=changes(), changes_since=dt(22, 5)))
    lines = [
        "Fri 23 Oct 09:00 · New subscriber: dana@example.com (daily, Hebrew; topics: ai-agents, cloud)",
        "Sat 24 Oct 18:00 · Updated settings: Noam.Levi@Example.org (weekly, English; "
        "topics: t0, t1, t2, t3, t4, t5 +2 more)",
        "Sat 24 Oct 21:00 · Cancelled: ron@example.com",
        "Sat 24 Oct 22:00 · Cancelled: subscriber u4",
    ]
    for out in (plain(html), flat(text)):
        assert pos(out.lower(), "source alerts") < pos(out.lower(), "subscription changes since thu 22 oct 08:00")
        assert [pos(out, ln) for ln in lines] == sorted(pos(out, ln) for ln in lines)
    assert "mailto:" not in html  # addresses are text, never links
    html, text = render_admin(report(changes=changes()))
    assert "Subscription changes</div>" in html and "since" not in plain(html)
    assert "Nothing to report." not in plain(html)


def test_admin_change_lines_are_escaped_and_collapsed():
    odd = SubscriptionChange("new", dt(23), "u<b>", "a&b@example.com", "daily\n", "fr",
                             ("<script>x</script>",))
    html, text = render_admin(report(changes=(odd,)))
    assert "<script" not in html and "<b>" not in html
    assert "New subscriber: a&amp;b@example.com (daily, fr; topics: &lt;script&gt;x&lt;/script&gt;)" in html
    for ln in text.splitlines():
        assert len(ln) <= TEXT_WIDTH, ln


# ================================================================ Hebrew issues

def he_item(title, **kw) -> IssueItem:
    kw.setdefault("description", f"תיאור של {title}")
    kw.setdefault("reason", f"חשוב כי {title}")
    return iitem(title, **kw)


def he_issue(items=(), kind="daily", cadence=None, **kw) -> Issue:
    kw.setdefault("topics", ("Viya", "סוכני AI"))
    return issue(items, kind, cadence, lang="he", **kw)


def he_text(text: str) -> str:
    """The plain-text part without its right-to-left marks, whitespace collapsed."""
    return flat(text.replace(RLM, ""))


def test_other_section_is_found_by_flag_not_label():
    items = [iitem("Grouped", score=1, group="Viya"),
             iitem("Misc", score=2, group="Leftovers", is_other=True),
             iitem("Zed", score=1, group="Zeta")]
    html, text = render_issue(issue(items))
    # "Leftovers" sorts last although it has the best score and an ordinary name
    assert pos(html, ">Viya<") < pos(html, ">Zeta<") < pos(html, ">Leftovers<")
    assert pos(text, "\nZETA\n") < pos(text, "\nLEFTOVERS\n")


def test_english_issue_is_left_to_right_without_direction_markup():
    for kind in LABELS:
        html, text = render_issue(issue(sample_items(), kind))
        assert '<html lang="en">' in html
        assert "dir=" not in html and "text-align:right" not in html
        assert RLM not in text


def test_hebrew_issue_is_right_to_left():
    html, _ = render_issue(he_issue([he_item("Release notes", score=3), he_item("B")], "weekly"))
    assert '<html lang="he" dir="rtl">' in html
    assert '<body dir="rtl"' in html
    # every content cell carries its own direction (Outlook does not inherit it)
    cells = re.findall(r"<td[^>]*font-family[^>]*>", html)
    assert cells and all('dir="rtl" align="right"' in c and "text-align:right" in c for c in cells)
    # Hebrew needs neither letter-spacing nor uppercase
    assert "text-transform:uppercase" not in html and "letter-spacing" not in html


def test_hebrew_item_layout():
    it = he_item("Release notes: what's new?", score=3, src="SAS Blogs", day=13, author="Ann",
                 url="https://example.com/rn")
    html, text = render_issue(he_issue([it]))
    # the English title is an LTR island, still aligned to the right edge
    assert re.search(r'<div dir="ltr" style="[^"]*text-align:right;">\s*<a href="https://example.com/rn"',
                     html)
    assert "SAS Blogs · 13 באוקטובר · מאת Ann" in html
    assert '<div dir="rtl" style="font-size:15px' in html  # Hebrew description
    assert ('<span style="color:#92400e;font-weight:600;">למה זה חשוב:</span> '
            '<span dir="rtl">חשוב כי Release notes: what&#39;s new?</span>') in html
    assert "&#9733; מומלצים במיוחד" in html
    out = he_text(text)
    assert "* מומלצים במיוחד" in out
    assert "SAS Blogs · 13 באוקטובר · מאת Ann" in out
    assert "למה זה חשוב: חשוב כי Release notes" in out
    assert "Why it matters" not in html + text and "Top picks" not in html + text


def test_hebrew_item_with_english_fallback_text():
    it = iitem("Old item", description="An English description.", reason="An English reason.")
    html, text = render_issue(he_issue([it]))
    assert '<div dir="ltr" style="font-size:15px' in html
    assert "An English description.</div>" in html
    # the label stays Hebrew; the English reason is isolated so its period stays at its end
    assert ('<div dir="rtl" style="font-size:14px;line-height:20px;color:#374151;padding-top:6px;'
            'text-align:right;"><span style="color:#92400e;font-weight:600;">למה זה חשוב:</span> '
            '<span dir="ltr">An English reason.</span></div>') in html
    # an all-English line of the text part gets no right-to-left mark
    assert "  An English description." in text.splitlines()


def test_hebrew_text_part_marks_hebrew_lines_rtl():
    it = he_item("Title", src="SAS Blogs", url="https://example.com/t",
                 description="SAS Viya " + "מילה " * 30)
    _, text = render_issue(he_issue([it], "weekly"))
    for ln in text.splitlines():
        if re.search(r"[֐-׿]", ln):
            assert ln.startswith(RLM), ln
        else:
            assert RLM not in ln, ln
        assert len(ln.lstrip(RLM)) <= TEXT_WIDTH or ln.startswith("http"), ln
    lines = text.splitlines()
    assert "Title" in lines and "https://example.com/t" in lines  # English title and URL untouched
    assert RLM + "  SAS Blogs · 13 באוקטובר" in lines


def test_hebrew_subjects():
    two = [he_item("a"), he_item("b")]
    assert issue_subject(he_issue(two, "daily")) == "עדכוני SAS · יום א׳, 25 באוקטובר · 2 חדשים"
    assert issue_subject(he_issue(two[:1], "daily")) == "עדכוני SAS · יום א׳, 25 באוקטובר · חדש אחד"
    # 25 Oct 2026 is a Sunday: the weekly issue covers the previous full week
    assert issue_subject(he_issue(two, "weekly")) == "עדכוני SAS השבועיים · שבוע 18–24 באוקטובר · 2 חדשים"
    # the first Sunday of October was the 4th: the monthly issue covers September's period
    assert issue_subject(he_issue(two, "monthly")) == "עדכוני SAS החודשיים · ספטמבר · 2 חדשים"
    assert issue_subject(he_issue(two, "welcome")) == "ברוכים הבאים לעדכוני SAS · 2 המלצות"
    assert issue_subject(he_issue(two[:1], "welcome")) == "ברוכים הבאים לעדכוני SAS · המלצה אחת"
    assert issue_subject(he_issue([], "welcome")) == "ברוכים הבאים לעדכוני SAS"
    assert issue_subject(he_issue([], "daily")) == "עדכוני SAS · יום א׳, 25 באוקטובר · אין חדש"
    assert issue_subject(he_issue([], "weekly")).endswith(" · אין חדש בנושאים שבחרתם")
    html, _ = render_issue(he_issue(two, "weekly"))
    assert f"<title>{issue_subject(he_issue(two, 'weekly'))}</title>" in html


def test_hebrew_week_label_across_months():
    iss = he_issue([he_item("a")], "weekly", send_date=date(2026, 11, 1))
    assert "שבוע 25–31 באוקטובר" in issue_subject(iss)
    iss = he_issue([he_item("a")], "weekly", send_date=date(2026, 11, 8))
    assert "שבוע 1–7 בנובמבר" in issue_subject(iss)
    iss = he_issue([he_item("a")], "weekly", send_date=date(2026, 10, 4))
    assert "שבוע 27 בספטמבר – 3 באוקטובר" in issue_subject(iss)


@pytest.mark.parametrize("kind,heading,label", [
    ("daily", "עדכוני SAS", "יום א׳, 25 באוקטובר"),
    ("weekly", "עדכוני SAS השבועיים", "שבוע 18–24 באוקטובר"),
    ("monthly", "עדכוני SAS החודשיים", "ספטמבר"),
])
def test_hebrew_header_per_kind(kind, heading, label):
    html, text = render_issue(he_issue([he_item("a")], kind))
    assert f">{heading}</div>" in html
    assert f'<div style="font-size:13px;line-height:18px;color:#6b7280;">{label}</div>' in html
    assert text.splitlines()[0] == f"{RLM}{heading} - {label}"


@pytest.mark.parametrize("cadence,phrase", [
    ("daily", "עדכון יומי בימים א׳–ה׳ בבוקר"),
    ("weekly", "עדכון שבועי כל יום ראשון בבוקר"),
    ("monthly", "עדכון חודשי ביום ראשון הראשון בכל חודש"),
])
def test_hebrew_welcome_intro_and_footer(cadence, phrase):
    html, text = render_issue(he_issue([he_item("a")], "welcome", cadence))
    intro = ("ריכזנו כאן את הפריטים הבולטים מהשבוע האחרון בנושאים שבחרתם. "
             f"מעכשיו תקבלו {phrase}.")
    assert ">ברוכים הבאים לעדכוני SAS</div>" in html
    assert intro in plain(html) and intro in he_text(text)
    word = {"daily": "יומית", "weekly": "שבועית", "monthly": "חודשית"}[cadence]
    footer = f"המייל הזה נשלח אליכם כי נרשמתם לעדכוני SAS בתדירות {word}, בנושאים: Viya, סוכני AI."
    assert footer in plain(html) and footer in he_text(text)
    assert "התיאורים נכתבו על ידי Claude" in plain(html)
    assert text.rstrip().splitlines()[-1] == RLM + "התיאורים נכתבו על ידי Claude"
    assert "5 פריטים" not in html and "פריט אחד בנושאים שבחרתם" in html  # preheader


@pytest.mark.parametrize("kind,msg", [
    ("daily", "היום לא מצאנו שום דבר חדש בנושאים שבחרתם."),
    ("weekly", "השבוע לא מצאנו שום דבר חדש בנושאים שבחרתם."),
    ("monthly", "החודש לא מצאנו שום דבר חדש בנושאים שבחרתם."),
])
def test_empty_hebrew_issue(kind, msg):
    html, text = render_issue(he_issue([], kind, admin_email="admin@example.org", topics=()))
    assert msg in plain(html) and msg in he_text(text)
    assert "המייל הזה נשלח אליכם כי נרשמתם לעדכוני SAS" in plain(html)
    assert "בנושאים:" not in plain(html)
    assert "התיאורים נכתבו" not in html
    if kind == "daily":
        assert "admin@example.org" not in html + text
        return
    # the address is an LTR island inside the Hebrew line
    assert ('רוצים עוד? כתבו אל <span dir="ltr"><a href="mailto:admin@example.org" '
            'style="color:#1d4ed8;text-decoration:underline;">admin@example.org</a></span>'
            ' כדי להוסיף נושאים.') in html
    assert "רוצים עוד? כתבו אל admin@example.org כדי להוסיף נושאים." in he_text(text)


@pytest.mark.parametrize("cadence,word", [("daily", "היומי"), ("weekly", "השבועי"), ("monthly", "החודשי")])
def test_empty_hebrew_welcome(cadence, word):
    html, text = render_issue(he_issue([], "welcome", cadence, next_issue=date(2026, 11, 1)))
    msg = (f"בשבוע האחרון לא מצאנו שום דבר חדש בנושאים שבחרתם. "
           f"העדכון {word} הראשון יגיע ביום א׳, 1 בנובמבר.")
    assert msg in plain(html) and msg in he_text(text)
    assert "ריכזנו" not in plain(html)
    html, _ = render_issue(he_issue([], "welcome", cadence, next_issue=None))
    assert "יגיע" not in html


def test_hebrew_other_section_last_and_label_kept():
    items = [he_item("Misc", score=2, group="אחר", is_other=True),
             he_item("Viya one", score=1, group="Viya"),
             he_item("Agents", score=1, group="סוכני AI"),
             he_item("Unlabelled", score=1, group="")]
    html, text = render_issue(he_issue(items))
    # the flagged group and the unlabelled items (shown under the Hebrew catch-all title) come last
    assert pos(html, ">Viya<") < pos(html, ">סוכני AI<") < pos(html, ">אחר<")
    assert pos(html, ">סוכני AI<") < pos(html, ">שונות<")
    assert "\nViya\n" in text  # no uppercasing of section titles in a Hebrew issue


def test_hebrew_dates_in_meta_line_use_jerusalem_time():
    late = he_item("Late", published_at=datetime(2026, 12, 13, 22, 30, tzinfo=timezone.utc), src="S")
    html, _ = render_issue(he_issue([late]))
    assert "S · 14 בדצמבר" in html


def test_hebrew_issue_is_escaped_too():
    evil = he_item("<script>x</script>", url="javascript:alert(1)",
                   description="<b>תיאור</b>", reason="<i>סיבה</i>")
    html, text = render_issue(he_issue([evil], "weekly", admin_email="a@b.co\" onclick=\"1"))
    assert "<script" not in html and "<b>" not in html and "<i>" not in html
    assert "javascript:" not in html + text
    assert "mailto:" not in html


def test_unknown_language_is_rejected():
    with pytest.raises(ValueError):
        render_issue(issue([iitem("a")], lang="fr"))


def test_admin_email_stays_english():
    html, _ = render_admin(full_report())
    assert '<html lang="en">' in html and "dir=" not in html
    assert "letter-spacing:1px;text-transform:uppercase" in html
