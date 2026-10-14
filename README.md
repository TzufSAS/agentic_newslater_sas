# SAS daily digest

Personal pipeline that fetches SAS blogs and YouTube channels, dedupes against a SQLite
store, and builds a daily digest (HTML + plain text). Milestone 2: fetch, dedupe, compose.
Scoring with Claude arrives in milestone 3 and sending in milestone 4.

## Run

```
uv run python -m digest run --dry-run
```

Options: `--sources sources.yaml`, `--profile profile.yaml`, `--db PATH`, `--out out`,
`--log logs/runs.jsonl`, `--only id1,id2`. Set `LOG_LEVEL=DEBUG` for more logging.

- `--dry-run` is required for now; without it the command exits with code 2.
- Dry runs use `data/dry-run.db`, so they never consume items or move the fetch window of
  real runs (`data/digest.db`).
- The digest shows every stored item not yet delivered to the profile (`id` in
  `profile.yaml`) and first seen in the last 7 days, not only what this run fetched. Items
  are marked delivered only after the digest files are written, so a run that fails after
  fetching leaves them for the next run.
- Each source's fetch window starts at its own last successful fetch (or `lookback_days`
  ago, whichever is earlier) minus one day, so a failing source keeps its gap and `--only`
  runs don't move other sources' windows.
- A source that only partly worked (some requests failed, a topic page parsed to nothing)
  gets a "partly failed" alert in the digest.
- Output goes to `out/digest-YYYY-MM-DD-r<run id>.{html,txt}`, and one JSON line per run is
  appended to `logs/runs.jsonl`.
- Exit code: 0 for ok/partial, 1 if every source failed, 2 for usage or config errors.

## Layout

- `sources.yaml`: source registry (disabled entries are for later milestones).
- `profile.yaml`: reader profile, used from milestone 3.
- `digest/`: `sources/` (fetchers), `store.py` (SQLite), `compose.py` (rendering),
  `pipeline.py` (one run), `cli.py`.
- `legacy/`, `scrapers/`, `config.py`: the old app and the scrapers the `scraper` fetcher wraps.

## Tests

```
uv run pytest -q
```
