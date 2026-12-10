# SAS daily digest

Pipeline that fetches SAS blogs, the SAS Communities library, YouTube channels and GitHub, dedupes against a
SQLite store, scores and summarizes new items with one shared Claude call against the topic tree
(`topics.yaml`), and emails each subscriber their own issue (daily, weekly or monthly; HTML + plain
text) at about 07:15 Asia/Jerusalem from GitHub Actions. Source health goes to a separate admin email.

So the collection is shared (one fetch, one Claude call a morning) and the emails are per subscriber.
People sign up, and pick their topics and cadence, on https://sas-digest-subscribe.web.app; their records live
in Firestore and are read at every run. How to run, operate and administer it is below; day-to-day
subscriber changes are in the [Admin runbook](#admin-runbook).

## Sources

Defined in `sources.yaml` (`enabled: false` or a commented entry = off):

| id | What | How |
|---|---|---|
| `sas-blogs` | SAS Blogs, all topics | legacy HTML scraper |
| `sas-communities` | SAS Communities Library (alert after 7 quiet days); title from the URL slug, no author/snippet | `sitemap` fetcher on the `sitemap_library.xml.gz` that robots.txt advertises (the listing page is behind a Cloudflare challenge for datacenter IPs); fallback: legacy scraper with headless Chromium (Playwright), which works from residential IPs only |
| `yt-sassoftware` | YouTube @SASSoftware | channel-page scraper, fallback: channel Atom feed |
| `yt-sasusers` | YouTube @SASUsers | channel-page scraper, fallback: channel Atom feed |
| `yt-davidweik` | YouTube @DavidWeik (alert after 60 quiet days) | channel-page scraper, fallback: channel Atom feed |
| `gh-sassoftware` | GitHub `sassoftware`: all public, non-archived, non-fork repos; one item per repo per complete UTC day; commit messages only (PR merge commits show as `PR #N: title`; bots and other merges dropped) | GitHub REST API (`GITHUB_TOKEN` optional) |

A source may set `fallback: {type: ..., <keys>}` (one level), tried when its primary fetch fails. A fallback that works raises no alert: the run stats record it (`stats.sources.<id>.fallback_used`, `primary_error`, `primary_failing_days`), and the digest shows a "degraded" alert only once the primary has failed on every run for `fallback_alert_after_days` calendar days (default 7), e.g. "Feed unavailable for 7 days; using the channel-page fallback". If the fallback fails too, the alert is "failed". The YouTube sources use it: channel-page scraper (`youtube_page`) first, Atom feed (retried on 404/429/5xx/timeouts, `retries` default 2) as fallback. The feed was demoted because it returned 404 at every 04:10 UTC run from 2026-10-15.

Debugging a scraper: with `DIGEST_DEBUG_DIR=<dir>` (workflow: run it manually with `debug: true`, which saves to `out/debug` inside the run artifact) the Communities fallback scraper saves each rendered page (`communities_p<n>.html`) and `communities_meta.json`, and the YouTube page scraper saves each channel page (`youtube_<handle>.html`).

"What's New in SAS Viya" was evaluated and is not used: documentation.sas.com serves a bot
challenge and its robots.txt disallows unnamed crawlers. The `claude_extract` fetcher type
(one Claude call reads a page) is available for future pages that have no feed.

The generic `sitemap` fetcher (`digest/sources/sitemap.py`) reads a `sitemap.xml` (plain or gzip, whatever the `.gz` name says) or one level of a sitemap index (`include_sitemaps: [regex]`), keeps entries whose `<loc>` matches `url_pattern` and whose `<lastmod>` is inside the window (newest first, `max_items` default 50), and titles them from the URL slug. It raises on an HTML/bot-challenge response, on DOCTYPE/ENTITY declarations, and when `url_pattern` matches nothing at all; a valid sitemap with nothing new is a quiet day. `lastmod` also changes when an old page is edited, so such a page can appear once (URL dedupe prevents repeats).

Running the Communities fallback scraper locally needs the browser extra and Chromium (~100 MB):
`uv sync --extra browser && uv run playwright install chromium`. Without them that one
source fails (shown as an alert in the digest) and the others still run.

## Subscribers and issues

- **Record** (Firestore collection `subscribers`, one document per person, written by the subscription page):
  `email`, `topics` (group and/or sub-topic ids from `topics.yaml`; a group id means all its sub-topics),
  `cadence` (`daily` | `weekly` | `monthly`), `lang` (`he` | `en`, the language of the emails; a record
  without it counts as English), `created_at` (timestamp), `active` (boolean), `updated_at` (timestamp,
  set whenever the subscriber edits, cancels or resubscribes on the page), and an optional admin-only
  `profile_id`. `profile_id` is what the database, logs and `out/` use to name a person (default:
  `fb-` + a hash of the document id), so addresses never leave the email itself (the one exception: the admin
  email lists subscription changes by address). A bad record is skipped with a
  line in the admin email; it never stops the others. Two records with the same email are one person (the oldest
  wins).
- **Topics**: `topics.yaml` is the taxonomy people choose from and Claude scores every item against. Ids are
  permanent (they are stored in records); labels may be edited. After changing it, regenerate the site files
  (see the Admin runbook).
- **GitHub updates are opt-in**: items from `gh-sassoftware` go only to people whose `topics` include `github`
  ("GitHub code updates", the last card on the page). It is a source filter, not a subject: Claude never scores
  against it, and those people get a GitHub item only when it scores on one of their other chosen sub-topics,
  under the usual limits (per-source cap included). Everyone else never gets one; such items are not marked as
  delivered to them, so adding `github` later brings in the ones still inside the window. `github` alone is not a
  valid choice: the page, the Firestore rules and the digest all refuse it. Any group in `topics.yaml` with
  `include_source: <source id>` works the same way.
- **Calendar** (Asia/Jerusalem): issues go out Sun-Thu only. daily = every Sun-Thu, weekly = Sunday, monthly =
  the first Sunday of the month; a missed or failed issue is caught up later in the same period (e.g. a weekly
  one on Monday). A new subscriber first gets a one-time welcome (best of the last 7 days). Fetching and scoring
  run every day, Fri/Sat included.
- **Limits** (cap / per source / min score / max age): daily 8/3/1/7d, weekly 10/4/2/14d, monthly 15/6/2/45d,
  welcome 8/3/2/7d. An empty daily issue is not sent (recorded `empty`); an empty weekly/monthly/welcome issue is
  sent. Items Claude could not score yet are never shown; if nothing else is left the subscriber waits for a later
  run.
- **Language**: the shared Claude call also reports the language each item is written in (ISO 639-1 code,
  `item_enrichment.language`). A non-English item is shown only when its score is 3, whatever the min score; this
  keeps the language editions of one post (SAS Latin America posts every article in Spanish and Portuguese) out
  of issues. An unknown language (items scored before schema v9) counts as English.

## Run locally

One run collects (fetch every source, store new items, score the backlog with one shared
Claude call) and then delivers one issue per due subscriber (`digest/deliver.py`).

```
uv run python -m digest run --dry-run --subscribers file:subs.yaml   # files only
uv run python -m digest run --preview --as tzuf --subscribers file:subs.yaml
uv run python -m digest run --subscribers file:subs.yaml              # send to everyone due
```

| Mode | Command | DB (default) | Emails | Records issues / deliveries |
|---|---|---|---|---|
| dry run | `run --dry-run` | `data/dry-run.db` | no (writes `admin.*` instead of the admin email) | status `dry-run`, only in a `dry-run` DB; never in a live DB |
| preview | `run --preview --as ID` | `data/digest.db` | one `[Preview] …` issue to `ADMIN_EMAIL` only | no (only a `preview` send row) |
| send | `run` | `data/digest.db` | each due subscriber, then the admin email | yes, per subscriber, after their send succeeded |
| scheduled | `run --if-due` | `data/digest.db` | like send, if the gate lets it | like send |

- Subscribers: `--subscribers file:<path>` (YAML `{subscribers: {<uid>: <record>}}`, see
  `tests/fixtures/subscribers.yaml`; fake addresses) or `firestore` (the live list; needs credentials, see
  below); default `$DIGEST_SUBSCRIBERS`. Send and preview need one; a dry run without one only collects.
- `--preview --as ID` (profile_id, uid or email) builds that subscriber's issue as if it were
  due now, any weekday, and emails it only to `ADMIN_EMAIL`.
- `--if-due` (send only, the scheduler's gate): before 06:45 local it exits 0 without doing
  anything. On Fri/Sat, or from 12:00, it only collects (once a day; later triggers skip). On a
  send day before 12:00 it delivers if any subscriber is due (or the subscribers could not be
  read), else collects once. A plain `run` delivers on any send day, whatever the time; on
  Fri/Sat it only collects.
- Admin email (`ADMIN_EMAIL`): source alerts, subscriber-record problems, failed or deferred
  sends, and the subscription changes (new, updated settings, cancelled; by email address) since
  the start of the run that sent the last admin email, or of the last 7 days when there is none (a dry-run DB).
  Always sent for failed/deferred sends and unreadable subscribers; for alerts, problems and
  changes at most once per local day (changes it leaves out go into the next one). Subscriber
  emails never contain alerts; each one's footer links to the subscription page.
- `DIGEST_DEADLINE_S`: seconds after start from which no new email is started (the rest are
  `deferred` and caught up by the next run). Unset = no deadline; the workflow sets 1200 (20 min).

Other options: `--sources sources.yaml`, `--topics topics.yaml`, `--db PATH`, `--out out`,
`--log logs/runs.jsonl`, `--only id1,id2`, `--model MODEL`, `--no-enrich` (dry runs only),
`--require-db` (exit 2 instead of creating a missing DB). `LOG_LEVEL=DEBUG` for more logging.
`--errors-json PATH` writes one structured record per failed or degraded source (endpoint, status,
full error and traceback, a scrubbed sample of the response) for the investigator (see
[Auto-investigation](#auto-investigation-of-source-errors)); the admin email does not change.

Reproduce one source safely, with no database, no Claude scoring and no email:

```
uv run python -m digest fetch sas-blogs                      # one line per source; exit 1 if it failed
uv run python -m digest fetch --all --json out/fetch.json    # every enabled source, records as JSON
uv run python -m digest fetch --from-errors out/errors.json --dump out/dump   # keep the raw responses
```

A source counts as degraded there when its fallback had to be used, since `fetch` has no
history to judge by.

- `DIGEST_DRY_RUN`: any truthy value makes the sender refuse, before it reads a credential and
  again before every message. `run --dry-run` and `fetch` set it themselves. A worktree under
  `.claude/worktrees/` loads the main checkout's `.env`, which holds the real SMTP credentials.
- `.env` is loaded at startup (see `.env.example`); real environment variables win.
  Preview and send need `SMTP_SERVER`, `SMTP_PORT`, `EMAIL_USERNAME`, `EMAIL_PASSWORD` and
  `ADMIN_EMAIL`. A missing one is named in the error (exit 2); its value and the password are
  never printed or logged.
- `--subscribers firestore` reads the project `FIREBASE_PROJECT_ID` (default
  `sas-digest-subscribe-699ec`) with the service-account key in `FIREBASE_SERVICE_ACCOUNT` (the JSON itself),
  or, when that is unset, Application Default Credentials: locally point
  `GOOGLE_APPLICATION_CREDENTIALS` at the key file. The key is read-only and is never logged.
- Every DB records its kind in `meta.db_kind`: `dry-run` if a dry run created it (or its
  file is named `dry-run.db`), otherwise `live`. Preview/send refuse a `dry-run` DB.
- A failed send records nothing for that subscriber (they stay due; the admin email names
  their profile_id) and the run is `partial`; if every due send failed it is `failed`.
- Exit code: 0 ok/partial/skipped, 1 failed (every source failed, every due send failed,
  subscribers unreadable on a send run, preview failed), 2 usage/config errors.
- Email addresses are never written to SQLite, `runs.jsonl`, run stats, `out/` or logs:
  subscribers are named by `profile_id` (in `out/` the admin address reads `ADMIN_EMAIL`, and the
  addresses in the admin email's subscription changes read `SUBSCRIBER_EMAIL`).

Output: `out/<local date>-r<run id>/<profile_id>-<kind>.{html,txt}` (plus `admin.*` and
`<profile_id>-<kind>-preview.*`), and one JSON line per run in `logs/runs.jsonl` (mode,
status, `delivery` counts and per-issue outcomes, tokens, cost).

## Operations (GitHub Actions)

Workflow: `.github/workflows/digest.yml` ("Daily digest").

### First-time setup

1. Merge this branch into `main`. Scheduled workflows only run from the default branch,
   and a manual run needs the workflow file on `main` to show up in the Actions tab.
2. Repository secrets (Settings > Secrets and variables > Actions), set with
   `gh secret set NAME --repo TzufSAS/agentic_newslater_sas`:

   | Secret | What |
   |---|---|
   | `ANTHROPIC_API_KEY` | Claude API key (the shared scoring call) |
   | `SMTP_SERVER`, `SMTP_PORT` | Office365 SMTP, e.g. `smtp.office365.com` and `587` |
   | `EMAIL_USERNAME`, `EMAIL_PASSWORD` | the sending mailbox (it is the From address) |
   | `ADMIN_EMAIL` | the maintainer: gets the admin email and every `[Preview]` |
   | `FIREBASE_SERVICE_ACCOUNT` | read-only key for the subscribers (below) |

   `GITHUB_TOKEN` is not a secret to create: the workflow passes the job's own
   `${{ github.token }}` to the run step, which gives the GitHub fetcher a higher API rate
   limit (it only reads public repos). Locally, set `GITHUB_TOKEN` in `.env` if you hit the
   unauthenticated limit.

   **Creating `FIREBASE_SERVICE_ACCOUNT`**: Google Cloud console, project
   `sas-digest-subscribe-699ec` > IAM & Admin > Service accounts > Create service account
   named `digest-reader`, with the single role **Cloud Datastore Viewer** (read-only) >
   open it > Keys > Add key > Create new key > JSON. Then:
   ```
   gh secret set FIREBASE_SERVICE_ACCOUNT --repo TzufSAS/agentic_newslater_sas < key.json
   ```
   Keep the downloaded file private and outside the repository (`chmod 600 key.json`): the
   local admin command needs it too (see the Admin runbook). Delete it if you do not need
   it locally; a lost key is replaced by creating a new one and deleting the old one in the
   console.
3. Optional repository variable `DIGEST_MODEL` (default `claude-haiku-5-5`):
   `gh variable set DIGEST_MODEL --body claude-haiku-5-5 --repo TzufSAS/agentic_newslater_sas`.
4. Settings > Actions > General > Workflow permissions: the workflow asks for
   `contents: write` itself; if the organization forces read-only tokens, allow write.

### Bootstrap (once)

There is no database yet, so the first run must be allowed to create one. Run it from `main`
(other branches never save state) with a subscriber to preview, e.g. your own profile id:

```
gh workflow run digest.yml --repo TzufSAS/agentic_newslater_sas -f mode=preview -f as=tzuf -f bootstrap=true
```

This fetches everything from the last day, calls Claude, emails a `[Preview]` issue to
`ADMIN_EMAIL`, marks nothing delivered, and creates the orphan `state` branch with `digest.db`
and `runs.jsonl`. Check the email. From the next morning the schedule sends the real digests.
(Bootstrap with `mode=dry-run` is refused: a DB created by a dry run can never send.)

### Daily trigger (external cron)

GitHub's own cron starts this repo's runs hours late (4–8 h observed in Oct 2026), so the
daily run is started by an external scheduler that calls the GitHub API at **07:10
Asia/Jerusalem**. Manually started runs (`workflow_dispatch`) begin within seconds.

1. Create a fine-grained personal access token: GitHub → Settings → Developer settings →
   Fine-grained tokens. Resource owner `TzufSAS`, repository access *only*
   `agentic_newslater_sas`, permission **Actions: Read and write**, nothing else. Note its
   expiry date: the trigger stops working when it expires.
2. In the scheduler (e.g. cron-job.org), create a job: daily 07:10, time zone
   Asia/Jerusalem, enable failure notifications, and this request:
   - `POST https://api.github.com/repos/TzufSAS/agentic_newslater_sas/actions/workflows/digest.yml/dispatches`
   - headers: `Authorization: Bearer <token>`, `Accept: application/vnd.github+json`,
     `X-GitHub-Api-Version: 2022-11-28`
   - body: `{"ref":"main","inputs":{"mode":"scheduled"}}`
   - success is HTTP **204**.

### Daily behavior

- The external trigger (07:10) and the backup GitHub crons (04:15 and 05:15 UTC) all run
  `run --if-due` (see Run locally for the gate). Whichever starts first after 06:45 delivers;
  the rest are no-ops once nobody is due and the day's data is collected. If a send fails, a
  later trigger the same morning retries only the subscribers still due. The subscribers
  are read from Firestore at every run, so a change in the console applies to the next one.
- Each run restores `data/digest.db` and `logs/runs.jsonl` from the `state` branch, runs,
  then commits both back to `state` (even when the run failed). A missing `state` branch
  fails the run loudly instead of starting fresh.
- One run at a time (`concurrency: digest`), 25 min timeout. The run stops starting new emails
  after 20 min (`DIGEST_DEADLINE_S=1200`); the rest are deferred and go out with the next
  trigger. Emails are sent one at a time, 2 s apart. SAS Blogs takes ~60 s; SAS Communities
  ~1 s via the sitemap (~15-25 s if its Chromium fallback runs).
- Setup steps: `uv sync --frozen --extra browser`, then `playwright install --with-deps
  chromium` (apt libraries every run, ~1 min; the Chromium download is cached with
  `actions/cache` under `~/.cache/ms-playwright`, keyed on the Playwright version in `uv.lock`,
  so upgrading Playwright refetches it).

### Manual runs

Actions > Daily digest > Run workflow, or `gh workflow run digest.yml --repo TzufSAS/agentic_newslater_sas -f ...`.
Inputs: `mode` (default `preview`), `subscribers` (default `firestore`), `as`, `bootstrap`, `debug`,
`sources` (default `sources.yaml`; `tests/fixtures/<name>.yaml` with `dry-run` only) and
`investigate` (run the investigator after this manual run; see below).

- Preview one subscriber's issue: `-f mode=preview -f as=<profile_id|uid|email>`. Goes to
  `ADMIN_EMAIL` only; records only the preview send, so the subscriber's real issue still goes
  out. Prefer the profile id: inputs are visible on the run page, and an email would be too.
- Send now (e.g. the scheduled one failed): `-f mode=send`. On a send day it delivers to every
  subscriber still due this period, whatever the time; nobody gets a second issue for a period
  that is already decided.
- Files only: `-f mode=dry-run` (uses the live DB read-mostly: stores new items and Claude
  results, records no issues, deliveries or sends; nothing is emailed). With
  `-f subscribers=file:tests/fixtures/subscribers.yaml` the issues are built for the fake
  fixture subscribers instead of the live list; a `file:` source is refused in every other mode.
- To re-read an old issue, download the run's artifact (`out/` and `runs.jsonl`, kept 14
  days) from the run page, or `gh run download <run id>`.

**Only `main` is production.** A run started from any other branch (`--ref <branch>`, or the
branch picker in the Actions UI) may only be `dry-run` or `preview`; `send` and `scheduled` fail
at once with an error. Such runs never push to the `state` branch, so a preview from a branch
(which would otherwise record its preview send) records nothing permanently. This is how to try
a change against the live subscriber list without any risk to the state.

### Auto-investigation of source errors

When a run has `failed` or `degraded` sources, the workflow investigates them on its own.
Investigations run after scheduled and `send` runs on `main`, and after any manual run started
with `-f investigate=true`. The flow:

1. **`digest`** writes `out/errors.json` (`run --errors-json`), sets the `has_errors` output and
   uploads the artifact `errors-<run>-<attempt>`.
2. **`investigate`** runs Claude Code (`anthropics/claude-code-action@v1`) with the skill
   `.claude/skills/investigate-source-errors`.
   - The model is `vars.FIXER_MODEL` (default `claude-sonnet-5-5`), with at most 60 turns and a
     30-minute timeout.
   - It reproduces each error with `digest fetch`, classifies it (transient, external, config or
     code bug), and writes its requests to `.investigation/out/actions.json`.
   - The job has no write access to GitHub: its token is read-only. No email, Firebase or digest
     secrets are present, and `DIGEST_DRY_RUN=1` is set. Web tools, `curl`, every `gh` command and
     `git push` are denied.
   - The agent learns about earlier work from `.investigation/history.json`, which the step
     "Collect earlier investigations" (`scripts/investigation_history.py`) writes before it starts:
     the open `auto-investigation` issues and PRs, with only text by people with write access and
     by `github-actions[bot]`. The repository is public, so anyone can comment on an issue; such
     comments never reach the agent (the file only counts them).
   - First, "Check the investigator key" makes one agent-sized request with that key and model. A key that
     can't be used (invalid, no credit, no model access) stops the job there with the API's error.
     When the agent itself fails, "Why the agent stopped" prints its final error.
   - Claude Code is installed by the job (pinned `CLAUDE_CODE_VERSION`, kept in step with the action's
     own pin) and started through a wrapper that sets the Agent SDK's entrypoint (`sdk-ts`). The
     reason: for this Anthropic organization, the API refuses requests marked as coming from the
     GitHub Action with "Credit balance is too low", while the same key works from the SDK and CLI.
     Drop the wrapper step once Anthropic accepts those requests.
3. **`publish-issues`** and **`publish-pr`** run `scripts/publish_investigation.py`. It validates
   every request and then does the writes:
   - It enforces the title and body templates, keeps one open item per source, and accepts only
     `auto-fix/*` branches built on the investigated commit.
   - It refuses changes to `.github/`, `.claude/` and dependency files, and never force-pushes.
   - `publish-pr` is the only job that can write code.

The repository variable **`AUTO_FIX_MODE`** decides what comes out:

| `AUTO_FIX_MODE` | What you get |
|---|---|
| unset or `report` | Issues only. The agent gets no edit or commit tools, and `publish-pr` doesn't run. |
| `pr` | Code bugs become PRs (fix, regression test, `fetch` and pytest re-run before and after). Everything else becomes an issue. |

Runs from a branch other than `main` are always `report`. Issues and PRs carry the label
`auto-investigation` and the title `[auto-investigation] [<source id>] <class>: …`. A source that
already has an open one gets a comment instead of a duplicate.

Setup (once):
1. Create a separate Claude Console API key, ideally in its own workspace with a monthly spend
   limit, and store it: `gh secret set FIXER_ANTHROPIC_API_KEY --repo TzufSAS/agentic_newslater_sas`.
2. Create the label (`publish-issues` also creates it if it is missing):
   `gh label create auto-investigation --color 5319e7 --description "Opened by the source-error investigator" --repo TzufSAS/agentic_newslater_sas`.
3. Try it from a branch (always report mode). It should open one `auto-investigation` issue for
   `broken-feed`, which you then close:
   `gh workflow run digest.yml --repo TzufSAS/agentic_newslater_sas --ref <branch> -f mode=dry-run -f sources=tests/fixtures/sources_broken.yaml -f investigate=true`.
4. To turn on PRs later:
   1. Settings > Actions > General > Workflow permissions: tick **Allow GitHub Actions to create
      and approve pull requests**.
   2. `gh variable set AUTO_FIX_MODE --body pr --repo TzufSAS/agentic_newslater_sas`.

The Claude GitHub App is not needed: the agent never writes to GitHub itself. Branch protection
would be an extra layer, but this private repository's plan doesn't offer it, and nothing relies
on it. PRs are opened by `github-actions[bot]`, so they don't trigger other workflows.

### Where state and logs live

- `state` branch: `digest.db` (items, deliveries, issues, Claude results, runs, sends) and
  `runs.jsonl`, one commit per run ("state: run <run id> (<mode>, <time>)").
  Inspect locally: `git fetch origin state && git show origin/state:digest.db > data/digest.db`.
- Actions run log: the CLI summary (status, delivery counts and one line per issue by
  profile_id, admin email, per-source results). Never an email address.
- Artifact `digest-<run id>-<attempt>` (14 days): every issue as sent (`<profile_id>-<kind>.html`
  and `.txt`), the admin report (`admin.html`) and the run log.
- Artifacts `errors-<run id>-<attempt>` (the run's `errors.json`, only when it has errors) and
  `investigation-<run id>-<attempt>` (the investigator's requests, reproductions, summary and
  `fixes.bundle`), 14 days each. The investigator's summary is also on the run page.

### Recovering lost state

If the `state` branch is deleted or `digest.db` is missing, every run fails at "Restore
state". Options, in order of preference:

1. Restore the branch from an older commit if it still exists (any clone that fetched
   `state`, or the commit SHA from an old run log):
   `git push origin <sha>:refs/heads/state`.
2. Start over: run the Bootstrap command above (`mode=preview`, `as`, `bootstrap=true`). The new DB has no delivery
   history, so the first real digest may repeat items from the last day, and "gone quiet"
   alerts restart their 14-day count.

A bad state commit (e.g. corrupt DB) can be undone the same way: push the previous commit
to `state` (`git push --force-with-lease origin <good sha>:refs/heads/state`). The save
step never pushes a DB that fails SQLite's integrity check.

### Rolling back the multi-subscriber go-live

The first run of the multi-subscriber code migrates `digest.db` to schema v7, which the old
single-recipient code refuses to open. To go back:

1. Revert the go-live merge on `main` (`git revert -m 1 <merge sha>`, via a PR).
2. Point `state` back to its last commit from before the go-live (the newest
   `state: run …` commit dated before the merge; `git log origin/state`), as above.
3. Re-add the `EMAIL_RECIPIENTS` secret if it was deleted.

### Cost and limits

- Claude: one call per day with only new, not-yet-scored items; a typical day (~6 items)
  is about 3-4k input tokens, under $0.001 with Haiku. Items already enriched are never
  re-sent.
- GitHub Actions: two runs a day of ~2-4 minutes (the skipped one takes seconds), well
  inside the free minutes for private repos.
- Office365: one email per due subscriber a day (plus previews), 2 s apart, far below the
  30-messages-a-minute limit. Firestore: one read of the subscribers collection per run.
- Scheduled runs can start late or, rarely, be dropped by GitHub at busy times; the
  second cron covers the summer case.

## Admin runbook

All of this is done by hand in the Firebase console or in Actions; nothing needs a deploy.
Subscribers can change their own topics, cadence and language, cancel and resubscribe on the
subscription page (after signing in); the console steps below still work for anyone. The page only
reaches the document it created (id = the person's sign-in uid), not one added by hand under an
Auto-ID, and the rules refuse any change from the page while the document holds a topic id that is
not in `topics.yaml` or an invalid cadence or language, so fix such a document in the console.

- **See the subscribers**: [Firestore console, `subscribers`](https://console.firebase.google.com/project/sas-digest-subscribe-699ec/firestore/databases/-default-/data/~2Fsubscribers).
  For a table with each person's cadence, topics, profile id, sign-up date and last issue, run
  locally (the key file is the one from "Creating `FIREBASE_SERVICE_ACCOUNT`"; the `--db` part is
  optional and adds the last-issue column):
  ```
  git fetch origin state && git show origin/state:digest.db > data/digest.db
  GOOGLE_APPLICATION_CREDENTIALS=/path/to/key.json uv run python -m digest subscribers --db data/digest.db
  ```
  It prints email addresses, so do not paste its output into tickets or chats.
- **Add someone by hand**: in the console, `subscribers` > Add document (Auto-ID) with the fields
  `email` (string), `topics` (array of topic ids, see below), `cadence` (string: `daily`, `weekly`
  or `monthly`), `lang` (string: `he` or `en`, the email language; the page always writes it, a missing
  one counts as English), `created_at` (type **timestamp**, now) and `active` (**boolean** `true`; a missing
  `active` makes the record invalid). Optional `profile_id` (lowercase letters, digits, `-`, `_`;
  unique): keeps that person's history under a name you choose, so someone who already has issues
  under it gets no new welcome. A brand-new person gets their welcome issue on the next send day. If
  the same person later signs up on the page too, the older record wins and the newer one is
  reported in the admin email.
- **Change topics, cadence or language**: the subscriber can do it on the page ("Edit"); or edit
  `topics` / `cadence` / `lang` in the document. It takes effect at the next run. A save on the page
  stores only the ids the page shows, so retired or unknown ids in `topics` are dropped then.
- **Give someone GitHub updates** (or take them away): add the string `github` to their `topics`
  array (or remove it). It adds GitHub commits on the subjects they already chose, so the array
  must still hold at least one other topic id; a record with only `github` is skipped with a line
  in the admin email. Their footer then lists "GitHub code updates".
- **Unsubscribe**: the subscriber can cancel on the page (every email's footer links to it), which
  sets `active` to `false`; the page then offers to resubscribe (`active` back to `true`, same
  choices). Or set `active` to `false` in the console (the record and the person's history stay),
  or delete the document. The page cannot delete a document.
- **Topic ids**: the `id:` values in [`topics.yaml`](topics.yaml). A group id subscribes to all of its
  sub-topics: `ai-agents`, `viya-releases`, `viya-integrations`, `customer-use-cases`, `ml-mlops`,
  `sas-programming`, `viya-admin`, `learning-events`. `github` is not a subject but the GitHub
  source filter (see "Subscribers and issues"). Unknown ids are ignored with a note in the admin
  email; a record left with no known topic, or with only `github`, is skipped.
- **Preview someone's next issue**: Actions > Daily digest > Run workflow > `mode` = preview,
  `as` = their profile id (or uid, or email). It arrives as `[Preview] ...` at `ADMIN_EMAIL`
  only. See "Manual runs".
- **Logs and history**: the Actions run (summary by profile_id; never an address); its artifact
  (14 days: each issue's HTML and `admin.html`); the `state` branch (`runs.jsonl`, `digest.db`).
- **The admin email** (`ADMIN_EMAIL`): source alerts, bad subscriber records, failed or deferred
  sends, "could not read the subscribers", and who signed up, changed settings or cancelled since
  the last admin email (by email address, so do not forward it). It is only sent when something
  needs attention or changed. An edit and a resubscribe both show as "Updated settings".
- **Deploying the subscription page** (after editing `topics.yaml` or `web/`): regenerate the
  derived files, commit them (CI fails on stale ones), then from `web/` deploy. The first time on a
  machine, `npx --yes firebase-tools@15.34.0 login`.
  ```
  uv run python scripts/build_web.py
  cd web && npx --yes firebase-tools@15.34.0 deploy --only hosting,firestore:rules --project sas-digest-subscribe-699ec
  ```
- **Sign-in emails**: the page signs people in with an emailed link sent by Firebase from
  `noreply@sas-digest-subscribe-699ec.firebaseapp.com`. IT must allow-list that sender (and the
  Office365 mailbox in `EMAIL_USERNAME`), or the links and issues may be filtered as spam.

## Layout

- `sources.yaml`: source registry (see Sources above).
- `topics.yaml`: the topic taxonomy subscribers choose from and Claude scores against.
- `web/`, `scripts/build_web.py`: the subscription page (Firebase Hosting + Firestore rules) and
  the generator for its derived files.
- `digest/`: `sources/` (fetchers), `store.py` (SQLite), `enrich.py` (Claude),
  `schedule.py` (send calendar), `subscribers.py`, `select.py` (per-subscriber picks),
  `compose.py` (rendering), `send.py` (email), `deliver.py` (per-subscriber delivery and the
  admin email), `pipeline.py` (one run), `cli.py`, `diagnostics.py` (HTTP recording and
  `errors.json`), `fetch_cmd.py` (`digest fetch`).
- `CLAUDE.md`, `.claude/skills/investigate-source-errors/`, `scripts/publish_investigation.py`: the
  auto-investigator (the map Claude reads, its procedure, and the validated publisher).
- `scrapers/`, `config.py`: the old app's scrapers, which the `scraper` fetcher wraps.

## Tests

```
uv run pytest -q
```

Tests never touch the network: the Anthropic client, the sender and `smtplib.SMTP` are
replaced by guards in `tests/conftest.py`.
