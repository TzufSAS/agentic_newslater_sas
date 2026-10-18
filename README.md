# SAS daily digest

Personal pipeline that fetches SAS blogs, the SAS Communities library and YouTube channels, dedupes against a SQLite
store, scores and summarizes new items with one Claude call, and emails a daily digest
(HTML + plain text) at about 07:15 Asia/Jerusalem from GitHub Actions.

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

```
uv run python -m digest run --dry-run     # files only
uv run python -m digest run --preview     # email a "[Preview] " copy, mark nothing
uv run python -m digest run               # the real digest: email, then mark delivered
```

| Mode | Command | DB (default) | Emails | Marks items delivered | Counts as "sent today" |
|---|---|---|---|---|---|
| dry run | `run --dry-run` | `data/dry-run.db` | no | only in a `dry-run` DB, never in a live DB | no |
| preview | `run --preview` | `data/digest.db` | yes, subject `[Preview] …` | no | no |
| send | `run` | `data/digest.db` | yes | yes, only after the send succeeded | yes |
| scheduled | `run --if-due` | `data/digest.db` | like send, if due | like send | yes |

Other options: `--sources sources.yaml`, `--profile profile.yaml`, `--db PATH`, `--out out`,
`--log logs/runs.jsonl`, `--only id1,id2`, `--model MODEL`, `--no-enrich`,
`--require-db` (exit 2 instead of creating a missing DB). `LOG_LEVEL=DEBUG` for more logging.

- `.env` is loaded at startup (see `.env.example`); real environment variables win.
  Preview and send need `SMTP_SERVER`, `SMTP_PORT`, `EMAIL_USERNAME`, `EMAIL_PASSWORD`,
  `EMAIL_RECIPIENTS` (comma-separated). A missing one is named in the error (exit 2); its
  value and the password are never printed or logged.
- `--if-due` (send only) exits 0 without fetching or calling Claude when it is before
  06:45 in Asia/Jerusalem, or a digest was already sent today (local date). Previews and
  dry runs don't count.
- Every DB records its kind in `meta.db_kind`: `dry-run` if a dry run created it (or its
  file is named `dry-run.db`), otherwise `live`. Dry runs mark deliveries only in a
  `dry-run` DB; preview/send refuse a `dry-run` DB.
- If sending fails, the run is `failed` (exit 1) and nothing is marked delivered, so the
  items come back in the next digest. The digest files are still written to `out/`.
- Exit code: 0 ok/partial/skipped, 1 failed (send failed, digest could not be built, or
  every source failed), 2 usage/config errors.

What a digest contains: every stored item not yet delivered to the profile (`id` in
`profile.yaml`) and first seen in the last 7 days; at most 10 shown, best Claude score
first; score-0 items are hidden. Sources that failed, partly failed or went quiet for 14
days get an alert block. Output: `out/digest-YYYY-MM-DD-r<run id>.{html,txt}`, plus one
JSON line per run in `logs/runs.jsonl` (mode, status, send message id, tokens, cost).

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
  `run --if-due`, which skips before 06:45 local or once today's digest was sent. Whichever
  starts first after 06:45 sends; the rest are no-ops. If the 07:10 run fails, a late
  backup cron retries the same day.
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

- Preview what tomorrow would look like: `gh workflow run digest.yml -f mode=preview`.
  Marks nothing; the scheduled send still goes out.
- Send now (e.g. the scheduled one failed): `gh workflow run digest.yml -f mode=send`.
  This ignores the clock and "already sent today", so it can send a second digest; it only
  contains items not delivered yet.
- Files only: `gh workflow run digest.yml -f mode=dry-run` (uses the live DB read-mostly:
  stores new items and Claude results, marks nothing).
- To re-read an old digest, download the run's artifact (`out/` and `runs.jsonl`, kept 14
  days) from the run page, or `gh run download <run id>`.

### Where state and logs live

- `state` branch: `digest.db` (items, deliveries, Claude results, runs, sends) and
  `runs.jsonl`, one commit per run ("state: run <run id> (<mode>, <time>)").
  Inspect locally: `git fetch origin state && git show origin/state:digest.db > /tmp/d.db`.
- Actions run log: the CLI summary (status, subject, Message-ID, per-source results).
- Artifact `digest-<run id>-<attempt>`: the HTML/text digest and the run log.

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
- `profile.yaml`: reader profile (interests and topics for Claude, time zone).
- `digest/`: `sources/` (fetchers), `store.py` (SQLite), `enrich.py` (Claude),
  `compose.py` (rendering), `send.py` (email), `pipeline.py` (one run), `cli.py`.
- `legacy/`, `scrapers/`, `config.py`: the old app and the scrapers the `scraper` fetcher wraps.

## Tests

```
uv run pytest -q
```

Tests never touch the network: the Anthropic client, the sender and `smtplib.SMTP` are
replaced by guards in `tests/conftest.py`.
