"""scripts/publish_investigation.py: the checks between the investigator's untrusted actions.json and
GitHub. gh never runs: FakeRunner records every argv and answers gh (and git push / ls-remote) with
canned output. The open_pr checks run real git in a temporary repository with a real fixes.bundle."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "publish_investigation.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("publish_investigation", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["publish_investigation"] = module  # dataclasses look the module up while it loads
    spec.loader.exec_module(module)
    return module


pub = _load_script()

REPO = "owner/repo"
RUN_URL = "https://github.com/owner/repo/actions/runs/4242"
BRANCH = "auto-fix/x-20261025"
PRIVATE_REF = f"refs/investigation/{BRANCH}"
TITLE_ISSUE = "[auto-investigation] [yt-sassoftware] external: channel page returns 404"
TITLE_PR = "[auto-investigation] [sas-blogs] code-bug: parse the new date format"
SOURCES_YAML = """\
defaults: {lookback_days: 1, silent_after_days: 14}
sources:
  - {id: yt-sassoftware, name: YT, type: rss, url: "https://example.test/yt"}
  - {id: sas-blogs, name: Blogs, type: rss, url: "https://example.test/blogs"}
  - {id: paused, name: Paused, type: rss, url: "https://example.test/paused", enabled: false}
"""
ISSUE_BODY = """\
## What failed
yt-sassoftware failed at 04:10 UTC.
## Reproduction output
```
## What failed
HTTPError: 404 (quoted output; a heading inside a fence does not count)
```
## Classification
external
## Diagnosis
The channel page answers 404.
## Recommended action
Wait a day.
"""
PR_BODY = """\
## What failed
sas-blogs: ValueError on the date.
## Reproduction output
```
ValueError: unknown date format
```
## Root cause
The site changed its date format.
## The fix
Parse both formats.
## Verification output after the fix
```
sas-blogs ok 12 items
```
## Risks
Low.
"""
COMMENT_BODY = "Still failing today (attempt 3).\n"


def create_issue(**over):
    return {"type": "create_issue", "source_id": "yt-sassoftware", "classification": "external",
            "title": TITLE_ISSUE, "body_file": "issue.md", **over}


def comment(**over):
    return {"type": "comment", "number": 12, "source_id": "yt-sassoftware", "body_file": "comment.md", **over}


def open_pr(**over):
    return {"type": "open_pr", "source_id": "sas-blogs", "classification": "code-bug", "branch": BRANCH,
            "title": TITLE_PR, "body_file": "pr.md", **over}


def issue_json(number=12, *, state="open", labels=("auto-investigation",), pr=False,
               title="[auto-investigation] [yt-sassoftware] external: channel page returns 404"):
    data = {"number": number, "state": state, "title": title, "labels": [{"name": n} for n in labels]}
    if pr:
        data["pull_request"] = {"url": f"https://api.github.com/repos/{REPO}/pulls/{number}"}
    return json.dumps(data)


class FakeRunner:
    """Records every argv. gh, git push and git ls-remote get canned answers (prefix match, longest
    first); other git commands run for real in ``git_cwd``. Body files are read when a command uses them."""

    def __init__(self, git_cwd: Path | None = None):
        self.calls: list[list[str]] = []
        self.bodies: list[str] = []
        self.canned: dict[tuple[str, ...], pub.Result] = {}
        self.git = pub.Runner(cwd=git_cwd) if git_cwd else None
        self.on("gh", "label", "list", stdout=json.dumps([{"name": "auto-investigation"}]))
        self.on("gh", "label", "create")
        self.on("gh", "issue", "list", stdout="[]")
        self.on("gh", "pr", "list", stdout="[]")
        self.on("gh", "issue", "create", stdout="https://github.com/owner/repo/issues/8\n")
        self.on("gh", "issue", "comment", stdout="https://github.com/owner/repo/issues/7#issuecomment-1\n")
        self.on("gh", "pr", "comment", stdout="https://github.com/owner/repo/pull/5#issuecomment-2\n")
        self.on("gh", "pr", "create", stdout="https://github.com/owner/repo/pull/9\n")
        self.on("gh", "pr", "edit", stdout="https://github.com/owner/repo/pull/9\n")
        self.on("gh", "repo", "view", stdout=json.dumps({"defaultBranchRef": {"name": "main"}}))
        self.on("git", "ls-remote", returncode=2)
        self.on("git", "push")

    def on(self, *prefix, stdout="", stderr="", returncode=0):
        self.canned[prefix] = pub.Result(returncode, stdout, stderr)

    def run(self, argv, *, check=True):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        if "--body-file" in argv:
            self.bodies.append(Path(argv[argv.index("--body-file") + 1]).read_text(encoding="utf-8"))
        for prefix in sorted(self.canned, key=len, reverse=True):
            if tuple(argv[: len(prefix)]) == prefix:
                result = self.canned[prefix]
                if check and result.returncode != 0:
                    raise pub.CommandError(argv, result.returncode, pub.scrub(result.stderr or "canned failure"))
                return result
        if argv[0] == "git" and self.git is not None:
            return self.git.run(argv, check=check)
        raise AssertionError(f"unexpected command: {argv}")

    def find(self, *prefix):
        return [c for c in self.calls if tuple(c[: len(prefix)]) == prefix]

    def writes(self):
        return [c for c in self.calls if pub.is_mutating(c)]


def without_body_path(argv):
    argv = list(argv)
    if "--body-file" in argv:
        argv[argv.index("--body-file") + 1] = "<body>"
    return argv


class Env:
    def __init__(self, tmp_path: Path):
        self.dir = tmp_path / "artifact"
        self.dir.mkdir()
        self.sources = tmp_path / "sources.yaml"
        self.sources.write_text(SOURCES_YAML, encoding="utf-8")
        for name, text in (("issue.md", ISSUE_BODY), ("pr.md", PR_BODY), ("comment.md", COMMENT_BODY)):
            self.write(name, text)

    def write(self, name, text):
        (self.dir / name).write_text(text, encoding="utf-8")

    def actions(self, actions, base_sha="0" * 40, **extra):
        data = {"schema_version": 1, "base_sha": base_sha, "actions": actions, **extra}
        (self.dir / "actions.json").write_text(json.dumps(data), encoding="utf-8")

    def main(self, runner, *, mode="report", kind="issues", extra=()):
        return pub.main(["--dir", str(self.dir), "--mode", mode, "--kind", kind, "--repo", REPO,
                         "--sources", str(self.sources), *extra], runner=runner)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return Env(tmp_path)


# --------------------------------------------------------------------------------------------------------------
# create_issue


def test_create_issue_happy_path_exact_argv(env, capsys):
    env.actions([create_issue()])
    fake = FakeRunner()
    assert env.main(fake) == 0
    assert [without_body_path(c) for c in fake.calls] == [
        ["gh", "label", "list", "--repo", REPO, "--search", "auto-investigation", "--json", "name", "--limit", "100"],
        ["gh", "issue", "list", "--repo", REPO, "--label", "auto-investigation", "--state", "open",
         "--json", "number,title,url", "--limit", "100"],
        ["gh", "issue", "create", "--repo", REPO, "--title", TITLE_ISSUE, "--body-file", "<body>",
         "--label", "auto-investigation"],
    ]
    body = fake.bodies[0]
    assert body.startswith(ISSUE_BODY.rstrip())
    out = capsys.readouterr().out
    assert "#1 create_issue [yt-sassoftware]: published" in out
    assert TITLE_ISSUE in out and "https://github.com/owner/repo/issues/8" in out


def test_body_file_is_written_outside_the_artifact(env):
    env.actions([create_issue()])
    fake = FakeRunner()
    assert env.main(fake) == 0
    create = fake.find("gh", "issue", "create")[0]
    body_path = Path(create[create.index("--body-file") + 1])
    assert env.dir.resolve() not in body_path.resolve().parents
    assert not body_path.exists()  # the temporary copy is gone after the run
    assert sorted(p.name for p in env.dir.iterdir()) == ["actions.json", "comment.md", "issue.md", "pr.md"]


def test_create_issue_for_a_source_with_an_open_issue_becomes_a_comment(env, capsys):
    env.actions([create_issue()])
    fake = FakeRunner()
    fake.on("gh", "issue", "list", stdout=json.dumps([
        {"number": 3, "title": "[auto-investigation] [sas-blogs] external: other source", "url": "u3"},
        {"number": 7, "title": "[auto-investigation] [yt-sassoftware] transient: older", "url": "u7"},
    ]))
    assert env.main(fake) == 0
    assert not fake.find("gh", "issue", "create")
    assert [without_body_path(c) for c in fake.find("gh", "issue", "comment")] == [
        ["gh", "issue", "comment", "7", "--repo", REPO, "--body-file", "<body>"]]
    out = capsys.readouterr().out
    assert "converted to comment: open issue #7 already covers yt-sassoftware" in out


@pytest.mark.parametrize("action, reason", [
    (create_issue(title="[auto-investigation] [sas-blogs] external: channel page returns 404"), "title must look like"),
    (create_issue(title="[auto-investigation] [yt-sassoftware] config: page returns 404"), "title must look like"),
    (create_issue(title="yt-sassoftware is broken"), "title must look like"),
    (create_issue(title="[auto-investigation] [yt-sassoftware] external: "), "title must look like"),
    (create_issue(title=TITLE_ISSUE + "\n::warning::injected"), "control or invisible"),
    (create_issue(title=TITLE_ISSUE + "\u202e"), "control or invisible"),
    (create_issue(title=TITLE_ISSUE + "x" * 200), "over 200"),
    (create_issue(source_id="nope", title="[auto-investigation] [nope] external: x"), "not a source in the registry"),
    (create_issue(source_id="paused", title="[auto-investigation] [paused] external: x"), "not a source in the"),
    (create_issue(source_id="../x"), "source_id must match"),
    (create_issue(source_id="yt-sassoftware\n"), "source_id must match"),
    (create_issue(classification="bad"), "classification must be one of"),
    (create_issue(body_file="comment.md"), "heading '## What failed' exactly once"),
    ({k: v for k, v in create_issue().items() if k != "title"}, "missing keys ['title']"),
])
def test_create_issue_contract_violations_are_skipped(env, capsys, action, reason):
    env.actions([action])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert not fake.find("gh", "issue", "create") and not fake.find("gh", "issue", "comment")
    out = capsys.readouterr().out
    assert "#1 create_issue" in out and ": skipped: " in out and reason in out
    assert "\n::warning" not in out


@pytest.mark.parametrize("body, reason", [
    (ISSUE_BODY.replace("## Diagnosis", "## Analysis"), "'## Diagnosis' exactly once"),
    (ISSUE_BODY + "## Diagnosis\nagain\n", "'## Diagnosis' exactly once"),
    ("## What failed\nx\n## Classification\nx\n## Reproduction output\nx\n## Diagnosis\nx\n## Recommended action\nx\n",
     "out of order"),
    ("# What failed\n", "exactly once"),
])
def test_issue_heading_violations_are_skipped(env, capsys, body, reason):
    env.write("issue.md", body)
    env.actions([create_issue()])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert not fake.find("gh", "issue", "create")
    assert reason in capsys.readouterr().out


def test_extra_headings_are_allowed(env):
    env.write("issue.md", ISSUE_BODY + "## Proposed diff\n```diff\n-a\n+b\n```\n")
    env.actions([create_issue()])
    assert env.main(FakeRunner()) == 0


def test_unknown_keys_are_ignored_and_logged(env, capsys):
    env.actions([create_issue(run_url="https://evil.test/run", labels=["admin"])], mode="pr")
    fake = FakeRunner()
    assert env.main(fake) == 0
    create = fake.find("gh", "issue", "create")[0]
    assert "admin" not in create and "https://evil.test/run" not in fake.bodies[0]
    out = capsys.readouterr().out
    assert "ignored unknown top-level keys ['mode']" in out
    assert "#1 warning: ignored unknown keys ['labels', 'run_url']" in out


def test_a_second_create_issue_for_the_same_source_is_skipped(env, capsys):
    env.actions([create_issue(), create_issue()])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert len(fake.find("gh", "issue", "create")) == 1
    assert "a second create_issue for yt-sassoftware" in capsys.readouterr().out


def test_one_bad_action_does_not_stop_the_others(env, capsys):
    env.actions([create_issue(title="bad"), {"type": "delete_repo"}, "not an object",
                 create_issue(source_id="sas-blogs", title="[auto-investigation] [sas-blogs] external: down")])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert len(fake.find("gh", "issue", "create")) == 1
    out = capsys.readouterr().out
    assert "#2 ?: skipped: unknown action type 'delete_repo'" in out
    assert "#3 ?: skipped: an action must be a JSON object" in out
    assert "#4 create_issue [sas-blogs]: published" in out


def test_a_failing_gh_command_is_reported_without_the_token(env, capsys, monkeypatch):
    token = "ghs_" + "S3cr3tT0ken" * 4
    monkeypatch.setenv("GH_TOKEN", token)
    env.actions([create_issue()])
    fake = FakeRunner()
    fake.on("gh", "issue", "create", returncode=1, stderr=f"HTTP 401: Bad credentials (token {token})")
    assert env.main(fake) == 1
    out = capsys.readouterr().out
    assert "#1 create_issue [yt-sassoftware]: failed:" in out and "Bad credentials" in out
    assert token not in out and "***" in out


@pytest.mark.parametrize("labels", [json.dumps([{"name": "auto-investigation-old"}]), "[]",
                                    ""])  # gh label list prints nothing at all when no label matches
def test_label_is_created_when_missing(env, capsys, labels):
    env.actions([create_issue()])
    fake = FakeRunner()
    fake.on("gh", "label", "list", stdout=labels)
    assert env.main(fake) == 0
    assert fake.find("gh", "label", "create") == [
        ["gh", "label", "create", "auto-investigation", "--repo", REPO, "--color", "5319e7",
         "--description", "Opened by the source-error investigator"]]
    assert "created the auto-investigation label" in capsys.readouterr().out


def test_label_lookup_failure_fails_the_run_but_comments_still_go_out(env, capsys):
    env.actions([comment(), create_issue()])
    fake = FakeRunner()
    fake.on("gh", "label", "list", stdout="<html>rate limited</html>")
    fake.on("gh", "api", f"repos/{REPO}/issues/12", stdout=issue_json(12))
    assert env.main(fake) == 1
    assert [c[:3] for c in fake.writes()] == [["gh", "issue", "comment"]]
    out = capsys.readouterr().out
    assert "error: cannot ensure the auto-investigation label" in out
    assert "#2 create_issue [yt-sassoftware]: failed" in out


def test_label_is_not_touched_by_the_pr_job_or_without_actions(env):
    env.actions([create_issue()])
    fake = FakeRunner()
    assert env.main(fake, mode="pr", kind="pr") == 0
    assert fake.calls == []  # create_issue is for the issues job; nothing to look up
    env.actions([])
    fake = FakeRunner()
    assert env.main(fake) == 0
    assert fake.calls == []


# --------------------------------------------------------------------------------------------------------------
# body files


@pytest.mark.parametrize("name", ["../outside.md", "/etc/passwd", "sub/issue.md", "..", ".hidden.md",
                                  "issue.md\x00", "issue.md\n", "issue.md/", "C:\\x.md", 7, None])
def test_body_file_must_be_a_plain_name_inside_dir(env, capsys, name):
    (env.dir.parent / "outside.md").write_text(ISSUE_BODY, encoding="utf-8")
    (env.dir / "sub").mkdir()
    (env.dir / "sub" / "issue.md").write_text(ISSUE_BODY, encoding="utf-8")
    env.actions([create_issue(body_file=name)])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert not fake.find("gh", "issue", "create")
    assert "body_file must be a plain file name inside --dir" in capsys.readouterr().out


def test_symlinked_body_file_is_rejected(env, capsys):
    outside = env.dir.parent / "secret.md"
    outside.write_text(ISSUE_BODY, encoding="utf-8")
    os.symlink(outside, env.dir / "link.md")
    os.symlink(env.dir / "issue.md", env.dir / "inside-link.md")
    env.actions([create_issue(body_file="link.md"),
                 create_issue(source_id="sas-blogs", title="[auto-investigation] [sas-blogs] external: x",
                              body_file="inside-link.md")])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert not fake.find("gh", "issue", "create")
    out = capsys.readouterr().out
    assert "body_file link.md is a symlink" in out and "body_file inside-link.md is a symlink" in out


def test_missing_directory_and_non_utf8_body_files(env, capsys):
    (env.dir / "folder.md").mkdir()
    (env.dir / "latin1.md").write_bytes(ISSUE_BODY.encode() + "caf\xe9".encode("latin-1"))
    env.write("empty.md", "  \n")
    env.write("nul.md", ISSUE_BODY + "\x00")
    env.actions([comment(body_file="missing.md"), comment(body_file="folder.md"), comment(body_file="latin1.md"),
                 comment(body_file="empty.md"), comment(body_file="nul.md")])
    fake = FakeRunner()
    fake.on("gh", "api", f"repos/{REPO}/issues/12", stdout=issue_json(12))
    assert env.main(fake) == 1
    assert not fake.find("gh", "issue", "comment")
    out = capsys.readouterr().out
    for reason in ("missing.md does not exist", "folder.md is not a regular file", "latin1.md is not UTF-8",
                   "empty.md is empty", "nul.md contains NUL"):
        assert reason in out


def test_body_size_limit(env, capsys):
    pad = "x" * (pub.MAX_BODY_BYTES - len(ISSUE_BODY.encode()))
    env.write("issue.md", ISSUE_BODY + pad)  # exactly the limit
    env.write("big.md", ISSUE_BODY + pad + "y")
    env.actions([create_issue(),
                 create_issue(source_id="sas-blogs", title="[auto-investigation] [sas-blogs] external: x",
                              body_file="big.md")])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert len(fake.find("gh", "issue", "create")) == 1
    assert "big.md is 60,001 bytes, over the 60,000-byte limit" in capsys.readouterr().out


def test_mentions_are_neutralized_and_the_footer_appended(env):
    env.write("issue.md", ISSUE_BODY + "cc @octocat and @SAS/maintainers, mail me@example.com, "
                                       "keep `@` alone and @ space\n")
    env.actions([create_issue(title=TITLE_ISSUE + " for @SASSoftware")])
    fake = FakeRunner()
    assert env.main(fake) == 0
    body = fake.bodies[0]
    zw = "\u200b"
    assert f"@{zw}octocat" in body and f"@{zw}SAS/maintainers" in body
    assert "@octocat" not in body and "@SAS/" not in body
    assert "mail me@example.com" in body  # an email address is not a mention
    assert "`@` alone and @ space" in body
    title = fake.find("gh", "issue", "create")[0][fake.find("gh", "issue", "create")[0].index("--title") + 1]
    assert title == TITLE_ISSUE + f" for @{zw}SASSoftware"
    # the footer: run link from the environment, the untrusted note, the hidden marker last
    assert f"Published by the source-error investigator from workflow run {RUN_URL}" in body
    assert "untrusted data" in body
    assert body.endswith("<!-- auto-investigation source=yt-sassoftware -->\n")


def test_footer_without_a_run_id(env, monkeypatch):
    monkeypatch.delenv("GITHUB_RUN_ID")
    env.actions([create_issue()])
    fake = FakeRunner()
    assert env.main(fake) == 0
    assert "no workflow run link" in fake.bodies[0] and "actions/runs" not in fake.bodies[0]


def test_a_body_carrying_its_own_marker_is_rejected(env, capsys):
    env.write("issue.md", ISSUE_BODY + "<!-- auto-investigation source=sas-blogs -->\n")
    env.actions([create_issue()])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert "reserved marker" in capsys.readouterr().out


def test_neutralize_mentions_unit():
    zw = "\u200b"
    assert pub.neutralize_mentions("@a @-b @1 @ c a@b") == f"@{zw}a @{zw}-b @{zw}1 @ c a@b"


@pytest.mark.parametrize("text, expected", [
    # mentions: start of text, after spaces and punctuation, teams, inside code (GitHub would not ping
    # there, but a fence is easy to fake, so code is not trusted to be inert)
    ("@octocat", "@\u200boctocat"),
    ("(@octocat), [@octocat]", "(@\u200boctocat), [@\u200boctocat]"),
    ("cc @SAS/maintainers", "cc @\u200bSAS/maintainers"),
    ("`@octocat`", "`@\u200boctocat`"),
    ("\u00e9@octocat", "\u00e9@\u200boctocat"),  # GitHub's \W is ASCII: \u00e9 counts as a boundary
    # not mentions: email addresses and other word-character prefixes
    ("mail me@example.com or a.b_c@x.org", "mail me@example.com or a.b_c@x.org"),
    ("x_@octocat", "x_@octocat"),
    # links with a real domain and a path stay intact, in plain text, markdown links and code
    ("GET https://www.youtube.com/@SASSoftware/about -> 200", "GET https://www.youtube.com/@SASSoftware/about -> 200"),
    ("[page](https://www.youtube.com/@SASUsers/videos)", "[page](https://www.youtube.com/@SASUsers/videos)"),
    ("`https://youtube.com/@DavidWeik` then @octocat", "`https://youtube.com/@DavidWeik` then @\u200boctocat"),
    ("http://host.example:8080/a/@b", "http://host.example:8080/a/@b"),
    # not real links, so still neutralized: no domain, or no path before the @
    ("https://@octocat", "https://@\u200boctocat"),
    ("see youtube.com/@SASSoftware", "see youtube.com/@\u200bSASSoftware"),
])
def test_neutralize_mentions_keeps_links_and_emails(text, expected):
    assert pub.neutralize_mentions(text) == expected


# --------------------------------------------------------------------------------------------------------------
# comment targets


def test_comment_on_an_open_labelled_issue(env, capsys):
    env.actions([comment()])
    fake = FakeRunner()
    fake.on("gh", "api", f"repos/{REPO}/issues/12", stdout=issue_json(12))
    assert env.main(fake) == 0
    assert fake.find("gh", "api") == [["gh", "api", f"repos/{REPO}/issues/12"]]
    assert [without_body_path(c) for c in fake.writes()] == [
        ["gh", "issue", "comment", "12", "--repo", REPO, "--body-file", "<body>"]]
    assert fake.bodies[0].startswith(COMMENT_BODY.rstrip())
    assert fake.bodies[0].endswith("<!-- auto-investigation source=yt-sassoftware -->\n")
    assert "#1 comment [yt-sassoftware]: published: comment on #12" in capsys.readouterr().out


@pytest.mark.parametrize("target, reason", [
    (issue_json(12, state="closed"), "#12 is not open"),
    (issue_json(12, labels=("bug",)), "does not have the auto-investigation label"),
    (issue_json(12, labels=()), "does not have the auto-investigation label"),
    (issue_json(12, title="[auto-investigation] [sas-blogs] external: other"),
     "#12 is not an issue for yt-sassoftware: its title does not start with [auto-investigation] [yt-sassoftware]"),
    (issue_json(13), "unexpected answer"),
    ("not json", "cannot read comment target #12"),
])
def test_comment_target_checks(env, capsys, target, reason):
    env.actions([comment()])
    fake = FakeRunner()
    fake.on("gh", "api", f"repos/{REPO}/issues/12", stdout=target)
    assert env.main(fake) == 1
    assert fake.writes() == []
    assert reason in capsys.readouterr().out


def test_comment_target_that_does_not_exist(env, capsys):
    env.actions([comment(number=999)])
    fake = FakeRunner()
    fake.on("gh", "api", f"repos/{REPO}/issues/999", returncode=1, stderr="gh: Not Found (HTTP 404)")
    assert env.main(fake) == 1
    assert fake.writes() == []
    assert "cannot read comment target #999: gh: Not Found (HTTP 404)" in capsys.readouterr().out


@pytest.mark.parametrize("number", [0, -3, True, "12", 1.5, None, 10**12])
def test_comment_number_must_be_a_positive_integer(env, capsys, number):
    env.actions([comment(number=number)])
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert not fake.find("gh", "api")
    assert "number must be a positive integer" in capsys.readouterr().out


def test_comment_routing_between_the_two_jobs(env, capsys):
    env.actions([comment(number=12), comment(number=5, body_file="comment.md")])
    pr_title = "[auto-investigation] [yt-sassoftware] code-bug: fix it"

    issues_job = FakeRunner()
    issues_job.on("gh", "api", f"repos/{REPO}/issues/12", stdout=issue_json(12))
    issues_job.on("gh", "api", f"repos/{REPO}/issues/5", stdout=issue_json(5, pr=True, title=pr_title))
    assert env.main(issues_job, mode="pr", kind="issues") == 0
    assert [c[:4] for c in issues_job.writes()] == [["gh", "issue", "comment", "12"]]
    assert "#2 comment [yt-sassoftware]: not for this job: #5 is a pull request: the --kind pr job publishes it" \
        in capsys.readouterr().out

    pr_job = FakeRunner()
    pr_job.on("gh", "api", f"repos/{REPO}/issues/12", stdout=issue_json(12))
    pr_job.on("gh", "api", f"repos/{REPO}/issues/5", stdout=issue_json(5, pr=True, title=pr_title))
    assert env.main(pr_job, mode="pr", kind="pr") == 0
    assert [without_body_path(c) for c in pr_job.writes()] == [
        ["gh", "pr", "comment", "5", "--repo", REPO, "--body-file", "<body>"]]
    assert "#1 comment [yt-sassoftware]: not for this job: #12 is an issue: the --kind issues job publishes it" \
        in capsys.readouterr().out


def test_report_mode_drops_comments_on_prs(env, capsys):
    env.actions([comment(number=5), comment(number=12)])
    fake = FakeRunner()
    fake.on("gh", "api", f"repos/{REPO}/issues/5", stdout=issue_json(5, pr=True))
    fake.on("gh", "api", f"repos/{REPO}/issues/12", stdout=issue_json(12))
    assert env.main(fake, mode="report", kind="issues") == 1
    assert [c[:4] for c in fake.writes()] == [["gh", "issue", "comment", "12"]]
    assert "#1 comment [yt-sassoftware]: dropped: #5 is a pull request: comments on PRs are not published in " \
           "report mode" in capsys.readouterr().out


# --------------------------------------------------------------------------------------------------------------
# open_pr, with a real git repository and bundle


class GitRepo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write({"README.md": "base\n", "digest/x.py": "X = 1\n"})
        self.base = self.commit("base")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.path, check=True, capture_output=True,
                              text=True).stdout.strip()

    def write(self, files):
        for rel, content in files.items():
            path = self.path / rel
            if content is None:
                path.unlink()
            elif isinstance(content, tuple) and content[0] == "symlink":
                path.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(content[1], path)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def branch(self, name, *commits, start=None):
        """``name`` from ``start`` (default: the base commit) with one commit per dict of files."""
        self.git("switch", "-q", "-c", name, start or self.base)
        for files in commits:
            self.write(files)
            self.commit(f"commit on {name}")
        tip = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "main")
        return tip

    def bundle(self, artifact: Path, *branches, exclude=None):
        """fixes.bundle as the workflow makes it; then the local branches go, as in a fresh checkout."""
        self.git("bundle", "create", str(artifact / "fixes.bundle"), *branches, f"^{exclude or self.base}")
        for branch in branches:
            self.git("branch", "-q", "-D", branch)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "test@example.test")
    return GitRepo(tmp_path / "repo")


FIX = {"digest/x.py": "X = 2\n", "tests/test_x.py": "def test_x():\n    assert True\n"}


def test_open_pr_happy_path(env, repo, capsys):
    tip = repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    env.actions([open_pr()], base_sha=repo.base)
    heads_before = repo.git("for-each-ref", "refs/heads")
    head_before = repo.git("rev-parse", "HEAD")
    fake = FakeRunner(git_cwd=repo.path)
    assert env.main(fake, mode="pr", kind="pr") == 0

    not_local = [without_body_path(c) for c in fake.calls if c[0] == "gh" or c[:2] in (["git", "push"],
                                                                                       ["git", "ls-remote"])]
    assert not_local == [
        ["gh", "pr", "list", "--repo", REPO, "--state", "open", "--json", "number,title,url,labels", "--limit", "100"],
        ["git", "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{BRANCH}"],
        ["gh", "repo", "view", REPO, "--json", "defaultBranchRef"],
        ["git", "push", "origin", f"{PRIVATE_REF}:refs/heads/{BRANCH}"],
        ["gh", "pr", "create", "--repo", REPO, "--base", "main", "--head", BRANCH, "--title", TITLE_PR,
         "--body-file", "<body>"],
        ["gh", "pr", "edit", "9", "--repo", REPO, "--add-label", "auto-investigation"],
    ]
    for push in fake.find("git", "push"):
        assert not any(a.startswith("+") or a in ("-f", "--force", "--force-with-lease", "--mirror") or ":+" in a
                       for a in push)
    fetches = [c for c in fake.calls if "fetch" in c]
    assert fetches and all(c[-1] == f"refs/heads/{BRANCH}:{PRIVATE_REF}" for c in fetches)
    # the fix landed only in the private ref: no branch, no HEAD change
    assert repo.git("rev-parse", PRIVATE_REF) == tip
    assert repo.git("for-each-ref", "refs/heads") == heads_before
    assert repo.git("rev-parse", "HEAD") == head_before
    assert fake.bodies[0].startswith(PR_BODY.rstrip())
    assert fake.bodies[0].endswith("<!-- auto-investigation source=sas-blogs -->\n")
    out = capsys.readouterr().out
    assert "#1 open_pr [sas-blogs]: published" in out and "https://github.com/owner/repo/pull/9" in out


def test_open_pr_label_failure_keeps_the_pr(env, repo, capsys):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    env.actions([open_pr()], base_sha=repo.base)
    fake = FakeRunner(git_cwd=repo.path)
    fake.on("gh", "pr", "edit", returncode=1, stderr="could not add label: 'auto-investigation' not found")
    assert env.main(fake, mode="pr", kind="pr") == 0
    out = capsys.readouterr().out
    assert "#1 open_pr [sas-blogs]: published" in out
    assert "#1 warning: PR opened, but adding the auto-investigation label failed" in out


@pytest.mark.parametrize("branch", ["main", "auto-fix/X-20261025", "auto-fix/x_20261025", "auto-fix/-x",
                                    "auto-fix/x/../../main", "auto-fix/x:refs/heads/main", "+auto-fix/x",
                                    "auto-fix/" + "a" * 82, "auto-fix/x\n", 3])
def test_open_pr_bad_branch_name(env, repo, capsys, branch):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    env.actions([open_pr(branch=branch)], base_sha=repo.base)
    fake = FakeRunner(git_cwd=repo.path)
    assert env.main(fake, mode="pr", kind="pr") == 1
    assert not [c for c in fake.calls if c[0] == "git"]
    assert fake.writes() == []
    assert "branch must match" in capsys.readouterr().out


def _rejected(env, repo, capsys, reason, *, base_sha=None, fake=None):
    env.actions([open_pr()], base_sha=base_sha or repo.base)
    fake = fake or FakeRunner(git_cwd=repo.path)
    assert env.main(fake, mode="pr", kind="pr") == 1
    assert fake.writes() == []
    assert not fake.find("git", "push") and not fake.find("gh", "pr", "create")
    out = capsys.readouterr().out
    assert "#1 open_pr [sas-blogs]: skipped:" in out and reason in out, out
    return fake


def test_open_pr_branch_missing_from_the_bundle(env, repo, capsys):
    repo.branch("auto-fix/other-20261025", FIX)
    repo.bundle(env.dir, "auto-fix/other-20261025")
    _rejected(env, repo, capsys, f"fixes.bundle has no refs/heads/{BRANCH}")


def test_open_pr_without_a_bundle(env, repo, capsys):
    _rejected(env, repo, capsys, "fixes bundle fixes.bundle does not exist")


def test_open_pr_bundle_that_does_not_verify(env, repo, capsys):
    (env.dir / "fixes.bundle").write_bytes(b"# v2 git bundle\nnot really\n")
    _rejected(env, repo, capsys, "fixes.bundle does not verify against this checkout")


@pytest.mark.parametrize("base_sha", ["abc123", "A" * 40, "", "HEAD"])
def test_open_pr_needs_a_full_base_sha(env, repo, capsys, base_sha):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    env.actions([open_pr()], base_sha=base_sha)
    fake = FakeRunner(git_cwd=repo.path)
    assert env.main(fake, mode="pr", kind="pr") == 1
    assert fake.writes() == []
    assert "base_sha must be a full 40-hex commit sha" in capsys.readouterr().out


def test_open_pr_branch_built_on_another_commit(env, repo, capsys):
    old_base = repo.base
    repo.write({"README.md": "newer\n"})
    newer = repo.commit("newer main")
    repo.branch(BRANCH, FIX, start=old_base)
    repo.bundle(env.dir, BRANCH, exclude=old_base)
    _rejected(env, repo, capsys, f"is not built on base_sha {newer[:12]} (merge-base {old_base[:12]})",
              base_sha=newer)


@pytest.mark.parametrize("path", [".github/workflows/evil.yml", ".github/CODEOWNERS", ".claude/settings.json",
                                  ".claude/skills/x/SKILL.md", "uv.lock", "pyproject.toml", ".gitmodules",
                                  "CLAUDE.md", "digest/CLAUDE.md", ".mcp.json", ".GitHub/workflows/x.yml",
                                  "scripts/publish_investigation.py"])
def test_open_pr_forbidden_paths(env, repo, capsys, path):
    repo.branch(BRANCH, {**FIX, path: "changed\n"})
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, repr(path))


def test_open_pr_deleting_a_workflow_is_forbidden_too(env, repo, capsys):
    repo.write({".github/workflows/digest.yml": "on: push\n"})
    repo.base = repo.commit("workflow")
    repo.branch(BRANCH, {**FIX, ".github/workflows/digest.yml": None})
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, "nothing under .github/ may be changed")


def test_open_pr_forbidden_change_hidden_in_an_earlier_commit(env, repo, capsys):
    repo.branch(BRANCH, {".github/workflows/evil.yml": "on: push\n"},
                {".github/workflows/evil.yml": None, **FIX})
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, "nothing under .github/ may be changed")


def test_open_pr_too_many_files(env, repo, capsys):
    repo.branch(BRANCH, {f"tests/fixtures/f{i}.txt": f"{i}\n" for i in range(pub.MAX_CHANGED_FILES + 1)})
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, "changes 26 files, more than 25")


def test_open_pr_too_many_lines(env, repo, capsys):
    repo.branch(BRANCH, {"tests/fixtures/big.txt": "line\n" * (pub.MAX_CHANGED_LINES + 1)})
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, "changes 3,001 lines, more than 3,000")


def test_open_pr_file_too_large(env, repo, capsys):
    repo.branch(BRANCH, {"tests/fixtures/page.html": "a" * (pub.MAX_FILE_BYTES + 1)})
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, "is 524,289 bytes, over 524,288")


def test_open_pr_symlink(env, repo, capsys):
    repo.branch(BRANCH, {**FIX, "tests/fixtures/link": ("symlink", "/etc/passwd")})
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, "a symlink")


def test_open_pr_binary_file(env, repo, capsys):
    repo.branch(BRANCH, FIX)
    repo.git("switch", "-q", BRANCH)
    (repo.path / "tests" / "blob.bin").write_bytes(b"\x00\x01\x02binary")
    repo.commit("binary")
    repo.git("switch", "-q", "main")
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, "binary file 'tests/blob.bin'")


def test_open_pr_merge_commits(env, repo, capsys):
    side = repo.branch("side", {"docs.txt": "side\n"})
    repo.branch(BRANCH, FIX)
    repo.git("switch", "-q", BRANCH)
    repo.git("merge", "-q", "--no-ff", "-m", "merge", side)
    repo.git("switch", "-q", "main")
    repo.git("branch", "-q", "-D", "side")
    repo.bundle(env.dir, BRANCH)
    _rejected(env, repo, capsys, "contains merge commits")


def test_open_pr_when_the_remote_branch_exists(env, repo, capsys):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    fake = FakeRunner(git_cwd=repo.path)
    fake.on("git", "ls-remote", stdout=f"{'1' * 40}\trefs/heads/{BRANCH}\n")
    _rejected(env, repo, capsys, f"branch {BRANCH} already exists on origin", fake=fake)


def test_ls_remote_tail_match_is_not_the_branch(env, repo):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    env.actions([open_pr()], base_sha=repo.base)
    fake = FakeRunner(git_cwd=repo.path)
    fake.on("git", "ls-remote", stdout=f"{'1' * 40}\trefs/heads/other/refs/heads/{BRANCH}\n")
    assert env.main(fake, mode="pr", kind="pr") == 0
    assert fake.find("git", "push")


def test_open_pr_for_a_source_with_an_open_pr_becomes_a_comment(env, repo, capsys):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    env.actions([open_pr()], base_sha=repo.base)
    fake = FakeRunner(git_cwd=repo.path)
    fake.on("gh", "pr", "list", stdout=json.dumps([
        {"number": 5, "title": "[auto-investigation] [sas-blogs] code-bug: older fix", "url": "u5",
         "labels": [{"name": "auto-investigation"}]}]))
    assert env.main(fake, mode="pr", kind="pr") == 0
    assert [without_body_path(c) for c in fake.writes()] == [
        ["gh", "pr", "comment", "5", "--repo", REPO, "--body-file", "<body>"]]
    assert fake.bodies[0].startswith(PR_BODY.rstrip())
    assert "converted to comment: open PR #5 already covers sas-blogs" in capsys.readouterr().out


def test_open_pr_never_opens_a_second_pr_even_if_the_first_lacks_the_label(env, repo, capsys):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    fake = FakeRunner(git_cwd=repo.path)
    fake.on("gh", "pr", "list", stdout=json.dumps([
        {"number": 5, "title": "[auto-investigation] [sas-blogs] code-bug: older fix", "url": "u5", "labels": []}]))
    _rejected(env, repo, capsys, "open PR #5 for sas-blogs lacks the auto-investigation label", fake=fake)


@pytest.mark.parametrize("action, reason", [
    (open_pr(classification="external", title="[auto-investigation] [sas-blogs] external: x"),
     "classification must be code-bug"),
    (open_pr(title="[auto-investigation] [sas-blogs] external: parse the new date format"), "title must look like"),
    (open_pr(body_file="issue.md"), "'## Root cause' exactly once"),
])
def test_open_pr_contract_violations(env, repo, capsys, action, reason):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    env.actions([action], base_sha=repo.base)
    fake = FakeRunner(git_cwd=repo.path)
    assert env.main(fake, mode="pr", kind="pr") == 1
    assert not [c for c in fake.calls if c[0] == "git"]
    assert reason in capsys.readouterr().out


# --------------------------------------------------------------------------------------------------------------
# kinds and modes


def test_kind_pr_needs_mode_pr(env, capsys):
    env.actions([open_pr()])
    fake = FakeRunner()
    assert env.main(fake, mode="report", kind="pr") == 2
    assert fake.calls == []
    assert "--kind pr needs --mode pr" in capsys.readouterr().err


def test_report_mode_drops_open_pr(env, capsys):
    env.actions([open_pr(), create_issue()])
    fake = FakeRunner()
    assert env.main(fake, mode="report", kind="issues") == 1
    assert not [c for c in fake.calls if c[0] == "git"]
    assert len(fake.find("gh", "issue", "create")) == 1
    assert "#1 open_pr [sas-blogs]: dropped: open_pr is not published in report mode" in capsys.readouterr().out


def test_each_job_leaves_the_other_kind_alone(env, capsys):
    env.actions([open_pr(), create_issue()])
    fake = FakeRunner()
    assert env.main(fake, mode="pr", kind="issues") == 0
    assert not [c for c in fake.calls if c[0] == "git"]
    assert "#1 open_pr [sas-blogs]: not for this job: the --kind pr job publishes it" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [
    ["--mode", "report", "--kind", "issues"],
    ["--dir", "x", "--mode", "auto", "--kind", "issues"],
    ["--dir", "x", "--mode", "pr", "--kind", "all"],
])
def test_argparse_usage_errors(argv):
    with pytest.raises(SystemExit) as e:
        pub.main(argv, runner=FakeRunner())
    assert e.value.code == 2


def test_other_usage_errors(env, monkeypatch, tmp_path):
    env.actions([create_issue()])
    fake = FakeRunner()
    assert pub.main(["--dir", str(tmp_path / "nope"), "--mode", "report", "--kind", "issues", "--repo", REPO,
                     "--sources", str(env.sources)], runner=fake) == 2
    monkeypatch.delenv("GITHUB_REPOSITORY")
    assert pub.main(["--dir", str(env.dir), "--mode", "report", "--kind", "issues",
                     "--sources", str(env.sources)], runner=fake) == 2
    for bad_repo in ("owner/repo --x", "owner/repo\n", "owner/..", "../..", "owner/repo/issues"):
        assert pub.main(["--dir", str(env.dir), "--mode", "report", "--kind", "issues", "--repo", bad_repo,
                         "--sources", str(env.sources)], runner=fake) == 2
    assert pub.main(["--dir", str(env.dir), "--mode", "report", "--kind", "issues", "--repo", REPO,
                     "--sources", str(tmp_path / "missing.yaml")], runner=fake) == 2
    assert fake.calls == []


def test_repo_defaults_to_github_repository(env):
    env.actions([create_issue()])
    fake = FakeRunner()
    assert pub.main(["--dir", str(env.dir), "--mode", "report", "--kind", "issues",
                     "--sources", str(env.sources)], runner=fake) == 0
    assert fake.find("gh", "issue", "create")[0][3:5] == ["--repo", REPO]


# --------------------------------------------------------------------------------------------------------------
# dry run: the real Runner, with subprocess.run recording what actually runs


@pytest.mark.parametrize("argv, mutating", [
    (["git", "push", "origin", "a:b"], True),
    (["git", "-c", "x=y", "push"], True),
    (["git", "-c", "fetch.fsckObjects=true", "fetch", "b", "x:y"], False),
    (["git", "diff", "--raw"], False),
    (["git", "ls-remote", "origin"], False),
    (["gh", "issue", "create"], True),
    (["gh", "issue", "comment", "1"], True),
    (["gh", "pr", "create"], True),
    (["gh", "pr", "comment", "1"], True),
    (["gh", "pr", "edit", "1"], True),
    (["gh", "label", "create", "x"], True),
    (["gh", "issue", "list"], False),
    (["gh", "pr", "list"], False),
    (["gh", "repo", "view", "o/r"], False),
    (["gh", "label", "list"], False),
    (["gh", "api", "repos/o/r/issues/1"], False),
    (["gh", "api", "repos/o/r/issues/1", "-X", "PATCH"], True),
    (["gh", "api", "-f", "body=x", "repos/o/r/issues/1/comments"], True),
    (["gh", "api", "--method=POST", "repos/o/r/labels"], True),
    (["rm", "-rf", "/"], True),
    ([], True),
])
def test_is_mutating(argv, mutating):
    assert pub.is_mutating(argv) is mutating


def test_dry_run_runs_reads_and_only_prints_writes(env, repo, capsys, monkeypatch):
    repo.branch(BRANCH, FIX)
    repo.bundle(env.dir, BRANCH)
    real_run = subprocess.run
    executed: list[list[str]] = []
    canned = {("gh", "label", "list"): "[]", ("gh", "issue", "list"): "[]", ("gh", "pr", "list"): "[]",
              ("gh", "repo", "view"): json.dumps({"defaultBranchRef": {"name": "main"}})}

    def recording_run(argv, **kwargs):
        assert isinstance(argv, list) and not kwargs.get("shell")
        executed.append(list(argv))
        if argv[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(argv, 2, b"", b"")
        if argv[0] == "git":
            return real_run(argv, **kwargs)
        for prefix, stdout in canned.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return subprocess.CompletedProcess(argv, 0, stdout.encode(), b"")
        raise AssertionError(f"executed a command that should only be printed: {argv}")

    monkeypatch.setattr(pub.subprocess, "run", recording_run)
    env.actions([create_issue(), open_pr()], base_sha=repo.base)
    runner = pub.Runner(cwd=repo.path, dry_run=True)
    assert env.main(runner, mode="pr", kind="issues", extra=["--dry-run"]) == 0
    assert env.main(runner, mode="pr", kind="pr", extra=["--dry-run"]) == 0

    assert executed and not [c for c in executed if pub.is_mutating(c)]
    assert not [c for c in executed if c[:2] == ["git", "push"] or c[:3] in (
        ["gh", "issue", "create"], ["gh", "label", "create"], ["gh", "pr", "create"], ["gh", "pr", "edit"])]
    assert ["git", "bundle", "verify", str(env.dir.resolve() / "fixes.bundle")] in executed
    out = capsys.readouterr().out
    assert "(dry run)" in out
    assert "dry-run: would run: gh label create auto-investigation --repo owner/repo --color 5319e7" in out
    assert f"dry-run: would run: gh issue create --repo owner/repo --title '{TITLE_ISSUE}' --body-file" in out
    assert f"dry-run: would run: git push origin {PRIVATE_REF}:refs/heads/{BRANCH}" in out
    assert f"dry-run: would run: gh pr create --repo owner/repo --base main --head {BRANCH}" in out
    assert f"dry-run: would run: gh pr edit {BRANCH} --repo owner/repo --add-label auto-investigation" in out
    assert "the auto-investigation label is missing: a real run creates it" in out
    assert "#1 create_issue [yt-sassoftware]: published (dry run)" in out
    assert "#2 open_pr [sas-blogs]: published (dry run)" in out


# --------------------------------------------------------------------------------------------------------------
# actions.json problems and the step summary


@pytest.mark.parametrize("content, reason", [
    (None, "actions.json does not exist"),
    ("{not json", "not valid JSON"),
    ('{"schema_version": 1, "actions": [NaN]}', "not valid JSON"),
    ('{"schema_version": 1, "actions": [], "actions": []}', "duplicate keys ['actions']"),
    ("[]", "must be a JSON object"),
    ('{"schema_version": 2, "actions": []}', "schema_version must be 1"),
    ('{"schema_version": "1", "actions": []}', "schema_version must be 1"),
    ('{"schema_version": true, "actions": []}', "schema_version must be 1"),
    ('{"schema_version": 1}', "'actions' must be a list"),
    ('{"schema_version": 1, "actions": {}}', "'actions' must be a list"),
    (json.dumps({"schema_version": 1, "actions": [create_issue()] * 7}), "7 actions, more than the 6 allowed"),
    (b"\xff\xfe{}", "not UTF-8"),
])
def test_invalid_actions_file_publishes_nothing(env, capsys, content, reason):
    path = env.dir / "actions.json"
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif content is not None:
        path.write_text(content, encoding="utf-8")
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert fake.calls == []
    out = capsys.readouterr().out
    assert reason in out and "nothing published" in out


def test_symlinked_actions_file_is_rejected(env, capsys):
    real = env.dir.parent / "elsewhere.json"
    real.write_text(json.dumps({"schema_version": 1, "actions": [create_issue()]}), encoding="utf-8")
    os.symlink(real, env.dir / "actions.json")
    fake = FakeRunner()
    assert env.main(fake) == 1
    assert fake.calls == []
    assert "actions.json is a symlink" in capsys.readouterr().out


def test_step_summary(env, tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    env.actions([create_issue(), create_issue(title="bad [x](https://evil.test) <img>")])
    assert env.main(FakeRunner()) == 1
    text = summary.read_text(encoding="utf-8")
    assert "### Investigation publish: --kind issues, --mode report" in text
    assert "**#1 create_issue** `yt-sassoftware`: published<br>title: \\[auto-investigation\\]" in text
    assert "https://github.com/owner/repo/issues/8" in text
    assert "**#2 create_issue** `yt-sassoftware`: skipped" in text
    assert "](https://evil.test)" not in text and "<img>" not in text


def test_step_summary_for_an_invalid_file(env, tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert env.main(FakeRunner()) == 1
    assert "actions.json rejected, nothing published" in summary.read_text(encoding="utf-8")


def test_no_actions_is_fine(env, capsys):
    env.actions([])
    assert env.main(FakeRunner()) == 0
    assert "no actions" in capsys.readouterr().out
