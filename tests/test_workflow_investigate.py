"""The investigator's guard rails in .github/workflows/digest.yml: job permissions, secrets, tool lists.

The agent's safety rests on these settings, not on its instructions, so they are pinned here.
A few step scripts are also run with bash on fake inputs (the mode check, the has_errors count,
the sources check).
"""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "digest.yml"
INVESTIGATOR_JOBS = ("investigate", "publish-issues", "publish-pr")
DIGEST_SECRETS = {"ANTHROPIC_API_KEY", "SMTP_SERVER", "SMTP_PORT", "EMAIL_USERNAME", "EMAIL_PASSWORD",
                  "ADMIN_EMAIL", "FIREBASE_SERVICE_ACCOUNT"}

needs_bash = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


@pytest.fixture(scope="module")
def wf():
    return yaml.safe_load(WORKFLOW.read_text())


@pytest.fixture(scope="module")
def jobs(wf):
    return wf["jobs"]


def _dump(obj) -> str:
    # No line folding, so an expression is never split across lines.
    return yaml.safe_dump(obj, width=float("inf"), sort_keys=False)


def _secret_refs(obj) -> set[str]:
    """Names of the secrets used in the ${{ }} expressions of obj; '<all>' for a bare `secrets`."""
    names = set()
    for expr in re.findall(r"\$\{\{(.*?)\}\}", _dump(obj)):
        for m in re.finditer(r"\bsecrets\b(?:\s*\.\s*([A-Za-z0-9_-]+)|\s*\[\s*['\"]([^'\"]+)['\"]\s*\])?", expr):
            names.add(m.group(1) or m.group(2) or "<all>")
    return names


def _step(job, name):
    matches = [s for s in job["steps"] if s.get("name") == name]
    assert len(matches) == 1, f"expected one step named {name!r}"
    return matches[0]


def _action_step(jobs):
    steps = [s for s in jobs["investigate"]["steps"] if str(s.get("uses", "")).startswith("anthropics/claude-code-action")]
    assert len(steps) == 1
    return steps[0]


def _tools(jobs, name) -> list[str]:
    value = jobs["investigate"]["env"][name]
    assert isinstance(value, str) and value
    assert ", " not in value and value == value.strip(), f"{name}: comma-separated with no spaces after the commas"
    return value.split(",")


def _run_step(script: str, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    base = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
    return subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=cwd, env={**base, **env},
                          capture_output=True, text=True, timeout=60)


# --- workflow level and the digest job ---

def test_workflow_parses_with_all_jobs(wf, jobs):
    assert True in wf  # `on:` (PyYAML reads the key as the boolean True)
    assert set(jobs) == {"digest", *INVESTIGATOR_JOBS}


def test_no_workflow_level_permissions_or_concurrency(wf):
    assert "permissions" not in wf
    assert "concurrency" not in wf


def test_digest_job_keeps_its_permissions_and_concurrency(jobs):
    digest = jobs["digest"]
    assert digest["permissions"] == {"contents": "write"}
    assert digest["concurrency"]["group"] == "digest"
    assert digest["concurrency"]["cancel-in-progress"] is False
    assert "has_errors" in digest["outputs"]
    assert "steps.errors.outputs.has_errors" in digest["outputs"]["has_errors"]


def test_digest_job_writes_errors_json_and_keeps_its_secrets(jobs):
    digest = jobs["digest"]
    run = _step(digest, "Run digest")
    assert "--errors-json out/errors.json" in run["run"]
    assert '--sources "$DIGEST_SOURCES"' in run["run"]
    assert "env.MODE == 'dry-run'" in run["env"]["DIGEST_DRY_RUN"]
    assert DIGEST_SECRETS <= _secret_refs(digest)
    upload = _step(digest, "Upload errors for the investigator")
    assert upload["with"]["path"] == "out/errors.json"
    assert "steps.errors.outputs.has_errors == 'true'" in upload["if"]


def test_only_digest_references_email_and_firebase_secrets(jobs):
    pattern = re.compile(r"\b(SMTP_[A-Z0-9_]*|EMAIL_[A-Z0-9_]*|ADMIN_EMAIL|FIREBASE_[A-Z0-9_]*)\b")
    for name, job in jobs.items():
        if name != "digest":
            assert not pattern.findall(_dump(job)), f"job {name} references email or Firebase settings"


# --- the investigate job ---

def test_investigate_permissions_are_read_only(jobs):
    assert jobs["investigate"]["permissions"] == {"contents": "read", "issues": "read", "pull-requests": "read"}


def test_investigator_jobs_have_only_the_fixer_key(jobs):
    assert _secret_refs(jobs["investigate"]) == {"FIXER_ANTHROPIC_API_KEY"}
    assert _secret_refs(jobs["publish-issues"]) == set()
    assert _secret_refs(jobs["publish-pr"]) == set()


def test_investigate_runs_dry_with_a_scrubbed_read_only_agent(jobs):
    inv = jobs["investigate"]
    assert inv["env"]["DIGEST_DRY_RUN"] == "1"
    assert isinstance(inv["timeout-minutes"], int) and inv["timeout-minutes"] > 0
    step = _action_step(jobs)
    assert step["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "1"
    assert step["with"]["github_token"] == "${{ github.token }}"
    assert step["with"]["anthropic_api_key"] == "${{ secrets.FIXER_ANTHROPIC_API_KEY }}"
    assert "show_full_output" not in step["with"]
    args = step["with"]["claude_args"]
    assert "--max-turns" in args
    assert '--allowedTools "${{ steps.mode.outputs.allowed }}"' in args
    assert '--disallowedTools "${{ steps.mode.outputs.denied }}"' in args


def test_investigate_prompt_holds_no_error_text(jobs):
    prompt = _action_step(jobs)["with"]["prompt"]
    assert prompt.startswith("/investigate-source-errors .investigation/in/errors.json ")
    exprs = set(re.findall(r"\$\{\{\s*(.*?)\s*\}\}", prompt))
    assert exprs == {"steps.mode.outputs.mode", "github.server_url", "github.repository", "github.run_id",
                     "steps.mode.outputs.sources"}


def test_investigate_runs_only_after_source_errors(jobs):
    inv = jobs["investigate"]
    assert inv["needs"] == "digest"
    assert "needs.digest.outputs.has_errors == 'true'" in inv["if"]
    assert "!cancelled()" in inv["if"]
    assert "inputs.investigate" in inv["if"]


def test_auto_fix_mode_is_report_off_main(jobs):
    assert jobs["investigate"]["env"]["AUTO_FIX_MODE"] == (
        "${{ github.ref == 'refs/heads/main' && vars.AUTO_FIX_MODE || 'report' }}")


# --- tool lists ---

def test_deny_list_blocks_push_web_and_workflows(jobs):
    deny = _tools(jobs, "TOOLS_DENY_COMMON")
    for rule in ("Bash(git push *)", "WebFetch", "WebSearch", "Edit(./.github/**)", "Edit(./.claude/**)",
                 "Edit(./CLAUDE.md)", "Edit(./pyproject.toml)", "Edit(./uv.lock)",
                 "Bash(gh api *)", "Bash(uv run --frozen python -m digest run *)"):
        assert rule in deny


def test_common_allow_list_cannot_edit_commit_or_write_to_github(jobs):
    allow = _tools(jobs, "TOOLS_ALLOW_COMMON")
    assert "Edit" not in allow and "Write" not in allow
    assert [r for r in allow if r.startswith("Edit")] == ["Edit(./.investigation/**)"]
    for word in ("git commit", "git push", "git add", "gh issue create", "gh pr create", "gh api"):
        assert not any(word in r for r in allow), word



def test_the_agent_has_no_gh_and_reads_a_filtered_history(jobs):
    """Public repo: anyone can comment on an issue. The agent gets no `gh`; a step before it saves the
    earlier issues and PRs with only trusted authors' text, using the read-only token and no secret."""
    for name in ("TOOLS_ALLOW_COMMON", "TOOLS_ALLOW_PR"):
        assert not any(r.startswith("Bash(gh") for r in _tools(jobs, name)), name
    assert "Bash(gh *)" in _tools(jobs, "TOOLS_DENY_COMMON")
    inv = jobs["investigate"]
    names = [s.get("name") for s in inv["steps"]]
    assert names.index("Prepare the investigation folders") < names.index("Collect earlier investigations") \
        < names.index("Investigate")
    step = _step(inv, "Collect earlier investigations")
    assert "scripts/investigation_history.py" in step["run"] and ".investigation/history.json" in step["run"]
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}"}
    assert "continue-on-error" not in step  # no history -> no agent (it would open duplicates)
    assert inv["permissions"] == {"contents": "read", "issues": "read", "pull-requests": "read"}

def test_pr_allow_list_has_no_push(jobs):
    allow_pr = _tools(jobs, "TOOLS_ALLOW_PR")
    assert "Edit" in allow_pr and "Bash(git commit *)" in allow_pr
    assert not any("push" in r for r in allow_pr)


def test_report_deny_list_blocks_commits(jobs):
    deny_report = _tools(jobs, "TOOLS_DENY_REPORT")
    assert "Bash(git commit *)" in deny_report
    assert "Bash(git add *)" in deny_report


@needs_bash
@pytest.mark.parametrize("auto_fix_mode, expect", [
    ("", "report"), ("report", "report"), ("pr", "pr"), ("PR", None), ("pr; true", None),
])
def test_mode_step_builds_the_tool_lists(jobs, tmp_path, auto_fix_mode, expect):
    inv = jobs["investigate"]
    out = tmp_path / "out"
    env = {k: inv["env"][k] for k in ("TOOLS_ALLOW_COMMON", "TOOLS_ALLOW_PR", "TOOLS_DENY_COMMON", "TOOLS_DENY_REPORT")}
    env |= {"AUTO_FIX_MODE": auto_fix_mode, "GITHUB_OUTPUT": str(out), "GITHUB_REF": "refs/heads/main",
            "DIGEST_SOURCES": "sources.yaml"}
    proc = _run_step(_step(inv, "Check investigator mode")["run"], env, tmp_path)
    if expect is None:
        assert proc.returncode == 1 and "::error::" in proc.stdout
        assert not out.exists()
        return
    assert proc.returncode == 0, proc.stdout + proc.stderr
    outputs = dict(line.split("=", 1) for line in out.read_text().splitlines())
    allowed, denied = outputs["allowed"].split(","), outputs["denied"].split(",")
    assert outputs["mode"] == expect
    assert outputs["sources"] == "sources.yaml"
    assert "Bash(git push *)" in denied and "Bash(git push *)" not in allowed
    if expect == "report":
        assert "Edit" not in allowed and "Bash(git commit *)" not in allowed
        assert "Bash(git commit *)" in denied
    else:
        assert "Edit" in allowed and "Bash(git commit *)" in allowed
        assert "Bash(git commit *)" not in denied


# --- the publish jobs ---

def test_publish_jobs_permissions_and_conditions(jobs):
    issues, pr = jobs["publish-issues"], jobs["publish-pr"]
    assert issues["permissions"] == {"contents": "read", "issues": "write"}
    assert pr["permissions"] == {"contents": "write", "pull-requests": "write"}
    assert issues["needs"] == "investigate"
    assert pr["needs"] == ["investigate", "publish-issues"]  # the issues job creates the label first
    assert pr["if"].startswith("${{ !cancelled()")  # still runs when publish-issues failed
    assert "needs.investigate.outputs.has_actions == 'true'" in issues["if"]
    assert "needs.investigate.outputs.mode == 'pr'" in pr["if"]
    assert "needs.investigate.outputs.has_actions == 'true'" in pr["if"]
    assert "--kind issues" in _step(issues, "Publish issues and comments")["run"]
    assert "--kind pr" in _step(pr, "Publish fix PRs")["run"]


def test_no_job_can_mint_an_oidc_token(jobs):
    for name, job in jobs.items():
        assert "id-token" not in job.get("permissions", {}), name


# --- step scripts on fake inputs ---

@needs_bash
@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize("content, expect", [
    (None, "false"),
    ('{"schema_version": 1, "errors": []}', "false"),
    ('{"schema_version": 1, "errors": [{"source_id": "a"}, {"source_id": "b"}]}', "true"),
    ('{"errors": "abc"}', "false"),
    ("not json", "false"),
])
def test_errors_step_sets_has_errors(jobs, tmp_path, content, expect):
    (tmp_path / "out").mkdir()
    if content is not None:
        (tmp_path / "out" / "errors.json").write_text(content)
    out = tmp_path / "gh_output"
    env = {"GITHUB_OUTPUT": str(out), "GITHUB_RUN_ID": "7", "GITHUB_RUN_ATTEMPT": "1"}
    proc = _run_step(_step(jobs["digest"], "Errors for the investigator")["run"], env, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert out.read_text() == f"artifact=errors-7-1\nhas_errors={expect}\n"


@needs_bash
@pytest.mark.parametrize("sources, mode, ok", [
    ("sources.yaml", "send", True),
    ("sources.yaml", "dry-run", True),
    ("tests/fixtures/sources_broken.yaml", "dry-run", True),
    ("tests/fixtures/sources_broken.yaml", "scheduled", False),
    ("tests/fixtures/sources_broken.yaml", "preview", False),
    ("tests/fixtures/../sources.yaml", "dry-run", False),
    ("tests/fixtures/sub/x.yaml", "dry-run", False),
    ("other.yaml", "dry-run", False),
    ("tests/fixtures/x.yaml\nfoo", "dry-run", False),
])
def test_check_step_validates_the_sources_input(jobs, tmp_path, sources, mode, ok):
    env = {"MODE": mode, "IS_MAIN": "true", "BOOTSTRAP": "false", "DIGEST_SUBSCRIBERS": "firestore",
           "PREVIEW_AS": "tzuf" if mode == "preview" else "", "DIGEST_SOURCES": sources,
           "GITHUB_OUTPUT": str(tmp_path / "gh_output")}
    proc = _run_step(_step(jobs["digest"], "Check mode and inputs")["run"], env, tmp_path)
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    if ok:
        assert (tmp_path / "gh_output").read_text() == f"sources={sources}\n"
    else:
        assert "::error::" in proc.stdout and sources not in proc.stdout


@needs_bash
@pytest.mark.parametrize("sources, ok", [
    ("sources.yaml", True),
    ("tests/fixtures/sources_broken.yaml", True),
    ("tests/fixtures/../sources.yaml", False),
    ("x; rm -rf /", False),
])
def test_mode_step_checks_the_registry_again(jobs, tmp_path, sources, ok):
    inv = jobs["investigate"]
    out = tmp_path / "out"
    env = {k: inv["env"][k] for k in ("TOOLS_ALLOW_COMMON", "TOOLS_ALLOW_PR", "TOOLS_DENY_COMMON", "TOOLS_DENY_REPORT")}
    env |= {"AUTO_FIX_MODE": "report", "GITHUB_OUTPUT": str(out), "GITHUB_REF": "refs/heads/main",
            "DIGEST_SOURCES": sources}
    proc = _run_step(_step(inv, "Check investigator mode")["run"], env, tmp_path)
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    if not ok:
        assert not out.exists() and sources not in proc.stdout


# --- re-runs, registries and isolation ---

def test_artifact_names_come_from_the_uploading_job(jobs):
    """A "Re-run failed jobs" has a new run_attempt: downloads must use the name the upstream job
    (from the first attempt) uploaded under, never one rebuilt from run_attempt."""
    digest, inv = jobs["digest"], jobs["investigate"]
    assert "steps.errors.outputs.artifact" in digest["outputs"]["errors_artifact"]
    assert _step(digest, "Upload errors for the investigator")["with"]["name"] == "${{ steps.errors.outputs.artifact }}"
    assert _step(inv, "Download the errors")["with"]["name"] == "${{ needs.digest.outputs.errors_artifact }}"
    assert "steps.collect.outputs.artifact" in inv["outputs"]["investigation_artifact"]
    assert _step(inv, "Upload the investigation")["with"]["name"] == "${{ steps.collect.outputs.artifact }}"
    for name in ("publish-issues", "publish-pr"):
        assert _step(jobs[name], "Download the investigation")["with"]["name"] == (
            "${{ needs.investigate.outputs.investigation_artifact }}")
    for name, job in jobs.items():
        for step in job["steps"]:
            if "download-artifact" in str(step.get("uses", "")):
                assert "run_attempt" not in step["with"]["name"], name


def test_the_registry_flows_from_digest_to_the_publish_jobs(jobs):
    assert "steps.inputs.outputs.sources" in jobs["digest"]["outputs"]["sources"]
    inv = jobs["investigate"]
    assert inv["env"]["DIGEST_SOURCES"] == "${{ needs.digest.outputs.sources || 'sources.yaml' }}"
    assert "steps.mode.outputs.sources" in inv["outputs"]["sources"]
    for name, step_name in (("publish-issues", "Publish issues and comments"), ("publish-pr", "Publish fix PRs")):
        step = _step(jobs[name], step_name)
        assert step["env"]["DIGEST_SOURCES"] == "${{ needs.investigate.outputs.sources }}"
        assert '--sources "${DIGEST_SOURCES:-sources.yaml}"' in step["run"]


def test_publish_jobs_have_separate_concurrency_groups(jobs):
    groups = [jobs[n]["concurrency"]["group"] for n in ("publish-issues", "publish-pr")]
    assert len(set(groups)) == 2


def test_subprocess_isolation_is_installed_before_the_agent(jobs):
    names = [s.get("name") for s in jobs["investigate"]["steps"]]
    assert names.index("Install subprocess isolation") < names.index("Investigate")
    run = _step(jobs["investigate"], "Install subprocess isolation")["run"]
    assert "bubblewrap" in run and "apparmor_restrict_unprivileged_userns=0" in run


@needs_bash
@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
def test_a_failed_agent_says_why_without_the_transcript(jobs, tmp_path):
    """Only the final result's summary line and the head of its text reach the log."""
    names = [s.get("name") for s in jobs["investigate"]["steps"]]
    assert names.index("Investigate") < names.index("Why the agent stopped") < names.index("Collect the investigation")
    step = _step(jobs["investigate"], "Why the agent stopped")
    assert step["if"] == "always() && steps.investigate.outcome == 'failure'"
    transcript = [
        {"type": "system", "subtype": "init"},
        {"type": "user", "message": "PAGE CONTENT THAT MUST NOT BE PRINTED"},
        {"type": "result", "subtype": "success", "is_error": True, "num_turns": 1, "total_cost_usd": 0,
         "result": "Invalid API key " + "x" * 1000},
    ]
    exec_file = tmp_path / "exec.json"
    exec_file.write_text(json.dumps(transcript))
    proc = _run_step(step["run"], {"EXECUTION_FILE": str(exec_file), "RUNNER_TEMP": str(tmp_path)}, tmp_path)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0] == "subtype=success is_error=true turns=1 cost_usd=0"
    assert lines[1].startswith("Invalid API key") and len(lines[1]) == 500
    assert "PAGE CONTENT" not in proc.stdout


_FAKE_CURL = """#!/usr/bin/env bash
# Records its argv and the header file it was given, writes the canned response, prints the status.
out=""; headers=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift ;;
    -H) case "$2" in @*) headers="${2#@}" ;; esac; shift ;;
  esac
  printf '%s\\n' "$1" >> "$FAKE_DIR/argv"
  shift
done
cp "$headers" "$FAKE_DIR/headers"
cp "$FAKE_DIR/canned.json" "$out"
cat "$FAKE_DIR/status"
"""


@needs_bash
@pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")
@pytest.mark.parametrize("status, canned, key, ok, expect", [
    ("400", {"type": "error", "error": {"type": "invalid_request_error",
                                        "message": "Your credit balance is too low to access the Anthropic API."}},
     "sk-ant-test-secret-1234567890", False, "(HTTP 400): invalid_request_error: Your credit balance is too low"),
    ("200", {"type": "message", "content": [{"type": "text", "text": "pong"}]},
     "sk-ant-test-secret-1234567890", True, "The investigator key works with claude-sonnet-5-5."),
    ("200", {}, "", False, "The FIXER_ANTHROPIC_API_KEY secret is not set."),
])
def test_key_check_stops_early_with_the_api_error_and_never_shows_the_key(jobs, tmp_path, status, canned, key, ok,
                                                                          expect):
    inv = jobs["investigate"]
    names = [s.get("name") for s in inv["steps"]]
    assert names.index("Check investigator mode") < names.index("Check the investigator key") < names.index(
        "Check out code")
    step = _step(inv, "Check the investigator key")
    assert step["env"] == {"ANTHROPIC_API_KEY": "${{ secrets.FIXER_ANTHROPIC_API_KEY }}"}
    assert "--model ${{ env.FIXER_MODEL }}" in _action_step(jobs)["with"]["claude_args"]

    fake = tmp_path / "fake"
    (fake / "bin").mkdir(parents=True)
    curl = fake / "bin" / "curl"
    curl.write_text(_FAKE_CURL)
    curl.chmod(0o755)
    (fake / "canned.json").write_text(json.dumps(canned))
    (fake / "status").write_text(status)
    env = {"PATH": f"{fake / 'bin'}:{os.environ['PATH']}", "FAKE_DIR": str(fake), "RUNNER_TEMP": str(tmp_path),
           "FIXER_MODEL": "claude-sonnet-5-5", "ANTHROPIC_API_KEY": key}
    proc = _run_step(step["run"], env, tmp_path)
    assert (proc.returncode == 0) is ok, proc.stdout + proc.stderr
    assert expect in proc.stdout
    if key:
        assert key not in proc.stdout + proc.stderr
        assert key not in (fake / "argv").read_text()  # never on the command line
        assert f"x-api-key: {key}" in (fake / "headers").read_text()
        assert '"model":"claude-sonnet-5-5"' in (fake / "argv").read_text()
        assert '"max_tokens":32000' in (fake / "argv").read_text()  # agent-sized, not a 16-token ping
    assert not list(tmp_path.glob("key-check-*")), "the header and response files are removed"


_FAKE_INSTALLER_CURL = r"""#!/usr/bin/env bash
# Stands in for `curl -fsSL https://claude.ai/install.sh`: prints an installer that puts a fake
# claude in ~/.local/bin, which reports its version, entrypoint and arguments.
cat << 'INSTALLER'
version="${1:?}"
mkdir -p "$HOME/.local/bin"
cat > "$HOME/.local/bin/claude" << CLAUDE
#!/usr/bin/env bash
if [ "\$1" = --version ]; then echo "$version (fake Claude Code)"; exit 0; fi
printf 'entrypoint=%s\n' "\$CLAUDE_CODE_ENTRYPOINT"
printf 'arg=%s\n' "\$@"
CLAUDE
chmod +x "$HOME/.local/bin/claude"
INSTALLER
"""


@needs_bash
def test_the_action_runs_claude_code_through_the_entrypoint_wrapper(jobs, tmp_path):
    """claude-code-action's entrypoint is refused for credit on this org (2026-10-29): the action
    must get our wrapper, which starts the same pinned Claude Code as sdk-ts and passes every
    argument through untouched."""
    inv = jobs["investigate"]
    names = [s.get("name") for s in inv["steps"]]
    assert names.index("Install subprocess isolation") < names.index(
        "Install Claude Code behind an entrypoint wrapper") < names.index("Investigate")
    step = _step(inv, "Install Claude Code behind an entrypoint wrapper")
    assert step["id"] == "claude"
    assert step["env"]["CLAUDE_CODE_VERSION"] == "2.1.312"
    assert _action_step(jobs)["with"]["path_to_claude_code_executable"] == "${{ steps.claude.outputs.path }}"

    home, bin_dir, runner_temp = tmp_path / "home", tmp_path / "bin", tmp_path / "temp"
    for d in (home, bin_dir, runner_temp):
        d.mkdir()
    (bin_dir / "curl").write_text(_FAKE_INSTALLER_CURL)
    (bin_dir / "curl").chmod(0o755)
    out = tmp_path / "gh_output"
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home), "RUNNER_TEMP": str(runner_temp),
           "GITHUB_OUTPUT": str(out), "CLAUDE_CODE_VERSION": "2.1.312"}
    proc = _run_step(step["run"], env, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "2.1.312 (fake Claude Code)" in proc.stdout
    wrapper = out.read_text().strip().removeprefix("path=")
    assert wrapper == str(runner_temp / "claude-wrapper" / "claude")

    run = subprocess.run([wrapper, "-p", "/investigate-source-errors a b", "--model", "x y"], capture_output=True,
                         text=True, timeout=30, env={**env, "CLAUDE_CODE_ENTRYPOINT": "claude-code-github-action"})
    assert run.returncode == 0, run.stderr
    assert run.stdout.splitlines() == ["entrypoint=sdk-ts", "arg=-p", "arg=/investigate-source-errors a b",
                                       "arg=--model", "arg=x y"]
