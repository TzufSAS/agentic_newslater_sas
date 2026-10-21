# SAS daily digest

Pipeline that fetches SAS blogs, the SAS Communities library, YouTube channels and GitHub, dedupes against a
SQLite store, scores and summarizes new items with one shared Claude call against the topic tree
(`topics.yaml`), and emails each subscriber their own issue (daily, weekly or monthly; HTML + plain
text) at about 07:15 Asia/Jerusalem from GitHub Actions. Source health goes to a separate admin email.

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
  `tests/fixtures/subscribers.yaml`) or `firestore` (arrives in M7.3); default
  `$DIGEST_SUBSCRIBERS`. Send and preview need one; a dry run without one only collects.
- Calendar (Asia/Jerusalem): issues go out Sun-Thu only. daily = every Sun-Thu, weekly =
  Sunday, monthly = the first Sunday of the month; a missed or failed issue is caught up later
  in the same period (e.g. a weekly one on Monday). A new subscriber first gets a one-time
  welcome (best of the last 7 days). Fetching and scoring run every day.
- Limits (cap / per source / min score / max age): daily 8/3/1/7d, weekly 10/4/2/14d,
  monthly 15/6/2/45d, welcome 8/3/2/7d. An empty daily issue is not sent (recorded `empty`);
  an empty weekly/monthly/welcome issue is sent. Items Claude could not score yet are never
  shown; if nothing else is left the subscriber waits for a later run.
- `--preview --as ID` (profile_id, uid or email) builds that subscriber's issue as if it were
  due now, any weekday, and emails it only to `ADMIN_EMAIL`.
- `--if-due` (send only, the scheduler's gate): before 06:45 local it exits 0 without doing
  anything. On Fri/Sat, or from 12:00, it only collects (once a day; later triggers skip). On a
  send day before 12:00 it delivers if any subscriber is due (or the subscribers could not be
  read), else collects once. A plain `run` delivers on any send day, whatever the time; on
  Fri/Sat it only collects.
- Admin email (`ADMIN_EMAIL`): source alerts, subscriber-record problems, failed or deferred
  sends. Always sent for failed/deferred sends and unreadable subscribers; for alerts and
  problems at most once per local day. Subscriber emails never contain alerts.
- `DIGEST_DEADLINE_S`: seconds after start from which no new email is started (the rest are
  `deferred` and caught up by the next run). Unset = no deadline; the workflow sets it at go-live.

Other options: `--sources sources.yaml`, `--topics topics.yaml`, `--db PATH`, `--out out`,
`--log logs/runs.jsonl`, `--only id1,id2`, `--model MODEL`, `--no-enrich` (dry runs only),
`--require-db` (exit 2 instead of creating a missing DB). `LOG_LEVEL=DEBUG` for more logging.

- `.env` is loaded at startup (see `.env.example`); real environment variables win.
  Preview and send need `SMTP_SERVER`, `SMTP_PORT`, `EMAIL_USERNAME`, `EMAIL_PASSWORD` and
  `ADMIN_EMAIL`. A missing one is named in the error (exit 2); its value and the password are
  never printed or logged. `EMAIL_RECIPIENTS` is no longer read.
- Every DB records its kind in `meta.db_kind`: `dry-run` if a dry run created it (or its
  file is named `dry-run.db`), otherwise `live`. Preview/send refuse a `dry-run` DB.
- A failed send records nothing for that subscriber (they stay due; the admin email names
  their profile_id) and the run is `partial`; if every due send failed it is `failed`.
- Exit code: 0 ok/partial/skipped, 1 failed (every source failed, every due send failed,
  subscribers unreadable on a send run, preview failed), 2 usage/config errors.
- Email addresses are never written to SQLite, `runs.jsonl`, run stats, `out/` or logs:
  subscribers are named by `profile_id` (in `out/` the admin address reads `ADMIN_EMAIL`).

Output: `out/<local date>-r<run id>/<profile_id>-<kind>.{html,txt}` (plus `admin.*` and
`<profile_id>-<kind>-preview.*`), and one JSON line per run in `logs/runs.jsonl` (mode,
status, `delivery` counts and per-issue outcomes, tokens, cost).

## Operations (GitHub Actions)

Workflow: `.github/workflows/digest.yml` ("Daily digest"). The old
`.github/workflows/daily_digest.yml` is the legacy app, manual only.

### First-time setup

1. Merge this branch into `main`. Scheduled workflows only run from the default branch,
   and a manual run needs the workflow file on `main` to show up in the Actions tab.
2. Repository secrets (Settings > Secrets and variables > Actions). The SMTP ones already
   exist; add the Claude key:
   ```
   gh secret set ANTHROPIC_API_KEY --repo TzufSAS/agentic_newslater_sas
   ```
   Full list: `ANTHROPIC_API_KEY`, `SMTP_SERVER`, `SMTP_PORT`, `EMAIL_USERNAME`,
   `EMAIL_PASSWORD`, `EMAIL_RECIPIENTS`. `GITHUB_TOKEN` is not a secret to create: the
   workflow passes the job's own `${{ github.token }}` to the run step, which gives the
   GitHub fetcher a higher API rate limit (it only reads public repos). Locally, set
   `GITHUB_TOKEN` in `.env` if you hit the unauthenticated limit.
3. Optional repository variable `DIGEST_MODEL` (default `claude-haiku-5-5`):
   `gh variable set DIGEST_MODEL --body claude-haiku-5-5 --repo TzufSAS/agentic_newslater_sas`.
4. Settings > Actions > General > Workflow permissions: the workflow asks for
   `contents: write` itself; if the organization forces read-only tokens, allow write.

### Bootstrap (once)

There is no database yet, so the first run must be allowed to create one:

```
gh workflow run digest.yml --repo TzufSAS/agentic_newslater_sas -f mode=preview -f bootstrap=true
```

This fetches everything from the last day, calls Claude, emails a `[Preview]` digest,
marks nothing, and creates the orphan `state` branch with `digest.db` and `runs.jsonl`.
Check the email. From the next morning the schedule sends the real digest. (Bootstrap
with `mode=dry-run` is refused: a DB created by a dry run can never send.)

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
  later trigger the same morning retries only the subscribers still due. (Until the M7.4
  go-live the workflow does not pass `--subscribers` or `ADMIN_EMAIL` yet, so on this branch
  only `mode=dry-run` runs.)
- Each run restores `data/digest.db` and `logs/runs.jsonl` from the `state` branch, runs,
  then commits both back to `state` (even when the run failed). A missing `state` branch
  fails the run loudly instead of starting fresh.
- One run at a time (`concurrency: digest`), 15 min timeout. SAS Blogs takes ~60 s; SAS
  Communities ~1 s via the sitemap (~15-25 s if its Chromium fallback runs).
- Setup steps: `uv sync --frozen --extra browser`, then `playwright install --with-deps
  chromium` (apt libraries every run, ~1 min; the Chromium download is cached with
  `actions/cache` under `~/.cache/ms-playwright`, keyed on the Playwright version in `uv.lock`,
  so upgrading Playwright refetches it).

### Preview or resend manually

- Preview one subscriber's issue: `mode=preview` with `--as <profile_id|uid|email>` (the
  workflow's `as` input arrives at go-live). Goes to `ADMIN_EMAIL` only; records only the
  preview send, so the subscriber's real issue still goes out.
- Send now (e.g. the scheduled one failed): `gh workflow run digest.yml -f mode=send`.
  On a send day it delivers to every subscriber still due this period, whatever the time;
  nobody gets a second issue for a period that is already decided.
- Files only: `gh workflow run digest.yml -f mode=dry-run` (uses the live DB read-mostly:
  stores new items and Claude results, records no issues, deliveries or sends).
- To re-read an old issue, download the run's artifact (`out/` and `runs.jsonl`, kept 14
  days) from the run page, or `gh run download <run id>`.

### Where state and logs live

- `state` branch: `digest.db` (items, deliveries, issues, Claude results, runs, sends) and
  `runs.jsonl`, one commit per run ("state: run <run id> (<mode>, <time>)").
  Inspect locally: `git fetch origin state && git show origin/state:digest.db > /tmp/d.db`.
- Actions run log: the CLI summary (status, delivery counts and one line per issue by
  profile_id, admin email, per-source results). Never an email address.
- Artifact `digest-<run id>-<attempt>`: the HTML/text issues and admin report, and the run log.

### Recovering lost state

If the `state` branch is deleted or `digest.db` is missing, every run fails at "Restore
state". Options, in order of preference:

1. Restore the branch from an older commit if it still exists (any clone that fetched
   `state`, or the commit SHA from an old run log):
   `git push origin <sha>:refs/heads/state`.
2. Start over: run with `mode=preview` and `bootstrap=true`. The new DB has no delivery
   history, so the first real digest may repeat items from the last day, and "gone quiet"
   alerts restart their 14-day count.

A bad state commit (e.g. corrupt DB) can be undone the same way: push the previous commit
to `state` (`git push --force-with-lease origin <good sha>:refs/heads/state`). The save
step never pushes a DB that fails SQLite's integrity check.

### Cost and limits

- Claude: one call per day with only new, not-yet-scored items; a typical day (~6 items)
  is about 3-4k input tokens, under $0.001 with Haiku. Items already enriched are never
  re-sent.
- GitHub Actions: two runs a day of ~2-4 minutes (the skipped one takes seconds), well
  inside the free minutes for private repos.
- Office365: one email a day (plus previews); far below sending limits.
- Scheduled runs can start late or, rarely, be dropped by GitHub at busy times; the
  second cron covers the summer case.

## Layout

- `sources.yaml`: source registry (see Sources above).
- `topics.yaml`: the topic taxonomy subscribers choose from and Claude scores against.
- `profile.yaml`: the old single reader profile; no longer read by the run (removed at go-live).
- `digest/`: `sources/` (fetchers), `store.py` (SQLite), `enrich.py` (Claude),
  `schedule.py` (send calendar), `subscribers.py`, `select.py` (per-subscriber picks),
  `compose.py` (rendering), `send.py` (email), `deliver.py` (per-subscriber delivery and the
  admin email), `pipeline.py` (one run), `cli.py`.
- `legacy/`, `scrapers/`, `config.py`: the old app and the scrapers the `scraper` fetcher wraps.

## Tests

```
uv run pytest -q
```

Tests never touch the network: the Anthropic client, the sender and `smtplib.SMTP` are
replaced by guards in `tests/conftest.py`.
