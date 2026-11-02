"""M7.2: per-subscriber delivery through run_digest (digest/deliver.py + digest/pipeline.py)."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from fake_claude import FakeClient, topic_scored

from digest import schedule
from digest.deliver import (
    ADMIN_PLACEHOLDER,
    CHANGES_FALLBACK,
    PREVIEW_PREFIX,
    SEND_INTERVAL_S,
    SUBSCRIBER_PLACEHOLDER,
    changes_cutoff,
    find_subscriber,
)
from digest.pipeline import EnrichOptions, run_digest
from digest.sources.base import FETCHERS, FetchResult, RawItem, SourceConfig
from digest.store import IssueRecord, SendRecord, SharedEnrichment, Store
from digest.subscribers import ADMIN_PROFILE_ID, InactiveRecord, LoadResult, Subscriber
from digest.topics import OTHER_GROUP, load_taxonomy

REPO = Path(__file__).parent.parent
TAXONOMY = load_taxonomy(REPO / "topics.yaml")
ADMIN = "admin@ops.test"

FEED: dict[str, list[RawItem]] = {}


class Feed:
    """Returns everything currently in FEED[source.id] (the store dedupes on url)."""

    type = "test-deliver-feed"

    def fetch(self, source, since):
        return FetchResult(source.id, list(FEED.get(source.id, [])), True)


class Down:
    type = "test-deliver-down"

    def fetch(self, source, since):
        raise RuntimeError("feed is down")


@pytest.fixture(autouse=True)
def feed():
    FETCHERS[Feed.type] = Feed()
    FETCHERS[Down.type] = Down()
    FEED.clear()
    yield FEED
    FETCHERS.pop(Feed.type, None)
    FETCHERS.pop(Down.type, None)


SRC = SourceConfig(id="s", name="Source S", type=Feed.type)


def at(d: date, hh: int = 7, mm: int = 10) -> datetime:
    """The UTC instant of local (Asia/Jerusalem) time hh:mm on d."""
    return datetime.combine(d, time(hh, mm), tzinfo=schedule.TZ).astimezone(UTC)


def item(n: int, tag: str, source: str = "s", published: datetime | None = None) -> RawItem:
    """tag 'cloud:3' = Claude scores sub-topic cloud 3; 'none' = relevant to nobody."""
    return RawItem(f"https://news.test/{source}/{n}", f"[{tag}] Item {n}", source, published, author="Ann")


def _tag_scores(title: str) -> dict[str, int]:
    tag = title.split("]", 1)[0].lstrip("[")
    if tag == "none":
        return {}
    topic, score = tag.split(":")
    return {topic: int(score)}


def _tag_group(title: str) -> str:
    scores = _tag_scores(title)
    return TAXONOMY.group_of(next(iter(scores))).id if scores else OTHER_GROUP


def scorer():
    return topic_scored(lambda it: _tag_scores(it["title"]), group=lambda it: _tag_group(it["title"]))


def sub(pid: str, cadence: str, topics=("cloud",), created: datetime | None = None, email: str | None = None) -> Subscriber:
    resolved, unknown = TAXONOMY.resolve(topics)
    assert not unknown
    return Subscriber(profile_id=pid, uid=f"uid-{pid}", email=email or f"{pid}@example.com", topics=resolved,
                      choices=tuple(topics), cadence=cadence,
                      created_at=created or datetime(2026, 9, 1, tzinfo=UTC),
                      sources=TAXONOMY.included_sources(topics))


class FakeSender:
    """Records messages; fails for the addresses in ``fail_for`` (with the address in the error,
    like an SMTP refusal would, to prove the pipeline scrubs it)."""

    def __init__(self, fail_for=()):
        self.fail_for = {a.lower() for a in fail_for}
        self.sent: list[dict] = []
        self.sessions = 0

    @contextmanager
    def session(self):
        self.sessions += 1
        yield self

    def send(self, subject, html, text, recipients):
        recipients = list(recipients)
        if {r.lower() for r in recipients} & self.fail_for:
            raise ConnectionError(f"550 mailbox unavailable: {recipients[0]}")
        self.sent.append({"subject": subject, "html": html, "text": text, "recipients": recipients})
        return f"<msg-{len(self.sent)}@mail.fake>"

    def to(self) -> list[list[str]]:
        return [m["recipients"] for m in self.sent]


def opts(client=None) -> EnrichOptions:
    return EnrichOptions(TAXONOMY, client if client is not None else FakeClient(scorer()), "claude-haiku-5-5", None)


def go(tmp_path, store, now, subs, *, mode="send", sender=None, client=None, sources=(SRC,), sleeps=None, **kw):
    kw.setdefault("log_path", tmp_path / "logs" / "runs.jsonl")
    loaded = subs if isinstance(subs, LoadResult) or subs is None else LoadResult(tuple(subs))
    if mode != "dry-run" and sender is None:
        sender = FakeSender()
    return run_digest(
        list(sources), store, now, tmp_path / "out", mode=mode, enrichment=kw.pop("enrichment", opts(client)),
        taxonomy=TAXONOMY, subscribers=loaded, sender=sender, admin_email=ADMIN,
        sleep=(sleeps.append if sleeps is not None else (lambda s: None)), **kw,
    )


@pytest.fixture
def live(tmp_path):
    with Store(tmp_path / "digest.db", kind="live") as s:
        yield s


@pytest.fixture
def drydb(tmp_path):
    with Store(tmp_path / "dry-run.db", kind="dry-run") as s:
        yield s


def statuses(report) -> dict[str, tuple[str, str, int]]:
    return {r.profile_id: (r.kind, r.status, r.n_shown) for r in report.issues}


def delivered(store, pid) -> dict[int, int]:
    rows = store._conn.execute("SELECT item_url, shown FROM deliveries WHERE profile_id = ?", (pid,))
    return {int(r["item_url"].rsplit("/", 1)[-1]): r["shown"] for r in rows}


def shared(it: RawItem, when: datetime) -> SharedEnrichment:
    scores = _tag_scores(it.title)
    gid = _tag_group(it.title)
    return SharedEnrichment(it.url, f"About {it.title}.", gid, TAXONOMY.group(gid).label, f"Why {it.title}",
                            scores, "m", when, TAXONOMY.version)


def seed(store, when: datetime, *items: RawItem, scored: bool = True) -> None:
    """Store items as first seen at ``when`` (and their shared scores, unless scored=False)."""
    run = store.start_run(when, dry_run=store.db_kind == "dry-run")
    store.record_fetch(run, FetchResult("s", list(items), True), when)
    store.finish_run(run, when, "ok", {})
    if scored:
        store.save_shared_enrichment([shared(it, when) for it in items])


def adopt(store, pid: str, when: datetime) -> None:
    """Make ``pid`` an existing reader: a real email went out to it before issues existed."""
    run = store.start_run(when, dry_run=False, mode="send")
    store.record_send(SendRecord(run, pid, "send", when, "<old@mail.fake>", 1, "SAS digest · old"))
    store.finish_run(run, when, "ok", {})


SUN = date(2026, 11, 8)  # an ordinary Sunday (not the month's first)
MON = date(2026, 11, 9)


# ---------------------------------------------------------------- three subscribers, one failing


def test_sunday_three_new_subscribers_one_send_fails_then_catch_up(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:3"), item(2, "cloud:2"), item(3, "sas-language:2"),
                 item(4, "fraud-risk-compliance:3"), item(5, "none")]
    d1, w1, m1 = (sub("d1", "daily", ("cloud",)), sub("w1", "weekly", ("sas-language",)),
                  sub("m1", "monthly", ("fraud-risk-compliance",)))
    snd = FakeSender(fail_for=[w1.email])
    sleeps: list[float] = []
    r = go(tmp_path, live, at(SUN), [d1, w1, m1], sender=snd, sleeps=sleeps)

    assert r.status == "partial" and r.error is None
    assert statuses(r) == {"d1": ("welcome", "sent", 2), "w1": ("welcome", "failed", 1),
                           "m1": ("welcome", "sent", 1)}
    failed = next(i for i in r.issues if i.profile_id == "w1")
    assert "<recipient>" in failed.error and w1.email not in failed.error
    # one message per subscriber, only their address; then the admin email; one session
    assert snd.to() == [[d1.email], [m1.email], [ADMIN]] and snd.sessions == 1
    assert sleeps == [SEND_INTERVAL_S] * 3  # between the 4 attempts, not before the first
    # recorded: issue + send + deliveries for the two that went out; nothing for w1
    got = {(i.profile_id, i.kind, i.period_key, i.status, i.n_shown) for i in live.issues()}
    assert got == {("d1", "welcome", "d:2026-11-08", "sent", 2), ("m1", "welcome", "m:2026-11-01", "sent", 1)}
    assert all(i.send_id is not None for i in live.issues())
    assert [(s.profile_id, s.kind, s.recipients_count) for s in live.sends()] == [
        ("d1", "send", 1), ("m1", "send", 1), (ADMIN_PROFILE_ID, "send", 1)]
    assert delivered(live, "d1") == {1: 1, 2: 1} and delivered(live, "m1") == {4: 1}
    assert delivered(live, "w1") == {} and live.issues("w1") == [] and live.sends("w1") == []
    # the admin email names the failed profile, never its address
    admin = snd.sent[-1]
    assert admin["subject"].startswith("SAS digest health · Sun 8 Nov")
    assert "w1" in admin["text"] and w1.email not in admin["text"] and w1.email not in admin["html"]
    assert r.admin["status"] == "sent" and r.stats["delivery"]["failed"] == 1

    # a re-run the same morning sends only to the failed one
    snd.fail_for.clear()
    r2 = go(tmp_path, live, at(SUN, 8, 0), [d1, w1, m1], sender=snd)
    assert statuses(r2) == {"w1": ("welcome", "sent", 1)}
    assert snd.to()[3:] == [[w1.email]] and r2.status == "ok" and r2.admin is None
    assert delivered(live, "w1") == {3: 1}
    # and a third run sends nothing
    r3 = go(tmp_path, live, at(SUN, 9, 0), [d1, w1, m1], sender=snd)
    assert r3.issues == [] and len(snd.sent) == 4 and r3.status == "ok"
    assert (r3.stats["delivery"]["subscribers"], r3.stats["delivery"]["due"]) == (3, 0)


def test_issue_content_and_files(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:3", published=at(SUN) - timedelta(days=1)), item(2, "cloud:1")]
    d1 = sub("d1", "daily", ("viya-integrations",))  # a whole group
    adopt(live, "d1", at(SUN) - timedelta(days=30))
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), [d1], sender=snd)
    (rep,) = r.issues
    assert (rep.kind, rep.status, rep.n_shown) == ("daily", "sent", 2)
    mail = snd.sent[0]
    assert mail["subject"] == rep.subject == "SAS digest · Sun 8 Nov · 2 new"
    assert rep.html_path == tmp_path / "out" / "2026-11-08-r2" / "d1-daily.html"
    assert rep.html_path.read_text() == mail["html"] and rep.text_path.read_text() == mail["text"]
    assert "About [cloud:3] Item 1." in mail["html"] and "Why [cloud:3] Item 1" in mail["html"]
    assert "Viya integrations" in mail["text"]  # footer: the chosen group
    assert html_index(mail["html"], "Item 1") < html_index(mail["html"], "Item 2")


def flat(text: str) -> str:
    """``text`` with its line wrapping undone."""
    return " ".join(text.split())


def html_index(html: str, title_end: str) -> int:
    return html.index(title_end + "<")


# ---------------------------------------------------------------- GitHub: an opt-in source filter

GH = SourceConfig(id="gh-sassoftware", name="SAS Software (GitHub)", type=Feed.type)


def gh_feed(feed) -> None:
    feed["s"] = [item(1, "cloud:2")]
    feed["gh-sassoftware"] = [item(n, tag, "gh-sassoftware") for n, tag in
                              ((11, "cloud:3"), (12, "cloud:3"), (13, "cloud:2"), (14, "cloud:3"), (15, "sas-language:3"))]


def test_github_items_reach_only_who_chose_github_capped_per_source(tmp_path, live, feed):
    assert TAXONOMY.gated_sources == {"gh-sassoftware": "github"}
    gh_feed(feed)
    dev, plain = sub("dev", "weekly", ("cloud", "github")), sub("plain", "weekly", ("cloud",))
    assert (dev.sources, plain.sources) == ({"gh-sassoftware"}, frozenset())
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), [dev, plain], sender=snd, sources=(SRC, GH))
    # welcome rules: min score 2, at most 3 per source. dev: three GitHub 3s and the blog item;
    # the GitHub 2 loses to the per-source cap (cut); the sas-language commit is not dev's topic.
    assert statuses(r) == {"dev": ("welcome", "sent", 4), "plain": ("welcome", "sent", 1)}
    assert delivered(live, "dev") == {1: 1, 11: 1, 12: 1, 14: 1, 13: 0}
    # plain never gets (nor is marked as having got) a GitHub item, though it scores on cloud
    assert delivered(live, "plain") == {1: 1}
    to_dev, to_plain = snd.sent[0], snd.sent[1]
    assert snd.to()[:2] == [[dev.email], [plain.email]]
    assert "/gh-sassoftware/" in to_dev["html"] and "SAS Software (GitHub)" in to_dev["text"]
    for part in ("html", "text"):
        assert "/gh-sassoftware/" not in to_plain[part] and "SAS Software (GitHub)" not in to_plain[part]
    # the footer names what each chose
    assert "for: Cloud providers, GitHub code updates." in flat(to_dev["text"])
    assert "GitHub code updates" in to_dev["html"]
    assert "for: Cloud providers." in flat(to_plain["text"])
    assert "GitHub code updates" not in flat(to_plain["text"]) and "GitHub code updates" not in to_plain["html"]

    # plain adds GitHub later: the commits still inside the window were never delivered, so they come
    plain2 = sub("plain", "weekly", ("cloud", "github"))
    r = go(tmp_path, live, at(date(2026, 11, 15)), [dev, plain2], sender=snd, sources=(SRC, GH))
    assert statuses(r) == {"dev": ("weekly", "sent", 0), "plain": ("weekly", "sent", 4)}
    assert delivered(live, "plain") == {1: 1, 11: 1, 12: 1, 13: 1, 14: 1}
    assert "GitHub code updates" in flat(snd.sent[-2]["text"])  # plain's (the admin email is last)


def test_a_reader_without_github_never_waits_for_unscored_github_items(tmp_path, drydb, feed):
    feed["gh-sassoftware"] = [item(11, "cloud:3", "gh-sassoftware")]
    dev, plain = sub("dev", "daily", ("cloud", "github")), sub("plain", "daily", ("cloud",))
    r = go(tmp_path, drydb, at(SUN), [dev, plain], mode="dry-run", sources=(SRC, GH), enrichment=None)  # no scoring
    # dev waits for the commit to be scored; for plain it does not exist, so its (empty) welcome goes ahead
    assert statuses(r) == {"dev": ("welcome", "waiting", 0), "plain": ("welcome", "dry-run", 0)}
    assert delivered(drydb, "plain") == {}


@pytest.mark.parametrize("pid, n_shown, has_github", [("dev", 4, True), ("plain", 1, False)])
def test_preview_applies_the_github_filter(tmp_path, live, feed, pid, n_shown, has_github):
    gh_feed(feed)
    subs = [sub("dev", "weekly", ("cloud", "github")), sub("plain", "weekly", ("cloud",))]
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), subs, mode="preview", sender=snd, preview_as=pid, sources=(SRC, GH))
    assert (r.preview.status, r.preview.n_shown) == ("preview", n_shown)
    assert ("/gh-sassoftware/" in snd.sent[0]["html"]) is has_github
    assert ("GitHub code updates" in flat(snd.sent[0]["text"])) is has_github


# ---------------------------------------------------------------- welcome


def test_welcome_rules_and_it_fills_the_period(tmp_path, live):
    now = at(SUN)
    w = sub("w", "weekly", ("cloud",), created=now - timedelta(hours=1))
    a, b, c = item(1, "cloud:3"), item(2, "cloud:2"), item(3, "cloud:1")
    seed(live, now - timedelta(days=8), a)  # outside the 7-day welcome window
    seed(live, now - timedelta(days=3), b)  # before sign-up: the welcome ignores created_at
    seed(live, now - timedelta(days=2), c)  # score 1: under the welcome minimum (2)
    client = FakeClient(scorer())
    r = go(tmp_path, live, now, [w], client=client, sources=())
    assert client.calls == []  # everything was scored already
    assert statuses(r) == {"w": ("welcome", "sent", 1)}
    assert delivered(live, "w") == {2: 1}  # below-min and out-of-window items are not marked
    text = r.issues[0].text_path.read_text()
    assert "weekly" in text and "Item 2" in text
    assert r.issues[0].subject == "Welcome to the SAS digest · 1 pick"
    (rec,) = live.issues("w")
    assert (rec.kind, rec.period_key) == ("welcome", "w:2026-11-08")

    # the welcome was this week's issue: nothing on Monday
    assert go(tmp_path, live, at(MON), [w], sources=()).issues == []
    d = item(4, "cloud:2")
    seed(live, at(date(2026, 11, 10)), d)
    r = go(tmp_path, live, at(date(2026, 11, 15)), [w], sources=())
    assert statuses(r) == {"w": ("weekly", "sent", 1)}
    assert r.issues[0].subject == "SAS weekly digest · week of 8 Nov · 1 new"
    assert delivered(live, "w") == {2: 1, 4: 1}


def test_empty_welcome_is_sent_with_the_first_issue_date(tmp_path, live):
    r = go(tmp_path, live, at(SUN), [sub("m", "monthly", ("sas-ram",))], sources=())
    (rep,) = r.issues
    assert (rep.kind, rep.status, rep.n_shown) == ("welcome", "sent", 0)
    assert "Your first monthly issue arrives Sun 6 Dec." in " ".join(rep.text_path.read_text().split())
    assert live.issues("m")[0].period_key == "m:2026-11-01"


def test_adopted_profile_is_not_new_and_gets_no_repeats(tmp_path, live):
    now = at(MON)
    adopt(live, "tzuf", now - timedelta(days=20))
    x, y = item(1, "cloud:2"), item(2, "cloud:1")
    seed(live, now - timedelta(days=1), x, y)
    run = live.start_run(now - timedelta(hours=20), dry_run=False, mode="send")
    live.mark_delivered("tzuf", run, [x.url], now - timedelta(hours=20))  # read in the old single-profile digest
    tzuf = sub("tzuf", "daily", ("cloud",), created=now - timedelta(days=2))
    assert not live.is_new_subscriber("tzuf")
    snd = FakeSender()
    r = go(tmp_path, live, now, [tzuf], sender=snd, sources=())
    assert statuses(r) == {"tzuf": ("daily", "sent", 1)}  # no welcome; daily rules (min score 1)
    assert "Item 2" in snd.sent[0]["text"] and "Item 1" not in snd.sent[0]["text"]
    assert delivered(live, "tzuf") == {1: 1, 2: 1}


# ---------------------------------------------------------------- empty, waiting


def test_empty_daily_recorded_without_email_empty_weekly_sent_with_mailto(tmp_path, live):
    now = at(SUN)
    d, w = sub("d", "daily", ("cloud",)), sub("w", "weekly", ("sas-language",))
    for s in (d, w):
        adopt(live, s.profile_id, now - timedelta(days=30))
    seed(live, now - timedelta(hours=2), item(1, "sas-ram:3"))  # scored, but for neither of them
    snd = FakeSender()
    r = go(tmp_path, live, now, [d, w], sender=snd, sources=())
    assert statuses(r) == {"d": ("daily", "empty", 0), "w": ("weekly", "sent", 0)}
    assert snd.to() == [[w.email]]
    (rec,) = live.issues("d")
    assert (rec.status, rec.n_shown, rec.send_id) == ("empty", 0, None)
    assert live.issues("w")[0].status == "sent"
    assert delivered(live, "d") == {} and delivered(live, "w") == {}  # below-min items stay pending
    mail = snd.sent[0]
    assert mail["subject"] == "SAS weekly digest · week of 1 Nov · nothing new for your topics"
    assert f'href="mailto:{ADMIN}"' in mail["html"] and f"Write to {ADMIN}" in " ".join(mail["text"].split())
    # the out/ copy never holds the admin address
    files = r.issues[1]
    assert ADMIN not in files.html_path.read_text() and ADMIN not in files.text_path.read_text()
    assert f"mailto:{ADMIN_PLACEHOLDER}" in files.html_path.read_text()
    assert r.status == "ok"


def test_unscored_candidates_wait_for_scoring(tmp_path, live, feed):
    d = sub("d", "daily", ("cloud",))
    adopt(live, "d", at(SUN) - timedelta(days=30))
    feed["s"] = [item(1, "cloud:2")]
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), [d], sender=snd, client=FakeClient(ConnectionError("network down")))
    assert statuses(r) == {"d": ("daily", "waiting", 0)}
    assert live.issues() == [] and delivered(live, "d") == {}
    assert r.status == "partial"
    (alert,) = r.alerts
    assert (alert.source_id, alert.kind) == ("claude", "enrichment")
    assert alert.detail.startswith("Summaries unavailable for 1 item: Claude API error")
    assert snd.to() == [[ADMIN]] and "Summaries unavailable" in snd.sent[0]["text"]
    # a later run scores it and sends
    r2 = go(tmp_path, live, at(SUN, 9, 0), [d], sender=snd)
    assert statuses(r2) == {"d": ("daily", "sent", 1)} and r2.status == "ok"


def test_some_scored_items_are_sent_while_others_wait(tmp_path, live):
    now = at(SUN)
    d = sub("d", "daily", ("cloud",))
    adopt(live, "d", now - timedelta(days=30))
    seed(live, now - timedelta(hours=3), item(1, "cloud:2"))
    seed(live, now - timedelta(hours=2), item(2, "cloud:3"), scored=False)
    r = go(tmp_path, live, now, [d], sources=(), client=FakeClient(ConnectionError("down")))
    assert statuses(r) == {"d": ("daily", "sent", 1)}
    assert delivered(live, "d") == {1: 1}  # the unscored one stays pending


# ---------------------------------------------------------------- dry runs


def test_dry_run_on_live_db_records_nothing(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:2")]
    r = go(tmp_path, live, at(SUN), [sub("d", "daily")], mode="dry-run")
    assert statuses(r) == {"d": ("welcome", "dry-run", 1)}
    assert r.issues[0].html_path.exists()
    assert live.issues() == [] and live.sends() == [] and delivered(live, "d") == {}
    assert live.get_shared([feed["s"][0].url], TAXONOMY.version)  # the scores are cached though
    assert r.stats["delivery"]["dry_run"] == 1 and r.stats["delivery"]["sent"] == 0


def test_dry_run_on_dry_run_db_records_dry_run_issues(tmp_path, drydb, feed):
    feed["s"] = [item(1, "cloud:2")]
    d, e = sub("d", "daily"), sub("e", "daily", ("sas-ram",))
    adopt(drydb, "e", at(SUN) - timedelta(days=5))
    r = go(tmp_path, drydb, at(SUN), [d, e], mode="dry-run")
    assert statuses(r) == {"d": ("welcome", "dry-run", 1), "e": ("daily", "empty", 0)}
    assert [(i.profile_id, i.status) for i in drydb.issues()] == [("d", "dry-run"), ("e", "empty")]
    assert delivered(drydb, "d") == {1: 1}
    assert [s.profile_id for s in drydb.sends()] == ["e"]  # only adopt()'s row: dry runs send nothing
    assert go(tmp_path, drydb, at(SUN, 9, 0), [d, e], mode="dry-run").issues == []  # period decided


def test_dry_run_writes_the_admin_report_instead_of_sending(tmp_path, drydb):
    bad = SourceConfig(id="bad", name="Bad feed", type=Down.type)
    r = go(tmp_path, drydb, at(SUN), LoadResult((), ("subscriber u9: cadence must be one of ...",)),
           mode="dry-run", sources=(SRC, bad))
    assert r.admin["status"] == "written" and r.status == "partial"
    text = Path(r.admin["text_path"]).read_text()
    assert "Could not fetch Bad feed" in text and "subscriber u9" in text
    assert Path(r.admin["html_path"]).name == "admin.html"


# ---------------------------------------------------------------- preview


@pytest.mark.parametrize("key", ["w", "uid-w", "W@Example.com"])
def test_preview_goes_only_to_the_admin(tmp_path, live, feed, key):
    feed["s"] = [item(1, "cloud:2")]
    w = sub("w", "weekly")
    snd = FakeSender()
    r = go(tmp_path, live, at(date(2026, 11, 13)), [w], mode="preview", sender=snd, preview_as=key)  # a Friday
    assert r.status == "ok" and r.issues == []
    p = r.preview
    assert (p.profile_id, p.kind, p.status, p.n_shown) == ("w", "welcome", "preview", 1)
    assert snd.to() == [[ADMIN]]
    assert snd.sent[0]["subject"] == PREVIEW_PREFIX + "Welcome to the SAS digest · 1 pick" == p.subject
    assert [(s.profile_id, s.kind, s.recipients_count) for s in live.sends()] == [("w", "preview", 1)]
    assert live.issues() == [] and delivered(live, "w") == {}
    assert live.is_new_subscriber("w")  # a preview does not count


def test_preview_of_an_existing_reader_uses_its_cadence_even_if_already_sent(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:2")]
    w = sub("w", "weekly")
    go(tmp_path, live, at(SUN), [w])  # the welcome went out
    r = go(tmp_path, live, at(SUN, 9, 0), [w], mode="preview", preview_as="w")
    assert (r.preview.kind, r.preview.n_shown) == ("weekly", 0)  # already delivered


def test_preview_unknown_subscriber_fails_without_echoing(tmp_path, live):
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), [sub("w", "weekly")], mode="preview", sender=snd,
           preview_as="nobody@example.org")
    assert r.status == "failed" and "nobody" not in r.error and "matches" in r.error
    assert snd.sent == [] and live.sends() == []


def test_find_subscriber():
    a = sub("a", "daily", email="Ann.Lee@Example.com")
    assert find_subscriber([a], "ann.lee@example.COM") is a
    assert find_subscriber([a], " uid-a ") is a and find_subscriber([a], "A") is a
    assert find_subscriber([a], "") is None and find_subscriber([a], "b") is None


# ---------------------------------------------------------------- deadline, recording failures


def test_deadline_defers_the_remaining_sends(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:2")]
    subs = [sub(p, "daily") for p in ("a", "b", "c")]
    tick = {"t": 0.0}

    class Slow(FakeSender):
        def send(self, *a):
            tick["t"] += 10.0  # every message takes 10 s
            return super().send(*a)

    snd = Slow()
    r = go(tmp_path, live, at(SUN), subs, sender=snd, deadline=5.0, clock=lambda: tick["t"])
    assert statuses(r) == {"a": ("welcome", "sent", 1), "b": ("welcome", "deferred", 1),
                           "c": ("welcome", "deferred", 1)}
    assert [i.profile_id for i in live.issues()] == ["a"] and delivered(live, "b") == {}
    assert snd.to() == [["a@example.com"], [ADMIN]]  # the admin still hears about it
    assert r.status == "partial" and r.stats["delivery"]["deferred"] == 2
    assert "2 deferred" in snd.sent[-1]["text"]
    # the next run catches up
    r2 = go(tmp_path, live, at(SUN, 8, 0), subs, sender=FakeSender())
    assert statuses(r2) == {"b": ("welcome", "sent", 1), "c": ("welcome", "sent", 1)}


def test_recording_failure_after_send_is_reported(tmp_path, live, feed, monkeypatch):
    feed["s"] = [item(1, "cloud:2")]
    real = Store.record_issue

    def flaky(self, issue: IssueRecord, **kw):
        if issue.profile_id == "a":
            raise sqlite3.OperationalError("disk I/O error")
        return real(self, issue, **kw)

    monkeypatch.setattr(Store, "record_issue", flaky)
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), [sub("a", "daily"), sub("b", "daily")], sender=snd)
    a = r.issues[0]
    assert a.status == "failed" and a.message_id == "<msg-1@mail.fake>"
    assert a.error.startswith("sent as <msg-1@mail.fake> but recording failed: OperationalError")
    assert r.issues[1].status == "sent" and r.status == "partial"
    assert "recording failed" in snd.sent[-1]["text"] and snd.to()[-1] == [ADMIN]


def test_every_send_failing_fails_the_run(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:2")]
    subs = [sub("a", "daily"), sub("b", "daily")]
    snd = FakeSender(fail_for=[s.email for s in subs])
    r = go(tmp_path, live, at(SUN), subs, sender=snd)
    assert r.status == "failed" and r.stats["delivery"]["failed"] == 2
    assert snd.to() == [[ADMIN]]


def test_failed_admin_email_after_failed_sends_fails_the_run(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:2")]
    snd = FakeSender(fail_for=["b@example.com", ADMIN])
    r = go(tmp_path, live, at(SUN), [sub("a", "daily"), sub("b", "daily")], sender=snd)
    assert r.admin["status"] == "failed" and r.status == "failed"
    assert ADMIN not in r.admin["error"]


# ---------------------------------------------------------------- the admin email


def test_admin_alerts_go_out_once_per_local_day(tmp_path, live):
    bad = SourceConfig(id="bad", name="Bad feed", type=Down.type)
    snd = FakeSender()
    r1 = go(tmp_path, live, at(SUN), [], sender=snd, sources=(SRC, bad))
    assert r1.admin["status"] == "sent" and snd.to() == [[ADMIN]]
    assert "Could not fetch Bad feed" in snd.sent[0]["text"]
    r2 = go(tmp_path, live, at(SUN, 11, 0), [], sender=snd, sources=(SRC, bad))
    assert r2.admin["status"] == "skipped" and len(snd.sent) == 1
    r3 = go(tmp_path, live, at(MON), [], sender=snd, sources=(SRC, bad))
    assert r3.admin["status"] == "sent" and len(snd.sent) == 2


def test_collect_only_send_run_still_reports_alerts(tmp_path, live):
    bad = SourceConfig(id="bad", name="Bad feed", type=Down.type)
    snd = FakeSender()
    r = go(tmp_path, live, at(date(2026, 11, 13)), None, sender=snd, sources=(SRC, bad), deliver=False)
    assert r.stats["delivery"]["delivered"] is False and snd.to() == [[ADMIN]]


def test_subscriber_load_error_fails_a_send_run_and_tells_the_admin(tmp_path, live):
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), LoadResult((), (), error="cannot read subs.yaml: No such file"), sender=snd)
    assert r.status == "failed" and "could not read the subscribers" in r.error
    assert snd.to() == [[ADMIN]] and "cannot read subs.yaml" in snd.sent[0]["text"]


def test_no_delivery_on_friday_or_when_not_asked(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:2")]
    snd = FakeSender()
    fri = go(tmp_path, live, at(date(2026, 11, 13)), [sub("d", "daily")], sender=snd)
    assert fri.issues == [] and fri.stats["delivery"]["send_day"] is False and snd.sent == []
    sun = go(tmp_path, live, at(SUN), [sub("d", "daily")], sender=snd, deliver=False)
    assert sun.issues == [] and sun.stats["delivery"]["delivered"] is False and snd.sent == []


# ---------------------------------------------------------------- three weeks on a dry-run DB


def test_three_week_calendar_on_a_dry_run_db(tmp_path, drydb, feed):
    """Sat 24 Oct .. Sat 14 Nov 2026, one run a day at 07:10 local (none on Sun 8 Nov). Crosses
    the switch to winter time (Sun 25 Oct) and the first Sunday of November (1 Nov)."""
    signup = at(date(2026, 10, 24), 10, 0)  # Saturday, after that day's run
    subs = [sub("dd", "daily", ("cloud",), created=signup),
            sub("ww", "weekly", ("sas-language",), created=signup),
            sub("mm", "monthly", ("fraud-risk-compliance",), created=signup)]
    first = date(2026, 10, 24)
    reports = {}
    n = 0
    for k in range(22):
        day = first + timedelta(days=k)
        for tag in ("cloud:2", "sas-language:2", "fraud-risk-compliance:2"):  # new items every day
            n += 1
            feed.setdefault("s", []).append(item(n, tag, published=at(day, 6, 0)))
        if day == date(2026, 11, 8):
            continue  # this Sunday's run never happened
        reports[day] = go(tmp_path, drydb, at(day), subs, mode="dry-run")
        assert reports[day].status == "ok", day

    def decided(pid):
        return [(schedule.local_date(i.decided_at).isoformat(), i.kind, i.period_key) for i in drydb.issues(pid)]

    sends_daily = [date(2026, 10, d) for d in (26, 27, 28, 29)] + [date(2026, 11, d) for d in (1, 2, 3, 4, 5, 9, 10, 11, 12)]
    assert decided("dd") == [("2026-10-25", "welcome", "d:2026-10-25")] + [
        (d.isoformat(), "daily", f"d:{d.isoformat()}") for d in sends_daily]
    assert decided("ww") == [("2026-10-25", "welcome", "w:2026-10-25"), ("2026-11-01", "weekly", "w:2026-11-01"),
                             ("2026-11-09", "weekly", "w:2026-11-08")]  # Monday catch-up
    assert decided("mm") == [("2026-10-25", "welcome", "m:2026-10-04"), ("2026-11-01", "monthly", "m:2026-11-01")]
    assert all(i.status == "dry-run" and i.n_shown >= 1 for i in drydb.issues())
    # nothing on Fri/Sat
    for day in (date(2026, 10, 24), date(2026, 10, 30), date(2026, 10, 31), date(2026, 11, 6), date(2026, 11, 7)):
        assert reports[day].issues == [] and reports[day].stats["delivery"]["send_day"] is False
    # Sunday's daily covers Fri + Sat + Sun; every item reached each subscriber once
    sun = {r.profile_id: r for r in reports[date(2026, 11, 1)].issues}
    assert sun["dd"].n_shown == 3 and sun["dd"].subject == "SAS digest · Sun 1 Nov · 3 new"
    # one source: the per-source caps (weekly 4, monthly 6) cut the rest, marked delivered unshown
    assert sun["ww"].subject == "SAS weekly digest · week of 25 Oct · 4 new"
    assert sun["mm"].subject == "SAS monthly digest · October · 6 new"
    assert sun["dd"].html_path.parent.name == f"2026-11-01-r{reports[date(2026, 11, 1)].run_id}"
    welcome_dd = reports[date(2026, 10, 25)].issues[0]
    assert (welcome_dd.kind, welcome_dd.n_shown) == ("welcome", 2)  # Sat's item (before sign-up) + Sun's
    rows = drydb._conn.execute("SELECT profile_id, COUNT(*) AS n FROM deliveries GROUP BY profile_id").fetchall()
    assert {r["profile_id"]: r["n"] for r in rows} == {"dd": 20, "ww": 17, "mm": 9}


# ---------------------------------------------------------------- robustness


def test_a_crash_building_one_issue_is_scrubbed_and_the_others_still_go(tmp_path, live, feed, monkeypatch, caplog):
    import digest.deliver as deliver

    feed["s"] = [item(1, "cloud:2")]
    real = deliver.render_issue
    a, b = sub("a", "daily"), sub("b", "daily")

    def render(issue):
        if issue.kind == "welcome" and not hasattr(render, "done"):
            render.done = True
            raise RuntimeError(f"template exploded near {a.email}")
        return real(issue)

    monkeypatch.setattr(deliver, "render_issue", render)
    snd = FakeSender()
    with caplog.at_level("DEBUG"):
        r = go(tmp_path, live, at(SUN), [a, b], sender=snd)
    assert statuses(r) == {"a": ("welcome", "failed", 0), "b": ("welcome", "sent", 1)}
    assert r.issues[0].error == "RuntimeError: template exploded near <recipient>"
    assert a.email not in caplog.text and "Traceback" in caplog.text
    assert snd.to() == [[b.email], [ADMIN]]


class FakeSMTP:
    """Just enough of smtplib.SMTP for SmtpSender: counts connections and messages."""

    connections: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None):
        self.messages = []
        FakeSMTP.connections.append(self)

    def ehlo(self):
        return 250, b"ok"

    def starttls(self, context=None):
        return 220, b"ready"

    def login(self, user, password):
        return 235, b"ok"

    def noop(self):
        return 250, b"ok"

    def send_message(self, msg, from_addr=None, to_addrs=None):
        self.messages.append((msg["To"], msg["Subject"], msg["Auto-Submitted"]))
        return {}

    def quit(self):
        return 221, b"bye"

    def close(self):
        pass


def test_one_smtp_session_for_every_message(tmp_path, live, feed):
    from digest.send import SmtpSender

    FakeSMTP.connections.clear()
    feed["s"] = [item(1, "cloud:2"), item(2, "sas-language:2")]
    bad = SourceConfig(id="bad", name="Bad feed", type=Down.type)
    sender = SmtpSender("smtp.test", 587, "digest@mail.test", "pw-not-real", smtp_factory=FakeSMTP)
    r = go(tmp_path, live, at(SUN), [sub("a", "daily"), sub("b", "weekly", ("sas-language",))],
           sender=sender, sources=(SRC, bad))
    assert [i.status for i in r.issues] == ["sent", "sent"] and r.admin["status"] == "sent"
    (conn,) = FakeSMTP.connections  # logged in once
    assert [m[0] for m in conn.messages] == ["a@example.com", "b@example.com", ADMIN]
    assert all(m[2] == "auto-generated" for m in conn.messages)
    assert [s.message_id for s in live.sends()] == [i.message_id for i in r.issues] + [r.admin["message_id"]]


# ---------------------------------------------------------------- the issue's language

from dataclasses import replace  # noqa: E402

from digest.deliver import build_issue  # noqa: E402
from digest.select import Pick, Selection  # noqa: E402

WEEKLY = schedule.IssueSpec("weekly", "w:2026-11-08", "the week", datetime(2026, 10, 25, tzinfo=UTC),
                            schedule.RULES["weekly"])
NAMES = {"s": "Source S"}


def pick_of(it: RawItem, score: int = 3, group_id: str | None = None, **he) -> Pick:
    """A pick of ``it`` (tagged as in item()), its shared row with the Hebrew texts in ``he``."""
    sh = replace(shared(it, at(SUN)), **he)
    return Pick(it, sh, score, group_id or sh.group_id)


def issue_for(subscriber: Subscriber, *picks: Pick):
    return build_issue(subscriber, WEEKLY, Selection(tuple(picks), (), 0, 0), TAXONOMY, NAMES, SUN, ADMIN)


def test_a_hebrew_issue_uses_the_hebrew_text_and_falls_back_to_english():
    a = pick_of(item(1, "cloud:3"), description_he="על Item 1.", reason_he="למה Item 1")
    b = pick_of(item(2, "sas-ram:2"), score=2)  # scored before Hebrew: no Hebrew text
    c = pick_of(item(3, "sas-ram:3"), description_he="על Item 3.")  # only one of the two
    he = replace(sub("h1", "weekly", ("ai-agents", "cloud")), lang="he")
    issue = issue_for(he, a, b, c)
    assert issue.lang == "he"
    one, two, three = issue.items
    assert (one.description, one.reason) == ("על Item 1.", "למה Item 1")
    assert (two.description, two.reason) == ("About [sas-ram:2] Item 2.", "Why [sas-ram:2] Item 2")
    assert (three.description, three.reason) == ("על Item 3.", "Why [sas-ram:3] Item 3")
    cloud_group = TAXONOMY.group_of("cloud")
    assert [i.group_label for i in issue.items] == [
        cloud_group.label_he, TAXONOMY.group("ai-agents").label_he, TAXONOMY.group("ai-agents").label_he]
    # titles, sources and authors stay as written
    assert [(i.title, i.source_name, i.author) for i in issue.items] == [
        (p.item.title, "Source S", "Ann") for p in (a, b, c)]
    assert not any(i.is_other for i in issue.items)
    assert issue.topic_labels == (TAXONOMY.group("ai-agents").label_he, TAXONOMY.topic("cloud").label_he)
    assert issue.topic_labels == tuple(TAXONOMY.summarize(he.choices, "he"))


def test_an_english_issue_is_unchanged_by_the_hebrew_text():
    a = pick_of(item(1, "cloud:3"), description_he="על Item 1.", reason_he="למה Item 1")
    en = sub("e1", "weekly", ("ai-agents", "cloud"))
    assert en.lang == "en"
    issue = issue_for(en, a)
    assert issue.lang == "en"
    (one,) = issue.items
    assert (one.description, one.reason) == ("About [cloud:3] Item 1.", "Why [cloud:3] Item 1")
    assert one.group_label == TAXONOMY.group_of("cloud").label and one.is_other is False
    assert issue.topic_labels == ("AI agents", TAXONOMY.topic("cloud").label)


@pytest.mark.parametrize("lang", ["en", "he"])
def test_is_other_marks_the_catch_all_group(lang):
    other = TAXONOMY.group(OTHER_GROUP)
    it = item(1, "cloud:3")
    reader = replace(sub("x1", "weekly", ("cloud",)), lang=lang)
    picks = (
        pick_of(it),  # an ordinary group
        pick_of(it, group_id=OTHER_GROUP),
        pick_of(it, group_id="since-removed", group_label=""),  # unknown, no stored label: Other
        pick_of(it, group_id="since-removed", group_label="Old label"),  # unknown: its stored label
    )
    got = [(i.group_label, i.is_other) for i in issue_for(reader, *picks).items]
    assert got == [(TAXONOMY.group_of("cloud").label_for(lang), False), (other.label_for(lang), True),
                   (other.label_for(lang), True), ("Old label", False)]


def test_the_hebrew_text_is_scored_stored_and_reaches_a_hebrew_reader(tmp_path, drydb, feed, monkeypatch):
    from digest import deliver

    built = []
    real = deliver.build_issue
    monkeypatch.setattr(deliver, "build_issue", lambda *a, **kw: built.append(real(*a, **kw)) or built[-1])
    feed["s"] = [item(1, "cloud:3")]
    he = replace(sub("h1", "daily", ("cloud",)), lang="he")
    r = go(tmp_path, drydb, at(SUN), [he], mode="dry-run")
    assert statuses(r) == {"h1": ("welcome", "dry-run", 1)}
    url = item(1, "cloud:3").url
    row = drydb.get_shared([url])[url]
    assert (row.description_he, row.reason_he) == ("על [cloud:3] Item 1.", "למה [cloud:3] Item 1")
    (issue,) = built
    assert issue.lang == "he" and issue.items[0].description == "על [cloud:3] Item 1."


# ---------------------------------------------------------------- subscription changes in the admin email


def admin_sent_at(store, when: datetime) -> None:
    """An admin email that went out at ``when`` (the subscription changes' cut-off)."""
    run = store.start_run(when, dry_run=False, mode="send")
    store.record_send(SendRecord(run, ADMIN_PROFILE_ID, "send", when, "<adm@mail.fake>", 1, "SAS digest health"))
    store.finish_run(run, when, "ok", {})


def test_admin_email_lists_the_changes_since_the_last_admin_email_by_address(tmp_path, live, caplog):
    last = at(SUN) - timedelta(days=2)  # Fri 6 Nov 07:10 local
    admin_sent_at(live, last)
    long_ago = last - timedelta(days=30)
    edited = replace(sub("edited", "weekly", ("cloud", "sas-language"), created=long_ago, email="Edit.Ed@Example.com"),
                     updated_at=last + timedelta(hours=3), lang="he")
    quiet = replace(sub("quiet", "daily", created=long_ago), updated_at=last - timedelta(hours=1))
    new = sub("new", "monthly", created=last + timedelta(days=1))
    gone = InactiveRecord("uid-gone", "gone@example.org", last + timedelta(hours=5))
    loaded = LoadResult((sub("old", "daily", created=long_ago), edited, quiet, new), inactive=(gone,))
    snd = FakeSender()
    with caplog.at_level("DEBUG"):
        r = go(tmp_path, live, at(SUN), loaded, sender=snd, deliver=False)

    # a change list alone is reason enough for the admin email; it goes to the admin only
    assert r.admin["status"] == "sent" and snd.to() == [[ADMIN]] and r.status == "ok"
    mail = snd.sent[0]
    assert mail["subject"] == "SAS digest health · Sun 8 Nov · 0 issues · 3 subscription changes" == r.admin["subject"]
    lines = [
        "Fri 6 Nov 10:10 · Updated settings: Edit.Ed@Example.com (weekly, Hebrew; topics: cloud, sas-language)",
        "Fri 6 Nov 12:10 · Cancelled: gone@example.org",
        "Sat 7 Nov 07:10 · New subscriber: new@example.com (monthly, English; topics: cloud)",
    ]
    for out in (mail["html"], flat(mail["text"])):
        assert [out.index(ln) for ln in lines] == sorted(out.index(ln) for ln in lines)  # oldest first
    assert "Subscription changes since Fri 6 Nov 07:10" in mail["html"]
    assert "SUBSCRIPTION CHANGES SINCE FRI 6 NOV 07:10" in mail["text"]
    assert "old@example.com" not in mail["html"] and "quiet@example.com" not in mail["html"]

    # the addresses reach nothing else: out/ files, the DB, run stats, the run log, the logs
    addresses = [edited.email, gone.email, new.email]

    def leaks(blob: str) -> list[str]:
        return [a for a in addresses if a.lower() in blob.lower()]

    html, text = Path(r.admin["html_path"]).read_text(), Path(r.admin["text_path"]).read_text()
    assert leaks(html + text) == []
    assert SUBSCRIBER_PLACEHOLDER == "SUBSCRIBER_EMAIL"
    assert f"Cancelled: {SUBSCRIBER_PLACEHOLDER}" in text and f"Cancelled: {SUBSCRIBER_PLACEHOLDER}" in html
    assert flat(text) == flat(scrub_all(mail["text"], addresses))
    assert leaks((tmp_path / "digest.db").read_bytes().decode("latin-1")) == []
    assert leaks(json.dumps(r.stats)) == [] and leaks((tmp_path / "logs" / "runs.jsonl").read_text()) == []
    assert leaks(caplog.text) == [] and "3 subscription change(s)" in caplog.text
    assert leaks(repr(r)) == []


def scrub_all(text: str, addresses) -> str:
    for a in addresses:
        text = text.replace(a, SUBSCRIBER_PLACEHOLDER)
    return text


def test_without_an_earlier_admin_email_the_dry_run_lists_the_last_7_days_scrubbed(tmp_path, drydb):
    assert CHANGES_FALLBACK == timedelta(days=7)
    recent = sub("recent", "daily", created=at(SUN) - timedelta(days=6))
    older = sub("older", "daily", created=at(SUN) - timedelta(days=8))
    r = go(tmp_path, drydb, at(SUN), LoadResult((recent, older)), mode="dry-run", deliver=False)
    assert r.admin["status"] == "written"
    text = Path(r.admin["text_path"]).read_text()
    assert "SUBSCRIPTION CHANGES SINCE SUN 1 NOV 07:10" in text
    assert f"Mon 2 Nov 07:10 · New subscriber: {SUBSCRIBER_PLACEHOLDER} (daily, English; topics: cloud)" in flat(text)
    assert text.count("New subscriber") == 1
    assert "@example.com" not in text and "@example.com" not in Path(r.admin["html_path"]).read_text()


def test_changes_wait_for_an_admin_email_that_actually_went_out(tmp_path, live):
    new = sub("new", "daily", created=at(SUN) - timedelta(days=1))
    snd = FakeSender(fail_for=[ADMIN])
    r1 = go(tmp_path, live, at(SUN), [new], sender=snd, deliver=False)
    assert r1.admin["status"] == "failed" and new.email not in r1.admin["error"]
    # the failed one recorded nothing, so the next one still lists the change
    snd.fail_for.clear()
    r2 = go(tmp_path, live, at(SUN, 8, 0), [new], sender=snd, deliver=False)
    assert r2.admin["status"] == "sent" and "New subscriber: new@example.com" in snd.sent[-1]["html"]
    # a change after today's admin email waits for tomorrow's (at most one a day)
    later = sub("later", "weekly", created=at(SUN, 9, 0))
    r3 = go(tmp_path, live, at(SUN, 10, 0), [new, later], sender=snd, deliver=False)
    assert r3.admin["status"] == "skipped" and len(snd.sent) == 1
    r4 = go(tmp_path, live, at(MON), [new, later], sender=snd, deliver=False)
    assert r4.admin["status"] == "sent" and snd.sent[-1]["subject"].endswith(" · 0 issues · 1 subscription change")
    assert "later@example.com" in snd.sent[-1]["html"] and "new@example.com" not in snd.sent[-1]["html"]
    # nothing changed since: nothing to report
    r5 = go(tmp_path, live, at(date(2026, 11, 10)), [new, later], sender=snd, deliver=False)
    assert r5.admin is None and len(snd.sent) == 2


def test_a_change_made_while_the_admin_run_was_going_is_listed_next_time(tmp_path, live):
    started = at(SUN) - timedelta(days=1)
    run = live.start_run(started, dry_run=False, mode="send")
    sent = started + timedelta(minutes=12)  # the subscribers were read at the start
    live.record_send(SendRecord(run, ADMIN_PROFILE_ID, "send", sent, "<adm@mail.fake>", 1, "SAS digest health"))
    live.finish_run(run, sent, "ok", {})
    assert changes_cutoff(live, at(SUN)) == started
    during = sub("during", "daily", created=started + timedelta(minutes=5))
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), [during], sender=snd, deliver=False)
    assert r.admin["status"] == "sent" and "New subscriber: during@example.com" in snd.sent[0]["html"]


def test_inactive_records_are_reported_but_never_sent_to(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:2")]
    a = sub("a", "daily")
    gone = InactiveRecord("uid-gone", "gone@example.org", at(SUN) - timedelta(hours=10))
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), LoadResult((a,), inactive=(gone,)), sender=snd)
    assert statuses(r) == {"a": ("welcome", "sent", 1)}
    assert snd.to() == [[a.email], [ADMIN]] and r.stats["delivery"]["subscribers"] == 1
    assert "Cancelled: gone@example.org" in snd.sent[-1]["html"]
    assert "gone@example.org" not in snd.sent[0]["html"] + snd.sent[0]["text"]


def test_a_preview_shows_the_subscription_link_and_builds_no_admin_email(tmp_path, live, feed):
    feed["s"] = [item(1, "cloud:2")]
    w = replace(sub("w", "weekly", created=at(SUN) - timedelta(days=1)), lang="he")
    snd = FakeSender()
    r = go(tmp_path, live, at(SUN), [w], mode="preview", sender=snd, preview_as="w")
    assert snd.to() == [[ADMIN]] and r.admin is None
    assert 'href="https://sas-digest-subscribe.web.app"' in snd.sent[0]["html"]
    assert "https://sas-digest-subscribe.web.app" in snd.sent[0]["text"].splitlines()
