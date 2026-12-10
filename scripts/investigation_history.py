"""Save the investigator's earlier work for the agent: open auto-investigation issues and PRs, trusted text only.

The investigate job runs this before the agent, with the job's read-only token, and the agent reads the
file instead of calling `gh` itself. In a public repository anyone can comment on an issue, and the
agent would read those comments; this keeps only text written by people with write access to the
repository (owner, members, collaborators) or by the workflow's own bot (github-actions[bot], which
publishes the investigator's issues and comments). Outsiders cannot add labels, so only the comments
needed filtering, but an item written by an untrusted author is dropped whole all the same.

Usage:
    python scripts/investigation_history.py --repo OWNER/NAME --out .investigation/history.json

Output (schema_version 1):
    {"schema_version": 1, "repo": "...", "label": "auto-investigation",
     "items": [{"kind": "issue" | "pr", "number", "title", "url", "author", "head_ref" (PRs only),
                "body", "comments": [{"author", "created_at", "body"}], "untrusted_comments_omitted"}],
     "untrusted_items_omitted": N}

Nothing an untrusted author wrote is copied into the file, not even a title: only how many were left
out. Exit codes: 0 written, 1 a GitHub call failed or answered something unexpected (the file is not
written), 2 usage error.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
LABEL = "auto-investigation"
BOT_LOGIN = "github-actions[bot]"
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
MAX_TEXT_CHARS = 30_000
MAX_ITEMS = 100

# argv -> stdout; raises HistoryError. Tests pass a fake.
Gh = Callable[[list[str]], str]


class HistoryError(Exception):
    pass


def is_trusted(login: Any, association: Any, owner: str) -> bool:
    """Write access to the repository, or the workflow's own bot. Unknown or missing values are untrusted."""
    if not isinstance(login, str) or not login:
        return False
    if login == BOT_LOGIN or login.lower() == owner.lower():
        return True
    return association in TRUSTED_ASSOCIATIONS


def clip(text: Any) -> str:
    text = text if isinstance(text, str) else ""
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[:MAX_TEXT_CHARS] + f"\n\n[... cut: {len(text) - MAX_TEXT_CHARS} more characters ...]"


def run_gh(argv: list[str]) -> str:
    env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1", "GH_PAGER": ""}
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HistoryError(f"{argv[:3]} failed: {type(e).__name__}") from None
    if proc.returncode != 0:
        raise HistoryError(f"{argv[:3]} exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def gh_list(gh: Gh, path: str) -> list[dict[str, Any]]:
    """Every element of a paginated list endpoint (one JSON object per line from --jq '.[]')."""
    out = gh(["gh", "api", "--paginate", path, "--jq", ".[]"])
    items = []
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            raise HistoryError(f"{path}: an element is not JSON") from None
        if not isinstance(obj, dict):
            raise HistoryError(f"{path}: an element is not an object")
        items.append(obj)
    return items


def build_history(gh: Gh, repo: str) -> dict[str, Any]:
    owner = repo.split("/", 1)[0]
    raw_items = gh_list(gh, f"repos/{repo}/issues?labels={LABEL}&state=open&per_page=100")
    items: list[dict[str, Any]] = []
    untrusted_items = 0
    for raw in raw_items[:MAX_ITEMS]:
        user = raw.get("user") if isinstance(raw.get("user"), dict) else {}
        number = raw.get("number")
        title = raw.get("title")
        if type(number) is not int or not isinstance(title, str):
            raise HistoryError("an issue has no number or title")
        if not is_trusted(user.get("login"), raw.get("author_association"), owner):
            untrusted_items += 1
            continue
        is_pr = isinstance(raw.get("pull_request"), dict)
        item: dict[str, Any] = {
            "kind": "pr" if is_pr else "issue",
            "number": number,
            "title": title,
            "url": raw.get("html_url") or "",
            "author": user.get("login"),
        }
        if is_pr:
            pr = json.loads(gh(["gh", "api", f"repos/{repo}/pulls/{number}"]) or "{}")
            head = pr.get("head") if isinstance(pr, dict) else None
            item["head_ref"] = head.get("ref", "") if isinstance(head, dict) else ""
        item["body"] = clip(raw.get("body"))
        comments, untrusted_comments = [], 0
        for c in gh_list(gh, f"repos/{repo}/issues/{number}/comments?per_page=100"):
            cuser = c.get("user") if isinstance(c.get("user"), dict) else {}
            if not is_trusted(cuser.get("login"), c.get("author_association"), owner):
                untrusted_comments += 1
                continue
            comments.append({"author": cuser.get("login"), "created_at": c.get("created_at") or "",
                             "body": clip(c.get("body"))})
        item["comments"] = comments
        item["untrusted_comments_omitted"] = untrusted_comments
        items.append(item)
    return {"schema_version": SCHEMA_VERSION, "repo": repo, "label": LABEL, "items": items,
            "untrusted_items_omitted": untrusted_items}


def main(argv: list[str] | None = None, gh: Gh = run_gh) -> int:
    parser = argparse.ArgumentParser(prog="investigation_history", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="OWNER/NAME")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.repo.count("/") != 1 or not all(args.repo.split("/")):
        parser.error("--repo must be OWNER/NAME")
    try:
        history = build_history(gh, args.repo)
    except (HistoryError, ValueError) as e:
        print(f"::error::Could not read the earlier investigations: {e}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Counts only: titles and bodies quote fetched pages and stay out of the log.
    n_issues = sum(1 for i in history["items"] if i["kind"] == "issue")
    n_prs = len(history["items"]) - n_issues
    n_dropped = sum(i["untrusted_comments_omitted"] for i in history["items"])
    print(f"Earlier investigations: {n_issues} open issue(s), {n_prs} open PR(s); left out "
          f"{history['untrusted_items_omitted']} item(s) and {n_dropped} comment(s) by untrusted authors.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
