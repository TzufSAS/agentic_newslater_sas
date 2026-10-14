# SAS daily digest

Personal pipeline that fetches SAS blogs and YouTube channels, dedupes against a SQLite
store, and builds a daily digest (HTML + plain text). Milestone 2: fetch, dedupe, compose.
Scoring with Claude arrives in milestone 3 and sending in milestone 4.

## Run

```
uv run python -m digest run --dry-run
```

Options: `--sources sources.yaml`, `--db PATH`, `--out out`, `--log logs/runs.jsonl`,
`--only id1,id2`. Set `LOG_LEVEL=DEBUG` for more logging.

- `--dry-run` is required for now; without it the command exits with code 2.
- Dry runs use `data/dry-run.db`, so they never consume items or move the fetch window of
  real runs (`data/digest.db`).
- Output goes to `out/digest-YYYY-MM-DD.{html,txt}` (a second run on the same local day
  overwrites it), and one JSON line per run is appended to `logs/runs.jsonl`.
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
