"""GitHub organisation commit fetcher: one item per repo per UTC commit day.

Only the REST *list* endpoints are used (org repos, repo commits). File contents,
diffs and patches are never requested; Claude later sees commit message subjects only.

Dedupe / URL scheme
-------------------
The item URL is the dedupe key. The pipeline re-fetches an overlapping window every run
(``since`` = last success minus a day), so the same commits are seen again; the URL must
therefore be a pure function of (org, repo, branch, UTC commit date), never of the window
or of what was fetched:

    https://github.com/{org}/{repo}/commits/{branch}?since={D}T00:00:00Z&until={D}T23:59:59Z

It links to exactly that day's commits on GitHub, and survives ``canonicalize_url``
(non-tracking params are kept, the query is only sorted).

Hold-back of the current day
----------------------------
Only COMPLETE UTC days are reported. ``fetch`` computes ``cutoff`` = 00:00:00Z of the
current UTC day, passes it as ``until`` to the commits API and also drops any commit whose
committer date is >= cutoff. A repo-day item is therefore built only after its day is over,
from all of that day's commits, so nothing landing later the same day can be lost to the
stored-URL dedupe. Today's commits are reported by the next run (the pipeline window reaches
back to the last successful fetch minus a day, which covers the whole previous day).
Cost: a commit shows up in the digest up to ~28 h after it was made (a daily run shortly
after 00:00Z reports yesterday).

Merge commits
-------------
Repos that merge PRs with "Create a merge commit" carry the PR's work in branch commits whose
committer dates may predate the window, so the merge commit is the only reliable trace of the PR.
A commit whose message starts with ``Merge pull request #N from ...`` is therefore KEPT; its
subject becomes ``PR #N: <title>`` (the first non-empty body line; the header if there is no
body) and it is bucketed by the merge commit's own committer date. Other merge commits
(``Merge branch ...``, ``Merge remote-tracking branch ...``, any other multi-parent commit) are
dropped. Bot filtering applies to PR merges too. A PR's branch commits that fall inside the
window are kept as well (duplicate intent, accepted).

Commits are collected page by page (100 per page) up to ``max_commits_per_repo`` (default 300);
hitting the cap adds a warning naming the repo. A failed commits request for a repo (anything
except 409 empty repo) raises, so the whole source fails and its window is re-read next run.

Known limitation: a commit pushed after a run but committed earlier (committer date before the
cutoff of a day that was already reported) is not reported, because its repo-day URL is already
stored and the commit is outside any later window; it only shows up if it arrives through a PR
merge commit (which carries a fresh committer date).

Guarantees: a commit is never reported twice (its repo-day URL is stored once, built from the
complete day), and every repo-day is reported once the day is complete. The oldest day in a
window can be only partly covered (``since`` cuts it); it keeps the same stable URL.
"""
from __future__ import annotations

import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from digest.sources.base import FetchResult, RawItem, SourceConfig, register
from digest.urls import canonicalize_url

logger = logging.getLogger(__name__)

API = "https://api.github.com"
USER_AGENT = "digest-bot/0.1 (+personal daily digest)"
API_VERSION = "2022-11-28"
TIMEOUT = 30
PER_PAGE = 100  # GitHub's maximum page size; module level so tests can shrink it
MAX_AUTHORS = 3
MAX_SUBJECT = 200
BOT_NAMES = {"dependabot", "dependabot-preview", "renovate", "renovate-bot", "github-actions"}
_WS = re.compile(r"\s+")
_PR_MERGE = re.compile(r"Merge pull request #(\d+) from ")
DEFAULT_MAX_COMMITS = 300


class GithubRateLimited(RuntimeError):
    """Rate limit hit; raised so run_fetcher marks the whole source failed."""


class GithubRepoError(RuntimeError):
    """A repo's commits could not be read; raised so run_fetcher marks the whole source failed."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _one_line(text: str | None) -> str:
    return _WS.sub(" ", text or "").strip()


def _is_bot_name(name: str | None) -> bool:
    n = (name or "").strip().lower()
    return bool(n) and (n.endswith("[bot]") or n in BOT_NAMES)


def _is_bot_commit(c: dict) -> bool:
    author = c.get("author") or {}
    committer = c.get("committer") or {}
    git_author = (c.get("commit") or {}).get("author") or {}
    return any(_is_bot_name(n) for n in (author.get("login"), committer.get("login"), git_author.get("name")))


def _message(c: dict) -> str:
    return (c.get("commit") or {}).get("message") or ""


def _pr_number(c: dict) -> str | None:
    m = _PR_MERGE.match(_message(c))
    return m.group(1) if m else None


def _is_dropped_merge(c: dict) -> bool:
    """Merge commits other than PR merges (those are kept, see module docstring)."""
    if _pr_number(c):
        return False
    if len(c.get("parents") or []) > 1:
        return True
    return _message(c).startswith(("Merge pull request", "Merge branch", "Merge remote-tracking branch"))


def _subject(c: dict) -> str:
    """One-line subject: the first message line, or ``PR #N: <title>`` for a PR merge commit."""
    lines = _message(c).split("\n")
    header = _one_line(lines[0])
    number = _pr_number(c)
    if number:
        title = next((t for t in (_one_line(x) for x in lines[1:]) if t), "")
        return f"PR #{number}: {title}" if title else header
    return header


def commit_url(org: str, repo: str, branch: str, day: str) -> str:
    """Stable per-repo-per-UTC-day URL (see module docstring). ``day`` is YYYY-MM-DD."""
    raw = (
        f"https://github.com/{quote(org)}/{quote(repo)}/commits/{quote(branch, safe='/')}"
        f"?since={day}T00:00:00Z&until={day}T23:59:59Z"
    )
    return canonicalize_url(raw)


def _headers(token: str | None) -> dict[str, str]:
    h = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
        "User-Agent": USER_AGENT,
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _rate_limited(resp) -> bool:
    if resp.status_code == 429:
        return True
    if resp.status_code != 403:
        return False
    h = resp.headers or {}
    return h.get("X-RateLimit-Remaining") == "0" or "Retry-After" in h


def _raise_rate_limit(resp) -> None:
    h = resp.headers or {}
    reset = h.get("X-RateLimit-Reset")
    when = ""
    if reset and reset.isdigit():
        when = f", resets at {datetime.fromtimestamp(int(reset), tz=timezone.utc).isoformat()}"
    retry = f", retry after {h['Retry-After']}s" if h.get("Retry-After") else ""
    raise GithubRateLimited(f"GitHub API rate limit hit (HTTP {resp.status_code}{when}{retry})")


def _get(path: str, params: dict, headers: dict):
    resp = requests.get(f"{API}{path}", params=params, headers=headers, timeout=TIMEOUT)
    if _rate_limited(resp):
        _raise_rate_limit(resp)
    return resp


def _list_candidate_repos(org, since, headers, *, exclude, include_forks, include_archived, max_repos):
    """Repos pushed since ``since`` (newest push first), filtered. Returns (repos, capped)."""
    repos: list[dict] = []
    page = 1
    while True:
        resp = _get(
            f"/orgs/{quote(org)}/repos",
            {"type": "public", "sort": "pushed", "direction": "desc", "per_page": PER_PAGE, "page": page},
            headers,
        )
        resp.raise_for_status()
        batch = resp.json()
        for r in batch:
            pushed = _parse_dt(r.get("pushed_at"))
            if pushed is None:
                continue  # never pushed (empty repo)
            if pushed < since:
                return repos, False  # sorted by push time: everything after is older
            if r.get("archived") and not include_archived:
                continue
            if r.get("fork") and not include_forks:
                continue
            if (r.get("name") or "").lower() in exclude:
                continue
            if len(repos) >= max_repos:
                return repos, True
            repos.append(r)
        if len(batch) < PER_PAGE:
            return repos, False
        page += 1


def _fetch_repo_commits(org, name, branch, since, cutoff, headers, max_commits):
    """All commits of ``branch`` in [since, cutoff), newest first, paginated up to ``max_commits``.

    Returns (commits, capped). 409 (empty repository) yields no commits. Any other failure raises.
    """
    commits: list[dict] = []
    page = 1
    while True:
        try:
            resp = _get(
                f"/repos/{quote(org)}/{quote(name)}/commits",
                {"sha": branch, "since": _iso(since), "until": _iso(cutoff), "per_page": PER_PAGE, "page": page},
                headers,
            )
            if resp.status_code == 409:  # empty repository
                return commits, False
            resp.raise_for_status()
            batch = resp.json()
        except GithubRateLimited:
            raise
        except requests.HTTPError as e:
            status = getattr(e.response, "status_code", None) or getattr(resp, "status_code", "?")
            raise GithubRepoError(f"{org}/{name}: commits request failed (HTTP {status})") from e
        except (requests.RequestException, ValueError) as e:
            raise GithubRepoError(f"{org}/{name}: commits request failed: {type(e).__name__}: {e}") from e
        if not isinstance(batch, list):
            raise GithubRepoError(f"{org}/{name}: unexpected commits response (HTTP {resp.status_code})")
        commits.extend(batch)
        if len(batch) < PER_PAGE:
            return commits, False
        if len(commits) >= max_commits:
            return commits[:max_commits], True
        page += 1


def _author_label(c: dict) -> str:
    return _one_line(((c.get("commit") or {}).get("author") or {}).get("name") or (c.get("author") or {}).get("login"))


def _build_items(source, org, repo, branch, commits, cutoff) -> list[RawItem]:
    """Group kept commits (newest first) by UTC committer date -> one RawItem per day."""
    by_day: dict[str, list[tuple[datetime, dict]]] = defaultdict(list)
    for c in commits:
        meta = c.get("commit") or {}
        when = _parse_dt((meta.get("committer") or {}).get("date")) or _parse_dt((meta.get("author") or {}).get("date"))
        if when is None or when >= cutoff:
            continue  # undated, or today's (incomplete) day
        by_day[when.strftime("%Y-%m-%d")].append((when, c))

    name = repo["name"]
    desc = _one_line(repo.get("description"))
    topics = [t for t in (repo.get("topics") or []) if t]
    tags = tuple(dict.fromkeys(["github", name, *topics]))

    items = []
    for day, entries in by_day.items():
        entries.sort(key=lambda e: e[0], reverse=True)
        n = len(entries)
        subjects = []
        for _, c in entries:
            subject = _subject(c)
            if subject:
                subjects.append("- " + subject[:MAX_SUBJECT])
        snippet = "\n".join(([desc] if desc else []) + subjects)

        authors = list(dict.fromkeys(a for a in (_author_label(c) for _, c in entries) if a))
        author = ", ".join(authors[:MAX_AUTHORS])
        if len(authors) > MAX_AUTHORS:
            author += f" +{len(authors) - MAX_AUTHORS}"

        items.append(
            RawItem(
                url=commit_url(org, name, branch, day),
                title=f"{name}: {n} commit{'' if n == 1 else 's'} on {day}",
                source_id=source.id,
                published_at=entries[0][0],
                author=author,
                snippet=snippet,
                tags=tags,
            )
        )
    return items


@register
class GithubOrgCommitsFetcher:
    type = "github_org_commits"

    def fetch(self, source: SourceConfig, since: datetime) -> FetchResult:
        org = getattr(source, "org", None)
        if not org:
            raise ValueError("github_org_commits source needs an `org`")
        exclude = {str(x).lower() for x in (getattr(source, "exclude_repos", None) or [])}
        include_forks = bool(getattr(source, "include_forks", False))
        include_archived = bool(getattr(source, "include_archived", False))
        max_repos = int(getattr(source, "max_repos", 60))
        max_commits = max(1, int(getattr(source, "max_commits_per_repo", DEFAULT_MAX_COMMITS)))
        since = since.astimezone(timezone.utc) if since.tzinfo else since.replace(tzinfo=timezone.utc)

        token = os.environ.get("GITHUB_TOKEN")
        if not token:
            logger.warning("GITHUB_TOKEN not set: using unauthenticated GitHub API (60 requests/hour)")
        headers = _headers(token)

        now = _utcnow()
        cutoff = now.replace(hour=0, minute=0, second=0, microsecond=0)  # only complete UTC days
        if since >= cutoff:
            return FetchResult(source_id=source.id, items=[], ok=True)

        repos, capped = _list_candidate_repos(
            org, since, headers,
            exclude=exclude, include_forks=include_forks, include_archived=include_archived, max_repos=max_repos,
        )
        warnings: list[str] = []
        if capped:
            warnings.append(f"{org}: more than max_repos={max_repos} repos pushed since {_iso(since)}; extra repos skipped")

        items: list[RawItem] = []
        for repo in repos:
            name, branch = repo["name"], repo.get("default_branch") or "main"
            commits, capped_commits = _fetch_repo_commits(org, name, branch, since, cutoff, headers, max_commits)
            if capped_commits:
                warnings.append(
                    f"{org}/{name}: reached max_commits_per_repo={max_commits} commits since {_iso(since)}; older ones skipped"
                )
            kept = [c for c in commits if not _is_bot_commit(c) and not _is_dropped_merge(c)]
            if kept:
                items.extend(_build_items(source, org, repo, branch, kept, cutoff))

        items.sort(key=lambda i: i.published_at, reverse=True)
        return FetchResult(source_id=source.id, items=items, ok=True, warnings=warnings)
