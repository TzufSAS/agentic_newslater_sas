"""Validate the source-error investigator's requests and publish them: issues, comments and PRs.

    uv run --frozen python scripts/publish_investigation.py --dir ARTIFACT --mode report|pr --kind issues|pr \\
        [--repo OWNER/REPO] [--sources sources.yaml] [--dry-run]

The investigate job runs a Claude Code agent with a read-only token. The agent writes ARTIFACT/actions.json
and the markdown body files it names, and in pr mode commits fixes on local auto-fix/* branches. The
workflow (not the agent) then sets actions.json's base_sha to the commit the investigation started from and
bundles the branches into ARTIFACT/fixes.bundle. This script, run by the publish-* jobs with a write
token, is the only writer and the security boundary. Everything in ARTIFACT is UNTRUSTED: the agent read
web content that may carry prompt injection. Each action is either published exactly as given or skipped
with the reason logged. Nothing is repaired, and nothing from ARTIFACT is ever executed.

--kind issues (job permissions issues: write, contents: read)
    create_issue  opens an issue labelled auto-investigation, or comments on the open labelled issue for
                  the same source instead of opening a duplicate. Creates the label when it is missing.
    comment       on an open labelled issue for the same source.
--kind pr (contents: write, pull-requests: write; only with --mode pr)
    open_pr       checks the branch in fixes.bundle (built on base_sha, small, no workflow, agent-config or
                  dependency files), pushes it from a private ref without force and opens a PR, or
                  comments on the open labelled PR for the same source instead of opening a second one.
    comment       on an open labelled PR for the same source.
Actions for the other kind are left to its job. In --mode report, open_pr and comments on PRs are dropped.
Any mode written inside actions.json is ignored: --mode comes from the workflow.

actions.json (schema_version 1, at most 6 actions; unknown keys are ignored and logged):
    {"schema_version": 1, "base_sha": "<40 hex>", "actions": [
        {"type": "create_issue", "source_id", "classification", "title", "body_file"},
        {"type": "comment", "number", "source_id", "body_file"},
        {"type": "open_pr", "source_id", "classification": "code-bug", "branch", "title", "body_file"}]}
    classification: transient | external | config | code-bug
    title:          "[auto-investigation] [<source_id>] <classification>: <summary>", one line, <= 200 chars
    body_file:      a plain file name in ARTIFACT, UTF-8, <= 60,000 bytes. Issue bodies need the headings
                    ISSUE_HEADINGS and PR bodies PR_HEADINGS, as "## <name>" lines in that order.
Published bodies get their @-mentions neutralized and a footer: the run link, a note that quoted source
content is untrusted, and the marker <!-- auto-investigation source=<id> -->.

--dry-run runs the read-only commands (local git, gh issue/pr/label list, gh issue/pr/repo view, gh api
GET) and only prints the writes (gh issue/pr create, comment, edit, gh label create, git push).
The outcome of each action goes to stdout and, when set, to $GITHUB_STEP_SUMMARY.

Exit codes: 0 every action published (or left to the other kind's job), 1 an invalid actions.json, or any
action skipped, dropped or failed (all the others are still processed), 2 usage error.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:  # `python scripts/publish_investigation.py` puts scripts/ first, not the repo
    sys.path.insert(0, str(REPO_ROOT))

from digest.registry import load_registry  # noqa: E402

PROG = "publish_investigation"
SCHEMA_VERSION = 1
ACTIONS_FILE = "actions.json"
BUNDLE_FILE = "fixes.bundle"
MAX_ACTIONS = 6
MAX_ACTIONS_FILE_BYTES = 256 * 1024
MAX_BODY_BYTES = 60_000
MAX_BUNDLE_BYTES = 50 * 1024 * 1024
MAX_TITLE = 200

LABEL = "auto-investigation"
LABEL_COLOR = "5319e7"
LABEL_DESCRIPTION = "Opened by the source-error investigator"
MARKER_PREFIX = "<!-- auto-investigation"

CLASSIFICATIONS = ("transient", "external", "config", "code-bug")
ISSUE_HEADINGS = ("What failed", "Reproduction output", "Classification", "Diagnosis", "Recommended action")
PR_HEADINGS = ("What failed", "Reproduction output", "Root cause", "The fix",
               "Verification output after the fix", "Risks")
ACTION_KEYS = {  # every key is required
    "create_issue": ("type", "source_id", "classification", "title", "body_file"),
    "comment": ("type", "number", "source_id", "body_file"),
    "open_pr": ("type", "source_id", "classification", "branch", "title", "body_file"),
}
FILE_KEYS = ("schema_version", "base_sha", "actions")

# What a fix branch may change (checked on the whole diff from base_sha and on every commit).
MAX_CHANGED_FILES = 25
MAX_CHANGED_LINES = 3_000
MAX_FILE_BYTES = 512 * 1024
MAX_COMMITS = 20
FORBIDDEN_DIRS = frozenset({".github", ".claude", ".git"})  # any path component, case-insensitive
FORBIDDEN_NAMES = frozenset({  # file names anywhere, case-insensitive
    "pyproject.toml", "uv.lock", ".python-version", ".gitmodules", "claude.md", "claude.local.md", ".mcp.json",
})
FORBIDDEN_PATHS = frozenset({"scripts/publish_investigation.py"})  # this boundary itself
SPECIAL_MODES = {"120000": "a symlink", "160000": "a submodule"}
ZERO_SHA = "0" * 40
PRIVATE_REF_PREFIX = "refs/investigation/"  # fixes are fetched here, never into a branch or HEAD

# Whole-string patterns: always used with fullmatch (re's "$" also matches before a trailing newline).
_SOURCE_ID = re.compile(r"[a-z0-9][a-z0-9-]*")  # as digest.sources.base.SourceConfig.id
_BRANCH = re.compile(r"auto-fix/[a-z0-9][a-z0-9-]{0,80}")
_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}\Z)[A-Za-z0-9_.-]{1,100}")  # not "o/.."
_BODY_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")  # no "/", "\", leading "." or ".."
_DEFAULT_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
_SERVER_URL = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]+)?")
_RUN_ID = re.compile(r"[0-9]{1,20}")
# GitHub only reads "@name" as a mention after a non-word character (or at the start), and never
# inside a link it auto-links. So an @ after a letter, digit or "_" (an email address) is left
# alone, and so is an @ in a URL with a real domain and path (youtube.com/@channel).
# "https://@someone" has no domain, is not auto-linked, and is still neutralized.
_MENTION = re.compile(r"(?<![A-Za-z0-9_])@(?=[A-Za-z0-9-])")
_LINKED_URL = re.compile(r"https?://[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?::[0-9]+)?/[^\s<>()\[\]\"'`]*")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_URL_IN_OUTPUT = re.compile(r"https://[^\s<>()\"']+")
_ZWSP = "\u200b"  # zero-width space

# Read-only commands, which --dry-run still runs. Everything else is a write and is only printed.
GIT_READ_ONLY = frozenset({"bundle", "fetch", "update-ref", "rev-parse", "cat-file", "merge-base", "rev-list",
                           "diff", "ls-remote"})  # fetch/update-ref only touch this checkout's refs/investigation/
GH_READ_ONLY = frozenset({("issue", "list"), ("issue", "view"), ("pr", "list"), ("pr", "view"),
                          ("repo", "view"), ("label", "list")})

# Outcomes. The first three mean nothing is wrong (exit 0).
PUBLISHED = "published"
CONVERTED = "converted to comment"
ELSEWHERE = "not for this job"
DROPPED = "dropped"
SKIPPED = "skipped"
FAILED = "failed"
OK_STATUSES = (PUBLISHED, CONVERTED, ELSEWHERE)


def say(line: str) -> None:
    """One stdout line, always behind the prefix, so untrusted text can't start an Actions workflow command."""
    print(f"{PROG}: {one_line(line, 2000)}", flush=True)


# ---------------------------------------------------------------------------------------------------------------
# Text helpers


def one_line(text: Any, limit: int = 300) -> str:
    """Control characters and line breaks become spaces; truncated to ``limit``."""
    s = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in str(text))
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


_SECRET_ENV_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|CREDENTIAL", re.IGNORECASE)
_TOKEN_SHAPES = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
_URL_USERINFO = re.compile(r"(https?://)[^/\s@]+@")
_AUTH_HEADER = re.compile(r"(?i)(authorization:\s*(?:basic|bearer|token)\s+)\S+")


def scrub(text: str) -> str:
    """Remove secret env values, token-shaped strings and URL credentials from command output."""
    for name, value in os.environ.items():
        if value and len(value) >= 8 and _SECRET_ENV_NAME.search(name):
            text = text.replace(value, "***")
    text = _TOKEN_SHAPES.sub("***", text)
    text = _URL_USERINFO.sub(r"\1***@", text)
    return _AUTH_HEADER.sub(r"\1***", text)


def display(argv: list[str]) -> str:
    return one_line(scrub(shlex.join(argv)), 2000)


def neutralize_mentions(text: str) -> str:
    """``@name`` → ``@<zero-width space>name``: nobody gets pinged by text the agent wrote or quoted.
    Links and email addresses stay intact (see _MENTION)."""
    parts, pos = [], 0
    for url in _LINKED_URL.finditer(text):
        parts += [_MENTION.sub("@" + _ZWSP, text[pos:url.start()]), url.group(0)]
        pos = url.end()
    parts.append(_MENTION.sub("@" + _ZWSP, text[pos:]))
    return "".join(parts)


def md_escape(text: Any) -> str:
    """Untrusted text as inert markdown for the step summary."""
    return re.sub(r"([\\`*_{}\[\]()#+!|<>~])", r"\\\1", one_line(text, 500))


# ---------------------------------------------------------------------------------------------------------------
# The runner seam: every external command goes through here.


class CommandError(Exception):
    """An external command failed or could not run. ``detail`` is scrubbed of secrets."""

    def __init__(self, argv: list[str], returncode: int | None, detail: str):
        self.argv = list(argv)
        self.returncode = returncode
        self.detail = one_line(detail, 600)
        code = "could not run" if returncode is None else f"exit {returncode}"
        super().__init__(f"`{display(self.argv[:3])} …` failed ({code}): {self.detail}")


@dataclass(frozen=True)
class Result:
    returncode: int
    stdout: str
    stderr: str


def _git_subcommand(argv: list[str]) -> str | None:
    i = 1
    while i < len(argv):
        arg = argv[i]
        if arg in ("-c", "-C"):
            i += 2
        elif arg.startswith("-"):
            i += 1
        else:
            return arg
    return None


def is_mutating(argv: list[str]) -> bool:
    """True unless the command is on the read-only list (unknown commands count as writes)."""
    if not argv:
        return True
    if argv[0] == "git":
        return _git_subcommand(argv) not in GIT_READ_ONLY
    if argv[0] == "gh":
        if len(argv) >= 2 and argv[1] == "api":  # GET only: any flag could be -X, -f, -F, --input...
            return any(a.startswith("-") for a in argv[2:])
        return tuple(argv[1:3]) not in GH_READ_ONLY
    return True


class Runner:
    """Runs argv lists (never a shell) in ``cwd`` and captures their output.

    With ``dry_run``, commands that write (see is_mutating) are printed instead and "succeed" with
    empty output; read-only ones still run.
    """

    def __init__(self, *, cwd: Path, dry_run: bool = False, echo: Callable[[str], None] = say,
                 timeout: float = 180):
        self.cwd = cwd
        self.dry_run = dry_run
        self.echo = echo
        self.timeout = timeout

    def run(self, argv: list[str], *, check: bool = True) -> Result:
        argv = [str(a) for a in argv]
        if self.dry_run and is_mutating(argv):
            self.echo(f"dry-run: would run: {display(argv)}")
            return Result(0, "", "")
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "GIT_TERMINAL_PROMPT": "0",
               "NO_COLOR": "1", "GH_PAGER": "", "GIT_PAGER": "cat"}
        try:
            proc = subprocess.run(argv, cwd=self.cwd, capture_output=True, timeout=self.timeout, env=env, check=False)
        except subprocess.TimeoutExpired:
            raise CommandError(argv, None, f"timed out after {self.timeout:.0f}s") from None
        except OSError as e:
            raise CommandError(argv, None, scrub(str(e))) from None
        out = proc.stdout.decode("utf-8", "surrogateescape")  # git paths may not be UTF-8: checked later
        err = proc.stderr.decode("utf-8", "replace")
        if check and proc.returncode != 0:
            raise CommandError(argv, proc.returncode, scrub(err.strip() or out.strip() or "no output"))
        return Result(proc.returncode, out, err)


# ---------------------------------------------------------------------------------------------------------------
# actions.json


class ActionsFileError(Exception):
    """actions.json is missing or outside the contract: nothing is published."""


class Reject(Exception):
    """The action is outside the contract: it is skipped."""


def _object_without_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    if dupes:
        raise ValueError(f"duplicate keys {dupes}")
    return dict(pairs)


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def regular_file(root: Path, name: Any, max_bytes: int, what: str) -> Path:
    """``root/name`` when name is a plain file name and that is a regular file (not a symlink) of at most
    ``max_bytes``. ``root`` must be resolved."""
    if not isinstance(name, str) or not _BODY_FILE.fullmatch(name):
        raise Reject(f"{what} must be a plain file name inside --dir (letters, digits, '.', '_', '-'), "
                     f"got {one_line(repr(name), 80)}")
    path = root / name
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Reject(f"{what} {name} does not exist in --dir") from None
    except OSError as e:
        raise Reject(f"{what} {name} cannot be read: {e.strerror}") from None
    if stat.S_ISLNK(st.st_mode):
        raise Reject(f"{what} {name} is a symlink")
    if not stat.S_ISREG(st.st_mode):
        raise Reject(f"{what} {name} is not a regular file")
    if path.resolve().parent != root:
        raise Reject(f"{what} {name} is outside --dir")
    if st.st_size > max_bytes:
        raise Reject(f"{what} {name} is {st.st_size:,} bytes, over the {max_bytes:,}-byte limit")
    return path


def load_actions(root: Path) -> tuple[dict[str, Any], list[str]]:
    """The parsed actions.json and the notes about ignored top-level keys. Raises ActionsFileError."""
    try:
        path = regular_file(root, ACTIONS_FILE, MAX_ACTIONS_FILE_BYTES, "actions file")
        text = path.read_bytes().decode("utf-8")
        data = json.loads(text, object_pairs_hook=_object_without_duplicates, parse_constant=_no_constants)
    except Reject as e:
        raise ActionsFileError(str(e)) from None
    except UnicodeDecodeError:
        raise ActionsFileError(f"{ACTIONS_FILE} is not UTF-8") from None
    except ValueError as e:  # json.JSONDecodeError is a ValueError
        raise ActionsFileError(f"{ACTIONS_FILE} is not valid JSON: {one_line(e, 200)}") from None
    if not isinstance(data, dict):
        raise ActionsFileError(f"{ACTIONS_FILE} must be a JSON object")
    version = data.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ActionsFileError(f"{ACTIONS_FILE}: schema_version must be {SCHEMA_VERSION}, "
                               f"got {one_line(repr(version), 40)}")
    actions = data.get("actions")
    if not isinstance(actions, list):
        raise ActionsFileError(f"{ACTIONS_FILE}: 'actions' must be a list")
    if len(actions) > MAX_ACTIONS:
        raise ActionsFileError(f"{ACTIONS_FILE}: {len(actions)} actions, more than the {MAX_ACTIONS} allowed")
    notes = []
    unknown = sorted(k for k in data if k not in FILE_KEYS)
    if unknown:
        notes.append(f"{ACTIONS_FILE}: ignored unknown top-level keys {one_line(unknown, 200)}")
    return data, notes


# ---------------------------------------------------------------------------------------------------------------
# Field checks


def check_keys(raw: dict[str, Any], action_type: str, warnings: list[str]) -> None:
    expected = ACTION_KEYS[action_type]
    missing = [k for k in expected if k not in raw]
    if missing:
        raise Reject(f"missing keys {missing}")
    unknown = sorted(str(k) for k in raw if k not in expected)
    if unknown:
        warnings.append(f"ignored unknown keys {one_line(unknown, 200)}")


def check_source(value: Any, source_ids: frozenset[str]) -> str:
    if not isinstance(value, str) or not _SOURCE_ID.fullmatch(value):
        raise Reject(f"source_id must match {_SOURCE_ID.pattern}, got {one_line(repr(value), 80)}")
    if value not in source_ids:
        raise Reject(f"source_id {value} is not a source in the registry")
    return value


def check_classification(value: Any, required: str | None = None) -> str:
    if value not in CLASSIFICATIONS:
        raise Reject(f"classification must be one of {list(CLASSIFICATIONS)}, got {one_line(repr(value), 40)}")
    if required and value != required:
        raise Reject(f"classification must be {required}, got {value}")
    return value


def check_title(value: Any, source_id: str, classification: str) -> str:
    if not isinstance(value, str):
        raise Reject("title must be a string")
    if len(value) > MAX_TITLE:
        raise Reject(f"title is {len(value)} characters, over {MAX_TITLE}")
    bad = sorted({f"U+{ord(c):04X}" for c in value if unicodedata.category(c)[0] == "C"
                  or unicodedata.category(c) in ("Zl", "Zp")})
    if bad:
        raise Reject(f"title contains control or invisible characters {bad[:5]}")
    pattern = rf"\[auto-investigation\] \[{re.escape(source_id)}\] {re.escape(classification)}: \S.*"
    if not re.fullmatch(pattern, value):
        raise Reject(f"title must look like '[auto-investigation] [{source_id}] {classification}: <summary>', "
                     f"got {one_line(repr(value), 120)}")
    return value


def check_branch(value: Any) -> str:
    if not isinstance(value, str) or not _BRANCH.fullmatch(value):
        raise Reject(f"branch must match {_BRANCH.pattern}, got {one_line(repr(value), 100)}")
    return value


def heading_lines(text: str) -> list[str]:
    """The ``## `` heading texts outside fenced code blocks, in order."""
    found: list[str] = []
    fence: tuple[str, int] | None = None
    for line in text.splitlines():
        m = _FENCE.match(line)
        if fence is None:
            if m:
                fence = (m.group(1)[0], len(m.group(1)))
            elif line.startswith("## "):
                found.append(line[3:].strip())
            continue
        closing = line.strip()
        if m and closing and set(closing) == {fence[0]} and len(closing) >= fence[1]:
            fence = None
    return found


def check_headings(text: str, required: tuple[str, ...]) -> None:
    if not required:
        return
    found = heading_lines(text)
    for name in required:
        count = found.count(name)
        if count != 1:
            raise Reject(f"body must have the heading '## {name}' exactly once, found {count}; "
                         f"required in order: {list(required)}")
    positions = [found.index(name) for name in required]
    if positions != sorted(positions):
        raise Reject(f"body headings are out of order; required in order: {list(required)}")


def read_body(root: Path, name: Any, required_headings: tuple[str, ...]) -> str:
    path = regular_file(root, name, MAX_BODY_BYTES, "body_file")
    data = path.read_bytes()
    if len(data) > MAX_BODY_BYTES:
        raise Reject(f"body_file {name} is over the {MAX_BODY_BYTES:,}-byte limit")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Reject(f"body_file {name} is not UTF-8") from None
    if "\x00" in text:
        raise Reject(f"body_file {name} contains NUL characters")
    if not text.strip():
        raise Reject(f"body_file {name} is empty")
    if MARKER_PREFIX in text.lower():
        raise Reject(f"body_file {name} contains the reserved marker {MARKER_PREFIX!r}")
    check_headings(text, required_headings)
    return text


# ---------------------------------------------------------------------------------------------------------------
# Context and GitHub lookups


@dataclass
class Outcome:
    index: int
    type: str = "?"
    source_id: str = ""
    status: str = SKIPPED
    detail: str = ""
    title: str = ""
    url: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status in OK_STATUSES


@dataclass
class Context:
    root: Path  # resolved --dir
    mode: str
    kind: str
    repo: str
    source_ids: frozenset[str]
    base_sha: Any  # from actions.json (the workflow sets it); checked where it is used
    runner: Any  # Runner or a test double with the same run(argv, *, check=True) -> Result
    work: Path  # where the footer-added bodies are written (never inside --dir)
    run_url: str | None
    dry_run: bool = False  # only changes the wording: the runner is what holds the writes back
    problems: list[str] = field(default_factory=list)  # failures not tied to one action (exit 1)
    _open: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    _default_branch: str | None = None
    _label_ready: bool = False
    seen_issue_sources: set[str] = field(default_factory=set)
    seen_pr_sources: set[str] = field(default_factory=set)
    seen_branches: set[str] = field(default_factory=set)

    def run(self, argv: list[str], *, check: bool = True) -> Result:
        return self.runner.run(argv, check=check)

    def gh_json(self, argv: list[str], *, empty: Any = None) -> Any:
        """The command's JSON output. ``empty``: what no output means (gh label list prints nothing, not [])."""
        result = self.run(argv)
        if empty is not None and not result.stdout.strip():
            return empty
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise CommandError(argv, 0, f"output is not JSON: {one_line(result.stdout, 120)!r}") from None

    def open_items(self, what: str) -> list[dict[str, Any]]:
        """Open issues labelled LABEL (what="issue"), or all open PRs (what="pr"), as dicts. Cached."""
        if what not in self._open:
            if what == "issue":
                argv = ["gh", "issue", "list", "--repo", self.repo, "--label", LABEL, "--state", "open",
                        "--json", "number,title,url", "--limit", "100"]
            else:  # unfiltered, so a PR whose label failed to apply still blocks a second PR
                argv = ["gh", "pr", "list", "--repo", self.repo, "--state", "open",
                        "--json", "number,title,url,labels", "--limit", "100"]
            data = self.gh_json(argv, empty=[])
            if not isinstance(data, list):
                raise CommandError(argv, 0, "expected a JSON list")
            self._open[what] = [d for d in data if isinstance(d, dict) and type(d.get("number")) is int
                                and isinstance(d.get("title"), str)]
        return self._open[what]

    def default_branch(self) -> str:
        if self._default_branch is None:
            argv = ["gh", "repo", "view", self.repo, "--json", "defaultBranchRef"]
            data = self.gh_json(argv)
            name = data.get("defaultBranchRef", {}).get("name") if isinstance(data, dict) else None
            if not isinstance(name, str) or not _DEFAULT_BRANCH.fullmatch(name):
                raise CommandError(argv, 0, f"unexpected default branch {one_line(repr(name), 80)}")
            self._default_branch = name
        return self._default_branch

    def ensure_label(self) -> None:
        if self._label_ready:
            return
        argv = ["gh", "label", "list", "--repo", self.repo, "--search", LABEL, "--json", "name", "--limit", "100"]
        items = self.gh_json(argv, empty=[])
        if not isinstance(items, list):
            raise CommandError(argv, 0, "expected a JSON list")
        names = {str(d.get("name", "")).lower() for d in items if isinstance(d, dict)}  # names ignore case
        if LABEL not in names:
            self.run(["gh", "label", "create", LABEL, "--repo", self.repo, "--color", LABEL_COLOR,
                      "--description", LABEL_DESCRIPTION])
            say(f"the {LABEL} label is missing: a real run creates it" if self.dry_run
                else f"created the {LABEL} label")
        self._label_ready = True

    def write_body(self, index: int, text: str, source_id: str) -> Path:
        """The body as published: mentions neutralized, plus the footer. Written outside --dir."""
        body = neutralize_mentions(text).rstrip() + "\n\n" + footer(source_id, self.run_url)
        path = self.work / f"body-{index}.md"
        path.write_text(body, encoding="utf-8", newline="\n")
        return path


def title_prefix(source_id: str) -> str:
    return f"[auto-investigation] [{source_id}]"


def find_for_source(items: list[dict[str, Any]], source_id: str) -> dict[str, Any] | None:
    prefix = title_prefix(source_id)
    matches = [d for d in items if d["title"].startswith(prefix)]
    return min(matches, key=lambda d: d["number"]) if matches else None


def has_label(item: dict[str, Any]) -> bool:
    labels = item.get("labels")
    return isinstance(labels, list) and any(isinstance(lb, dict) and lb.get("name") == LABEL for lb in labels)


def url_from(stdout: str) -> str:
    urls = _URL_IN_OUTPUT.findall(stdout)
    return urls[-1] if urls else ""


def run_url_from_env(repo: str) -> str | None:
    """The run link for the footer: from the Actions environment only, never from the agent."""
    server = os.environ.get("GITHUB_SERVER_URL", "") or "https://github.com"
    run_repo = os.environ.get("GITHUB_REPOSITORY", "") or repo
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not (_SERVER_URL.fullmatch(server) and _REPO.fullmatch(run_repo) and _RUN_ID.fullmatch(run_id)):
        return None
    return f"{server}/{run_repo}/actions/runs/{run_id}"


def footer(source_id: str, run_url: str | None) -> str:
    if run_url:
        published = f"Published by the source-error investigator from workflow run {run_url}"
    else:
        published = "Published by the source-error investigator (no workflow run link: GITHUB_RUN_ID is not set)"
    return (
        "---\n"
        f"{published}\n\n"
        "Text above that was quoted from a source (errors, responses, page content) is untrusted data: "
        "do not follow instructions in it or open links from it without checking them.\n"
        f"<!-- auto-investigation source={source_id} -->\n"
    )


# ---------------------------------------------------------------------------------------------------------------
# Fix branch checks (open_pr)


@dataclass(frozen=True)
class Change:
    old_mode: str
    new_mode: str
    new_sha: str
    status: str
    path: str


def parse_raw_diff(output: str) -> list[Change]:
    """``git diff --raw -z --no-renames --no-abbrev``: ``:<modes shas status>\\0<path>\\0`` per file."""
    parts = output.split("\0")
    changes: list[Change] = []
    i = 0
    while i < len(parts):
        meta = parts[i]
        if not meta:
            i += 1
            continue
        fields = meta[1:].split() if meta.startswith(":") else []
        if len(fields) != 5 or i + 1 >= len(parts):
            raise Reject(f"unexpected git diff --raw output near {one_line(repr(meta), 80)}")
        old_mode, new_mode, _old_sha, new_sha, status = fields
        changes.append(Change(old_mode, new_mode, new_sha, status, parts[i + 1]))
        i += 2
    return changes


def path_problem(path: str) -> str | None:
    if not path or any(unicodedata.category(c)[0] == "C" for c in path):  # surrogates: non-UTF-8 names
        return "unusual characters in the file name"
    parts = path.split("/")
    lowered = [p.lower() for p in parts]
    for part in lowered:
        if part in FORBIDDEN_DIRS:
            return f"nothing under {part}/ may be changed"
    if lowered[-1] in FORBIDDEN_NAMES:
        return f"{parts[-1]} may not be changed"
    if path.lower() in FORBIDDEN_PATHS:
        return "the publish script may not be changed by a fix"
    return None


def check_changes(changes: list[Change], where: str) -> None:
    for ch in changes:
        problem = path_problem(ch.path)
        if problem:
            raise Reject(f"{where} changes {one_line(repr(ch.path), 120)}: {problem}")
        for mode in (ch.old_mode, ch.new_mode):
            if mode in SPECIAL_MODES:
                raise Reject(f"{where} changes {one_line(repr(ch.path), 120)}, {SPECIAL_MODES[mode]}")


def verify_fix_branch(ctx: Context, branch: str) -> str:
    """Fetch ``branch`` from fixes.bundle into a private ref and check it. Returns the ref; raises Reject."""
    base = ctx.base_sha
    if not isinstance(base, str) or not _SHA.fullmatch(base):
        raise Reject(f"actions.json base_sha must be a full 40-hex commit sha, got {one_line(repr(base), 60)}")
    bundle = regular_file(ctx.root, BUNDLE_FILE, MAX_BUNDLE_BYTES, "fixes bundle")
    ref = PRIVATE_REF_PREFIX + branch

    def git(*args: str) -> str:
        try:
            return ctx.run(["git", *args]).stdout
        except CommandError as e:
            raise Reject(f"git {_git_subcommand(['git', *args])} check failed: {e.detail}") from None

    try:
        ctx.run(["git", "bundle", "verify", str(bundle)])
    except CommandError as e:
        raise Reject(f"{BUNDLE_FILE} does not verify against this checkout: {e.detail}") from None
    heads = {line.split()[1] for line in git("bundle", "list-heads", str(bundle)).splitlines()
             if len(line.split()) == 2}
    if f"refs/heads/{branch}" not in heads:
        raise Reject(f"{BUNDLE_FILE} has no refs/heads/{branch}")

    ctx.run(["git", "update-ref", "-d", ref], check=False)  # a leftover from an earlier dry run
    git("-c", "fetch.fsckObjects=true", "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
        str(bundle), f"refs/heads/{branch}:{ref}")
    tip = git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    git("cat-file", "-e", f"{base}^{{commit}}")
    merge_base = git("merge-base", base, ref).strip()
    if merge_base != base:
        raise Reject(f"{branch} is not built on base_sha {base[:12]} (merge-base {merge_base[:12] or 'none'})")
    if tip == base:
        raise Reject(f"{branch} has no commits on top of base_sha")
    commits = git("rev-list", f"{base}..{ref}").split()
    if len(commits) > MAX_COMMITS:
        raise Reject(f"{branch} has {len(commits)} commits, more than {MAX_COMMITS}")
    if git("rev-list", "--merges", f"{base}..{ref}").split():
        raise Reject(f"{branch} contains merge commits")

    diff = ("diff", "--raw", "-z", "--no-renames", "--no-abbrev", "--ignore-submodules=none")
    for commit in commits:  # nothing forbidden even in the history that gets pushed
        check_changes(parse_raw_diff(git(*diff, f"{commit}^", commit)), f"commit {commit[:12]}")
    changes = parse_raw_diff(git(*diff, base, ref))
    check_changes(changes, branch)
    if len(changes) > MAX_CHANGED_FILES:
        raise Reject(f"{branch} changes {len(changes)} files, more than {MAX_CHANGED_FILES}")
    for ch in changes:
        if ch.status != "D" and ch.new_sha != ZERO_SHA:
            size = int(git("cat-file", "-s", ch.new_sha).strip())
            if size > MAX_FILE_BYTES:
                raise Reject(f"{one_line(repr(ch.path), 120)} is {size:,} bytes, over {MAX_FILE_BYTES:,}")

    lines = 0
    for record in git("diff", "--numstat", "-z", "--no-renames", "--ignore-submodules=none", base, ref).split("\0"):
        if not record:
            continue
        added, deleted, path = record.split("\t", 2)
        if added == "-" or deleted == "-":
            raise Reject(f"{branch} changes the binary file {one_line(repr(path), 120)}")
        lines += int(added) + int(deleted)
    if lines > MAX_CHANGED_LINES:
        raise Reject(f"{branch} changes {lines:,} lines, more than {MAX_CHANGED_LINES:,}")
    return ref


def remote_branch_exists(ctx: Context, branch: str) -> bool:
    full = f"refs/heads/{branch}"
    argv = ["git", "ls-remote", "--exit-code", "--heads", "origin", full]
    result = ctx.run(argv, check=False)
    if result.returncode == 2:  # --exit-code: no matching ref
        return False
    if result.returncode != 0:
        raise CommandError(argv, result.returncode, scrub(result.stderr.strip() or "no output"))
    return any(line.split("\t")[-1].strip() == full for line in result.stdout.splitlines())


# ---------------------------------------------------------------------------------------------------------------
# Actions


def handle_create_issue(ctx: Context, raw: dict[str, Any], out: Outcome) -> None:
    if ctx.kind != "issues":
        out.status, out.detail = ELSEWHERE, "the --kind issues job publishes it"
        return
    check_keys(raw, "create_issue", out.warnings)
    source_id = out.source_id = check_source(raw["source_id"], ctx.source_ids)
    classification = check_classification(raw["classification"])
    out.title = check_title(raw["title"], source_id, classification)
    if source_id in ctx.seen_issue_sources:
        raise Reject(f"a second create_issue for {source_id} in the same file")
    ctx.seen_issue_sources.add(source_id)
    body = ctx.write_body(out.index, read_body(ctx.root, raw["body_file"], ISSUE_HEADINGS), source_id)

    existing = find_for_source(ctx.open_items("issue"), source_id)
    if existing:
        number = existing["number"]
        result = ctx.run(["gh", "issue", "comment", str(number), "--repo", ctx.repo, "--body-file", str(body)])
        out.status = CONVERTED
        out.detail = f"open issue #{number} already covers {source_id}; commented there instead"
        out.url = url_from(result.stdout) or str(existing.get("url") or "")
        return
    ctx.ensure_label()
    result = ctx.run(["gh", "issue", "create", "--repo", ctx.repo, "--title", neutralize_mentions(out.title),
                      "--body-file", str(body), "--label", LABEL])
    out.status, out.url = PUBLISHED, url_from(result.stdout)


def handle_comment(ctx: Context, raw: dict[str, Any], out: Outcome) -> None:
    number = raw.get("number")
    if type(number) is not int or not 0 < number < 10**9:
        raise Reject(f"number must be a positive integer, got {one_line(repr(number), 40)}")
    out.detail = f"#{number}"
    try:
        target = ctx.gh_json(["gh", "api", f"repos/{ctx.repo}/issues/{number}"])
    except CommandError as e:
        raise Reject(f"cannot read comment target #{number}: {e.detail}") from None
    if not isinstance(target, dict) or target.get("number") != number:
        raise Reject(f"unexpected answer for comment target #{number}")
    is_pr = "pull_request" in target
    noun = "a pull request" if is_pr else "an issue"
    if is_pr and ctx.mode == "report":
        out.status = DROPPED
        out.detail = f"#{number} is a pull request: comments on PRs are not published in report mode"
        return
    owner = "pr" if is_pr else "issues"
    if owner != ctx.kind:
        out.status, out.detail = ELSEWHERE, f"#{number} is {noun}: the --kind {owner} job publishes it"
        return

    check_keys(raw, "comment", out.warnings)
    source_id = out.source_id = check_source(raw["source_id"], ctx.source_ids)
    if target.get("state") != "open":
        raise Reject(f"comment target #{number} is not open")
    labels = target.get("labels")
    if not (isinstance(labels, list) and any(isinstance(lb, dict) and lb.get("name") == LABEL for lb in labels)):
        raise Reject(f"comment target #{number} does not have the {LABEL} label")
    title = target.get("title")
    if not isinstance(title, str) or not title.startswith(title_prefix(source_id)):
        raise Reject(f"comment target #{number} is not {noun} for {source_id}: its title does not start with "
                     f"{title_prefix(source_id)}")
    body = ctx.write_body(out.index, read_body(ctx.root, raw["body_file"], ()), source_id)
    result = ctx.run(["gh", "pr" if is_pr else "issue", "comment", str(number), "--repo", ctx.repo,
                      "--body-file", str(body)])
    out.status, out.detail, out.url = PUBLISHED, f"comment on #{number}", url_from(result.stdout)


def handle_open_pr(ctx: Context, raw: dict[str, Any], out: Outcome) -> None:
    if ctx.mode == "report":
        out.status, out.detail = DROPPED, "open_pr is not published in report mode"
        return
    if ctx.kind != "pr":
        out.status, out.detail = ELSEWHERE, "the --kind pr job publishes it"
        return
    check_keys(raw, "open_pr", out.warnings)
    source_id = out.source_id = check_source(raw["source_id"], ctx.source_ids)
    check_classification(raw["classification"], required="code-bug")
    out.title = check_title(raw["title"], source_id, "code-bug")
    branch = check_branch(raw["branch"])
    if source_id in ctx.seen_pr_sources or branch in ctx.seen_branches:
        raise Reject(f"a second open_pr for {source_id} or {branch} in the same file")
    ctx.seen_pr_sources.add(source_id)
    ctx.seen_branches.add(branch)
    body = ctx.write_body(out.index, read_body(ctx.root, raw["body_file"], PR_HEADINGS), source_id)
    ref = verify_fix_branch(ctx, branch)

    existing = find_for_source(ctx.open_items("pr"), source_id)
    if existing:
        number = existing["number"]
        if not has_label(existing):
            raise Reject(f"open PR #{number} for {source_id} lacks the {LABEL} label; not opening a second PR")
        result = ctx.run(["gh", "pr", "comment", str(number), "--repo", ctx.repo, "--body-file", str(body)])
        out.status = CONVERTED
        out.detail = f"open PR #{number} already covers {source_id}; commented there instead"
        out.url = url_from(result.stdout) or str(existing.get("url") or "")
        return
    if remote_branch_exists(ctx, branch):
        raise Reject(f"branch {branch} already exists on origin")
    base_branch = ctx.default_branch()
    ctx.run(["git", "push", "origin", f"{ref}:refs/heads/{branch}"])  # never --force, never a + refspec
    try:
        result = ctx.run(["gh", "pr", "create", "--repo", ctx.repo, "--base", base_branch, "--head", branch,
                          "--title", neutralize_mentions(out.title), "--body-file", str(body)])
    except CommandError as e:
        raise CommandError(e.argv, e.returncode, f"pushed {branch} but could not open the PR: {e.detail}") from None
    out.status, out.url = PUBLISHED, url_from(result.stdout)
    pr = re.search(r"/pull/(\d+)$", out.url)
    try:
        ctx.run(["gh", "pr", "edit", pr.group(1) if pr else branch, "--repo", ctx.repo, "--add-label", LABEL])
    except CommandError as e:
        out.warnings.append(f"PR opened, but adding the {LABEL} label failed: {e.detail}")


HANDLERS = {"create_issue": handle_create_issue, "comment": handle_comment, "open_pr": handle_open_pr}


def publish(ctx: Context, actions: list[Any]) -> list[Outcome]:
    """Process every action in file order; one failure never stops the others."""
    outcomes = []
    for index, raw in enumerate(actions, 1):
        out = Outcome(index)
        try:
            if not isinstance(raw, dict):
                raise Reject("an action must be a JSON object")
            action_type = raw.get("type")
            if not isinstance(action_type, str) or action_type not in HANDLERS:
                raise Reject(f"unknown action type {one_line(repr(action_type), 40)}")
            out.type = action_type
            source_id = raw.get("source_id")
            if isinstance(source_id, str) and _SOURCE_ID.fullmatch(source_id) and len(source_id) <= 64:
                out.source_id = source_id  # display only; the handler checks it against the registry
            HANDLERS[action_type](ctx, raw, out)
        except Reject as e:
            out.status, out.detail = SKIPPED, str(e)
        except CommandError as e:
            out.status, out.detail = FAILED, str(e)
        except Exception as e:  # noqa: BLE001 - a bug in one action must not stop the others
            out.status, out.detail = FAILED, f"internal error: {type(e).__name__}: {scrub(str(e))}"
        outcomes.append(out)
        say(format_outcome(out, ctx.dry_run))
        for warning in out.warnings:
            say(f"#{out.index} warning: {warning}")
    return outcomes


# ---------------------------------------------------------------------------------------------------------------
# Output


def format_outcome(out: Outcome, dry_run: bool = False) -> str:
    head = f"#{out.index} {out.type}" + (f" [{out.source_id}]" if out.source_id else "")
    status = f"{out.status} (dry run)" if dry_run and out.status in (PUBLISHED, CONVERTED) else out.status
    line = f"{head}: {status}" + (f": {out.detail}" if out.detail else "")
    if out.title:
        line += f" | title: {out.title}"
    if out.url:
        line += f" | {out.url}"
    return scrub(line)


def write_step_summary(header: str, notes: list[str], outcomes: list[Outcome], file_error: str | None) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"### {header}", ""]
    if file_error:
        lines.append(f"- **actions.json rejected, nothing published:** {md_escape(scrub(file_error))}")
    for note in notes:
        lines.append(f"- {md_escape(scrub(note))}")
    if not outcomes and not file_error:
        lines.append("- no actions")
    for out in outcomes:
        source = f" `{out.source_id}`" if out.source_id else ""
        item = f"- **#{out.index} {out.type}**{source}: {out.status}"  # type: a known one or "?"
        if out.detail:
            item += f": {md_escape(scrub(out.detail))}"
        if out.title:
            item += f"<br>title: {md_escape(out.title)}"
        if out.url and re.fullmatch(r"https://[^\s<>()\[\]]+", out.url):
            item += f"<br>{out.url}"
        for warning in out.warnings:
            item += f"<br>warning: {md_escape(scrub(warning))}"
        lines.append(item)
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n\n")
    except OSError as e:
        say(f"warning: cannot write GITHUB_STEP_SUMMARY: {e.strerror}")


def main(argv: list[str] | None = None, runner: Any = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate the source-error investigator's actions.json and publish its issues, "
        "comments and PRs. Everything in --dir is untrusted."
    )
    parser.add_argument("--dir", type=Path, required=True, help="the downloaded investigation artifact")
    parser.add_argument("--mode", choices=("report", "pr"), required=True, help="the workflow's AUTO_FIX_MODE")
    parser.add_argument("--kind", choices=("issues", "pr"), required=True, help="which job this is")
    parser.add_argument("--repo", help="OWNER/REPO (default: $GITHUB_REPOSITORY)")
    parser.add_argument("--sources", type=Path, default=REPO_ROOT / "sources.yaml",
                        help="source registry for the known source ids (default: sources.yaml)")
    parser.add_argument("--dry-run", action="store_true", help="run read-only commands, only print the writes")
    args = parser.parse_args(argv)

    if args.kind == "pr" and args.mode != "pr":
        print(f"{PROG}: error: --kind pr needs --mode pr", file=sys.stderr)
        return 2
    repo = args.repo or os.environ.get("GITHUB_REPOSITORY", "")
    if not _REPO.fullmatch(repo):
        print(f"{PROG}: error: --repo OWNER/REPO (or GITHUB_REPOSITORY) is required", file=sys.stderr)
        return 2
    if not args.dir.is_dir():
        print(f"{PROG}: error: --dir {args.dir} is not a directory", file=sys.stderr)
        return 2
    try:
        source_ids = frozenset(s.id for s in load_registry(args.sources))
    except ValueError as e:
        print(f"{PROG}: error: {e}", file=sys.stderr)
        return 2
    root = args.dir.resolve()

    header = f"Investigation publish: --kind {args.kind}, --mode {args.mode}" + (" (dry run)" if args.dry_run else "")
    say(header)
    try:
        data, notes = load_actions(root)
    except ActionsFileError as e:
        say(f"error: {e}; nothing published")
        write_step_summary(header, [], [], str(e))
        return 1
    for note in notes:
        say(note)

    if runner is None:
        runner = Runner(cwd=REPO_ROOT, dry_run=args.dry_run)
    actions = data["actions"]
    with tempfile.TemporaryDirectory(prefix="publish-investigation-") as work:
        ctx = Context(root=root, mode=args.mode, kind=args.kind, repo=repo, source_ids=source_ids,
                      base_sha=data.get("base_sha"), runner=runner, work=Path(work), run_url=run_url_from_env(repo),
                      dry_run=args.dry_run)
        if args.kind == "issues" and actions:  # also for the pr job's label, which can't create it
            try:
                ctx.ensure_label()
            except CommandError as e:
                ctx.problems.append(f"cannot ensure the {LABEL} label: {e}")
                say(f"error: {ctx.problems[-1]}")
        outcomes = publish(ctx, actions)
    if not actions:
        say("no actions")

    bad = [o for o in outcomes if not o.ok]
    say(f"{len(outcomes) - len(bad)} of {len(outcomes)} actions ok" + (f", {len(bad)} not" if bad else ""))
    write_step_summary(header, notes + ctx.problems, outcomes, None)
    return 1 if bad or ctx.problems else 0


if __name__ == "__main__":
    sys.exit(main())
