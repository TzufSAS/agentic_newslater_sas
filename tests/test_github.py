from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from digest.sources import base, github
from digest.sources.base import SNIPPET_MAX, SourceConfig, run_fetcher
from digest.urls import canonicalize_url

FIX = Path(__file__).parent / "fixtures" / "github"
SINCE = datetime(2026, 10, 11, tzinfo=timezone.utc)


def load(name: str):
    return json.loads((FIX / name).read_text())


def src(**extra) -> SourceConfig:
    return SourceConfig(id="gh", name="GH", type="github_org_commits", org="sassoftware", **extra)


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else []
        self.headers = headers or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)


class FakeGithub:
    """Stands in for requests.get. ``commits`` maps repo name -> list | Resp | Exception."""

    def __init__(self, repos=None, commits=None, repo_pages=None):
        self.repos = load("repos.json") if repos is None else repos
        self.commits = commits if commits is not None else {
            "alpha": load("commits_alpha.json"),
            "epsilon": load("commits_epsilon.json"),
        }
        self.calls: list[tuple[str, dict, dict]] = []

    def __call__(self, url, params=None, headers=None, timeout=None):
        assert timeout == 30
        path = url.removeprefix(github.API)
        self.calls.append((path, dict(params or {}), dict(headers or {})))
        if path == "/orgs/sassoftware/repos":
            per, page = params["per_page"], params["page"]
            return Resp(body=self.repos[(page - 1) * per : page * per])
        if path.startswith("/repos/sassoftware/") and path.endswith("/commits"):
            name = path.split("/")[3]
            value = self.commits.get(name, [])
            if isinstance(value, Exception):
                raise value
            return value if isinstance(value, Resp) else Resp(body=value)
        raise AssertionError(f"unexpected request {path}")

    def paths(self):
        return [c[0] for c in self.calls]


NOW = datetime(2026, 10, 14, 4, 10, tzinfo=timezone.utc)  # like the daily ~04:10Z run


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setattr(github, "_utcnow", lambda: NOW)


def fetch(fake, monkeypatch, since=SINCE, **extra):
    monkeypatch.setattr(requests, "get", fake)
    return run_fetcher(src(**extra), since)


def test_registered():
    assert base.FETCHERS["github_org_commits"].type == "github_org_commits"


def test_basic_run_headers_and_filtering(monkeypatch):
    fake = FakeGithub()
    res = fetch(fake, monkeypatch)
    assert res.ok and not res.warnings
    # alpha: two days after bot/merge filtering; epsilon: one day (newest first)
    assert [i.title for i in res.items] == [
        "alpha: 2 commits on 2026-10-13",
        "alpha: 1 commit on 2026-10-12",
        "epsilon: 1 commit on 2026-10-12",
    ]
    # skipped without any commits request: archived, fork, empty, older than since
    fetched = [p.split("/")[3] for p in fake.paths() if p.endswith("/commits")]
    assert sorted(fetched) == ["Sas-Internal", "alpha", "epsilon"]
    path, params, headers = fake.calls[1]
    assert headers["Authorization"] == "Bearer test-token"
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert headers["User-Agent"]
    assert params == {"sha": "main", "since": "2026-10-11T00:00:00Z", "until": "2026-10-14T00:00:00Z", "per_page": 100, "page": 1}
    assert fake.calls[0][1] == {"type": "public", "sort": "pushed", "direction": "desc", "per_page": 100, "page": 1}
    # only list endpoints
    assert all(p == "/orgs/sassoftware/repos" or p.endswith("/commits") for p in fake.paths())


def test_exclude_forks_archived_options(monkeypatch):
    fake = FakeGithub()
    fetch(fake, monkeypatch, exclude_repos=["sas-internal"])
    fetched = {p.split("/")[3] for p in fake.paths() if p.endswith("/commits")}
    assert fetched == {"alpha", "epsilon"}

    fake = FakeGithub()
    fetch(fake, monkeypatch, exclude_repos=["sas-internal"], include_forks=True, include_archived=True)
    fetched = {p.split("/")[3] for p in fake.paths() if p.endswith("/commits")}
    assert fetched == {"alpha", "epsilon", "beta-archived", "gamma-fork"}


def test_default_branch_used(monkeypatch):
    fake = FakeGithub()
    fetch(fake, monkeypatch)
    eps = [c for c in fake.calls if c[0].endswith("/epsilon/commits")][0]
    assert eps[1]["sha"] == "develop"


def test_pagination_stops_on_pushed_before_since(monkeypatch):
    monkeypatch.setattr(github, "PER_PAGE", 3)
    fake = FakeGithub()
    fetch(fake, monkeypatch)
    pages = [c[1]["page"] for c in fake.calls if c[0] == "/orgs/sassoftware/repos"]
    # repos 1-3 (page 1), 4-6 (page 2: empty-repo is skipped), 7 = old-repo on page 3 -> stop; no page 4
    assert pages == [1, 2, 3]
    assert not any("zeta-never-fetched" in p for p in fake.paths())


def test_pagination_stops_when_page_not_full(monkeypatch):
    fake = FakeGithub(repos=load("repos.json")[:2])
    fetch(fake, monkeypatch, include_archived=True)
    assert [c[1]["page"] for c in fake.calls if c[0] == "/orgs/sassoftware/repos"] == [1]


def test_bot_and_merge_filtering(monkeypatch):
    res = fetch(FakeGithub(), monkeypatch)
    alpha = {i.title.split(" on ")[1]: i for i in res.items if i.title.startswith("alpha")}
    text13, text12 = alpha["2026-10-13"].snippet, alpha["2026-10-12"].snippet
    assert "Fix flaky test" in text13 and "Add CAS action docs" in text13
    assert "Bump lib" not in text13  # dependabot[bot]
    assert "Merge remote-tracking" not in text13  # message-based merge (single parent, no PR header)
    assert "Update README" in text12
    for gone in ("Resolve conflicts", "renovate", "Merge branch", "ci: update workflow"):
        assert gone not in text12


def test_repo_with_only_filtered_commits_gives_no_item(monkeypatch):
    only_bots = [c for c in load("commits_alpha.json") if c["sha"] in ("a5", "a4", "a2")]
    res = fetch(FakeGithub(commits={"alpha": only_bots}), monkeypatch)
    assert res.ok and res.items == []


def test_item_fields(monkeypatch):
    res = fetch(FakeGithub(), monkeypatch)
    a13 = next(i for i in res.items if i.title == "alpha: 2 commits on 2026-10-13")
    assert a13.source_id == "gh"
    assert a13.published_at == datetime(2026, 10, 13, 14, 0, tzinfo=timezone.utc)
    assert a13.published_at.utcoffset() == timedelta(0)
    assert a13.author == "Ann Dev, Bob Dev"
    assert a13.tags == ("github", "alpha", "viya", "python")
    # description (one line) then newest-first subjects only (no body)
    assert a13.snippet == "Alpha toolkit for SAS Viya users\n- Fix flaky test\n- Add CAS action docs"
    assert "long body" not in a13.snippet
    eps = next(i for i in res.items if i.title.startswith("epsilon"))
    assert eps.snippet == "Epsilon\n- Add feature with tabs"
    assert eps.author == "Eve"  # login missing; git author name used
    assert eps.tags == ("github", "epsilon")
    for i in res.items:
        assert len(i.snippet) <= SNIPPET_MAX


def test_snippet_without_description_and_truncation(monkeypatch):
    long_msgs = [
        {**load("commits_epsilon.json")[0], "sha": f"x{i}",
         "commit": {"message": "x" * 500, "author": {"name": "E", "date": f"2026-10-12T{i:02d}:00:00Z"},
                    "committer": {"name": "E", "date": f"2026-10-12T{i:02d}:00:00Z"}}}
        for i in range(1, 6)
    ]
    repos = [dict(load("repos.json")[0], description=None)]
    res = fetch(FakeGithub(repos=repos, commits={"alpha": long_msgs}), monkeypatch)
    snippet = res.items[0].snippet
    assert snippet.startswith("- xxx")
    assert len(snippet) <= SNIPPET_MAX
    assert snippet.splitlines()[0] == "- " + "x" * github.MAX_SUBJECT


def test_author_truncation(monkeypatch):
    repos = [load("repos.json")[0]]
    res = fetch(FakeGithub(repos=repos, commits={"alpha": load("commits_many_authors.json")}), monkeypatch)
    (item,) = res.items
    assert item.title == "alpha: 5 commits on 2026-10-13"
    assert item.author == "Dev 5, Dev 4, Dev 3 +2"  # newest first


def test_grouping_two_days_two_items_and_stable_urls(monkeypatch):
    res = fetch(FakeGithub(), monkeypatch)
    alpha = [i for i in res.items if i.title.startswith("alpha")]
    assert len(alpha) == 2
    assert len({i.url for i in alpha}) == 2
    urls = {i.url for i in res.items}
    assert len(urls) == len(res.items)

    # Next run: overlapping window, different since. A window starting mid-day-12 still sees day 13 in full
    # and day 12 partially: the repo-day URLs are identical to the first run's.
    later = fetch(FakeGithub(), monkeypatch, since=datetime(2026, 10, 12, 21, 30, tzinfo=timezone.utc))
    assert {i.url for i in later.items} <= urls
    assert {i.url for i in alpha if "2026-10-13" in i.title} <= {i.url for i in later.items}


def test_url_shape_and_canonical_stability(monkeypatch):
    res = fetch(FakeGithub(), monkeypatch)
    a13 = next(i for i in res.items if i.title == "alpha: 2 commits on 2026-10-13")
    assert canonicalize_url(a13.url) == a13.url
    parts = urlsplit(a13.url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "github.com", "/sassoftware/alpha/commits/main")
    assert parse_qs(parts.query) == {"since": ["2026-10-13T00:00:00Z"], "until": ["2026-10-13T23:59:59Z"]}
    # tracking params dropped, query order irrelevant: the non-tracking params survive canonicalization
    messy = "https://GitHub.com/sassoftware/alpha/commits/main/?until=2026-10-13T23:59:59Z&utm_source=x&since=2026-10-13T00:00:00Z"
    assert canonicalize_url(messy) == a13.url
    # different days / repos / branches never collide
    assert github.commit_url("o", "r", "main", "2026-10-13") != github.commit_url("o", "r", "main", "2026-10-14")
    assert github.commit_url("o", "r", "feature/x", "2026-10-13") == canonicalize_url(
        github.commit_url("o", "r", "feature/x", "2026-10-13")
    )


@pytest.mark.parametrize("failure,expect", [
    (requests.ConnectionError("boom"), "boom"),
    (Resp(500), "HTTP 500"),
    (Resp(404), "HTTP 404"),
])
def test_per_repo_error_fails_source_via_run_fetcher(monkeypatch, failure, expect):
    fake = FakeGithub(commits={"alpha": failure, "epsilon": load("commits_epsilon.json")})
    res = fetch(fake, monkeypatch)
    assert not res.ok and res.items == []
    assert "sassoftware/alpha" in res.error and expect in res.error


def test_empty_repo_409_is_silent(monkeypatch):
    fake = FakeGithub(commits={"alpha": Resp(409, {"message": "Git Repository is empty."}),
                               "epsilon": load("commits_epsilon.json")})
    res = fetch(fake, monkeypatch)
    assert res.ok and res.warnings == []
    assert len(res.items) == 1


@pytest.mark.parametrize("status,headers", [
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1790000000"}),
    (403, {"Retry-After": "60"}),
    (429, {}),
])
def test_rate_limit_on_commits_fails_source(monkeypatch, status, headers):
    fake = FakeGithub(commits={"alpha": Resp(status, {"message": "rate limit"}, headers)})
    res = fetch(fake, monkeypatch)
    assert not res.ok and res.items == []
    assert "GithubRateLimited" in res.error and "rate limit" in res.error


def test_rate_limit_on_repo_list_fails_source(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp(403, {}, {"X-RateLimit-Remaining": "0"}))
    res = run_fetcher(src(), SINCE)
    assert not res.ok and "rate limit" in res.error


def test_plain_403_on_repo_fails_source(monkeypatch):
    fake = FakeGithub(commits={"alpha": Resp(403, {"message": "blocked"}), "epsilon": load("commits_epsilon.json")})
    res = fetch(fake, monkeypatch)
    assert not res.ok and res.items == [] and "sassoftware/alpha" in res.error and "HTTP 403" in res.error


def test_repo_list_http_error_fails_source(monkeypatch):
    monkeypatch.setattr(requests, "get", lambda *a, **k: Resp(404, {"message": "Not Found"}))
    res = run_fetcher(src(), SINCE)
    assert not res.ok and "HTTPError" in res.error


def test_missing_org_fails_source(monkeypatch):
    s = SourceConfig(id="gh", name="GH", type="github_org_commits")
    res = run_fetcher(s, SINCE)
    assert not res.ok and "org" in res.error


def test_no_token_warns_and_sends_no_auth(monkeypatch, caplog):
    monkeypatch.delenv("GITHUB_TOKEN")
    fake = FakeGithub()
    with caplog.at_level(logging.WARNING, logger="digest.sources.github"):
        res = fetch(fake, monkeypatch)
    assert res.ok
    assert any("GITHUB_TOKEN" in r.message for r in caplog.records)
    assert all("Authorization" not in c[2] for c in fake.calls)


def test_token_not_warned(monkeypatch, caplog):
    with caplog.at_level(logging.WARNING, logger="digest.sources.github"):
        fetch(FakeGithub(), monkeypatch)
    assert not caplog.records


def test_max_repos_cap(monkeypatch):
    fake = FakeGithub()
    res = fetch(fake, monkeypatch, max_repos=1, exclude_repos=["sas-internal"])
    fetched = [p.split("/")[3] for p in fake.paths() if p.endswith("/commits")]
    assert fetched == ["alpha"]
    assert any("max_repos=1" in w for w in res.warnings)
    # cap exactly equal to the candidate count: no warning
    res = fetch(FakeGithub(), monkeypatch, max_repos=2, exclude_repos=["sas-internal"])
    assert res.warnings == []


def _c(sha, when, msg="change"):
    return {"sha": sha, "parents": [{"sha": "p"}], "author": {"login": "dev"}, "committer": {"login": "web-flow"},
            "commit": {"message": msg, "author": {"name": "Dev", "date": when}, "committer": {"name": "Dev", "date": when}}}


def _one_repo():
    return [dict(load("repos.json")[0], description=None, pushed_at="2026-10-14T03:00:00Z")]


def test_current_day_is_held_back(monkeypatch):
    commits = [
        _c("t2", "2026-10-14T03:59:00Z", "today late"),  # today: incomplete day, excluded
        _c("t1", "2026-10-14T00:00:00Z", "today midnight"),  # exactly the cutoff: excluded
        _c("y2", "2026-10-13T23:59:00Z", "yesterday last minute"),
        _c("y1", "2026-10-13T00:00:00Z", "yesterday first minute"),
    ]
    fake = FakeGithub(repos=_one_repo(), commits={"alpha": commits})  # the fake ignores `until` on purpose
    res = fetch(fake, monkeypatch)
    (item,) = res.items
    assert item.title == "alpha: 2 commits on 2026-10-13"
    assert item.snippet == "- yesterday last minute\n- yesterday first minute"
    assert item.published_at == datetime(2026, 10, 13, 23, 59, tzinfo=timezone.utc)
    commits_call = next(c for c in fake.calls if c[0].endswith("/commits"))
    assert commits_call[1]["until"] == "2026-10-14T00:00:00Z"


def test_only_today_gives_no_item(monkeypatch):
    fake = FakeGithub(repos=_one_repo(), commits={"alpha": [_c("t", "2026-10-14T03:59:00Z")]})
    assert fetch(fake, monkeypatch).items == []


def test_since_inside_current_day_makes_no_requests(monkeypatch):
    fake = FakeGithub()
    res = fetch(fake, monkeypatch, since=datetime(2026, 10, 14, 1, tzinfo=timezone.utc))
    assert res.ok and res.items == [] and fake.calls == []


class RealisticGithub(FakeGithub):
    """Honours since/until like GitHub does, so only a correct hold-back keeps today out."""

    def __call__(self, url, params=None, headers=None, timeout=None):
        resp = super().__call__(url, params, headers, timeout)
        if url.endswith("/commits"):
            lo, hi = params["since"], params.get("until", "9999")
            resp._body = [c for c in resp._body if lo <= c["commit"]["committer"]["date"] <= hi]
        return resp


def test_complete_day_reported_exactly_once_across_runs(monkeypatch):
    commits = [
        _c("d3", "2026-10-13T20:00:00Z", "late on D"),
        _c("d2", "2026-10-13T12:00:00Z", "mid D"),
        _c("d1", "2026-10-13T01:00:00Z", "early D"),
    ]

    def run(now, since):
        monkeypatch.setattr(github, "_utcnow", lambda: now)
        repos = [dict(load("repos.json")[0], description=None, pushed_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"))]
        return fetch(RealisticGithub(repos=repos, commits={"alpha": commits}), monkeypatch, since=since).items

    def at(day, hour=4, minute=10):
        return datetime(2026, 10, day, hour, minute, tzinfo=timezone.utc)

    store: set[str] = set()  # the store dedupes on url
    delivered: list = []
    # (run time, window start = last ok minus one day) for days D, D+1, D+2 with D = 2026-10-13
    for now, since in [(at(13), at(12)), (at(14), at(12)), (at(15), at(13))]:
        new = [i for i in run(now, since) if i.url not in store]
        store.update(i.url for i in new)
        delivered.append(new)

    assert delivered[0] == []  # day D: no partial item for D
    assert [(i.title, i.snippet) for i in delivered[1]] == [
        ("alpha: 3 commits on 2026-10-13", "- late on D\n- mid D\n- early D")
    ]
    assert delivered[2] == []  # overlap re-read of D: same URL, deduped, never reported twice


def _pr_merge(sha, when, number, body, login="dev", parents=2, header=None):
    msg = (header or f"Merge pull request #{number} from sassoftware/feature") + (f"\n\n{body}" if body is not None else "")
    c = _c(sha, when, msg)
    c["author"] = {"login": login}
    c["parents"] = [{"sha": f"p{i}"} for i in range(parents)]
    return c


def test_pr_merge_commit_kept_with_pr_title_subject(monkeypatch):
    commits = [
        _pr_merge("m1", "2026-10-06T10:00:00Z", 269, "\n  Add new custom step \n\nlonger description"),
        _c("b1", "2026-10-06T09:00:00Z", "branch commit inside window"),
    ]
    res = fetch(FakeGithub(repos=_one_repo(), commits={"alpha": commits}), monkeypatch,
                since=datetime(2026, 10, 5, tzinfo=timezone.utc))
    (item,) = res.items
    assert item.title == "alpha: 2 commits on 2026-10-06"
    assert item.snippet == "- PR #269: Add new custom step\n- branch commit inside window"
    assert item.published_at == datetime(2026, 10, 6, 10, 0, tzinfo=timezone.utc)


def test_pr_merge_commit_bucketed_by_its_own_date(monkeypatch):
    # branch commits are old (outside the window, never returned); the merge commit is the only trace
    commits = [_pr_merge("m1", "2026-10-12T08:00:00Z", 7, "Fix the thing")]
    res = fetch(FakeGithub(repos=_one_repo(), commits={"alpha": commits}), monkeypatch)
    (item,) = res.items
    assert item.title == "alpha: 1 commit on 2026-10-12"
    assert item.snippet == "- PR #7: Fix the thing"
    assert "2026-10-12" in item.url


def test_pr_merge_without_body_falls_back_to_header(monkeypatch):
    commits = [_pr_merge("m1", "2026-10-12T08:00:00Z", 8, None)]
    res = fetch(FakeGithub(repos=_one_repo(), commits={"alpha": commits}), monkeypatch)
    assert res.items[0].snippet == "- Merge pull request #8 from sassoftware/feature"


def test_other_merge_commits_dropped(monkeypatch):
    commits = [
        _pr_merge("m1", "2026-10-12T08:00:00Z", 0, None, header="Merge branch 'main' into feature"),
        _pr_merge("m2", "2026-10-12T07:00:00Z", 0, None, header="Merge remote-tracking branch 'origin/main'"),
        _pr_merge("m3", "2026-10-12T06:00:00Z", 0, None, header="Sync with upstream"),  # two parents, no PR header
        _pr_merge("m4", "2026-10-12T05:00:00Z", 0, None, header="Merge pull request from fork", parents=1),  # no "#N from"
    ]
    assert fetch(FakeGithub(repos=_one_repo(), commits={"alpha": commits}), monkeypatch).items == []


def test_bot_authored_pr_merge_dropped(monkeypatch):
    commits = [
        _pr_merge("m1", "2026-10-12T08:00:00Z", 9, "Bump lib", login="dependabot[bot]"),
        _pr_merge("m2", "2026-10-12T07:00:00Z", 10, "Real change"),
    ]
    res = fetch(FakeGithub(repos=_one_repo(), commits={"alpha": commits}), monkeypatch)
    assert res.items[0].snippet == "- PR #10: Real change"


def _numbered(n, day="2026-10-12"):
    # newest first, one commit a minute
    return [_c(f"c{i}", f"{day}T{(i // 60):02d}:{(i % 60):02d}:00Z", f"commit {i}") for i in reversed(range(n))]


def test_commits_paginated_across_pages(monkeypatch):
    monkeypatch.setattr(github, "PER_PAGE", 4)
    fake = FakeGithub(repos=_one_repo(), commits={})
    all_commits = _numbered(10)

    def pages(url, params=None, headers=None, timeout=None):
        if url.endswith("/commits"):
            fake.calls.append((url.removeprefix(github.API), dict(params), {}))
            return Resp(body=all_commits[(params["page"] - 1) * 4 : params["page"] * 4])
        return FakeGithub.__call__(fake, url, params, headers, timeout)

    monkeypatch.setattr(requests, "get", pages)
    res = run_fetcher(src(), SINCE)
    assert res.ok and res.warnings == []
    (item,) = res.items
    assert item.title == "alpha: 10 commits on 2026-10-12"
    pages_asked = [c[1]["page"] for c in fake.calls if c[0].endswith("/commits")]
    assert pages_asked == [1, 2, 3]  # third page is short: stop
    assert all(c[1]["per_page"] == 4 for c in fake.calls if c[0].endswith("/commits"))


def test_commit_cap_hit_warns_and_truncates(monkeypatch):
    monkeypatch.setattr(github, "PER_PAGE", 4)
    all_commits = _numbered(20)
    calls = []

    def pages(url, params=None, headers=None, timeout=None):
        if url.endswith("/commits"):
            calls.append(params["page"])
            return Resp(body=all_commits[(params["page"] - 1) * 4 : params["page"] * 4])
        return Resp(body=_one_repo())

    monkeypatch.setattr(requests, "get", pages)
    res = run_fetcher(src(max_commits_per_repo=10), SINCE)
    assert res.ok
    assert calls == [1, 2, 3]  # 12 collected >= 10: stop, no page 4
    (item,) = res.items
    assert item.title == "alpha: 10 commits on 2026-10-12"
    assert len(res.warnings) == 1 and "sassoftware/alpha" in res.warnings[0] and "max_commits_per_repo=10" in res.warnings[0]


def test_commit_cap_not_hit_no_warning(monkeypatch):
    monkeypatch.setattr(github, "PER_PAGE", 4)
    res = fetch(FakeGithub(repos=_one_repo(), commits={"alpha": _numbered(3)}), monkeypatch, max_commits_per_repo=10)
    assert res.warnings == []


def test_default_max_commits_per_repo_is_300():
    assert github.DEFAULT_MAX_COMMITS == 300
