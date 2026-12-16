# Sofubi Watch Runner

Public collector and standard GitHub Actions compute; search configuration,
inventory, SQLite history and reports stay in a separate **private** repository.
Only source code, an example configuration and synthetic regression fixtures
are published here. There is no copy of the private repository's Git history.

## Daily execution

- Daily search window: 06:00 Asia/Shanghai (`0 22 * * *` UTC).
- The hourly watchdog and independent recovery checks share the same guarded
  entry point. Saved full-scope results prevent duplicate automatic searches.
- GitHub can delay cron execution. A configured schedule is not a guarantee
  of an exact start time.
- Search warnings and provider quota failures remain visible in the private
  report. Search completion and notification delivery are separate outcomes.

## Migration status and configuration

Automatic search/recovery is intentionally inactive until repository variable
`RUNNER_READY` is set to `true`. Offline checks run without secrets. Do not set
the variable until credentials, a complete live search, website dispatch and
the independent recovery task have been checked.

Set repository variable `DATA_REPOSITORY` to the existing private data
repository. That repository must contain the current `config.json` on its
default branch and the existing `sofubi-data` branch. Runtime configuration is
downloaded privately at a pinned commit; it is not uploaded to this repository.

Repository secrets:

| Name | Purpose |
| --- | --- |
| `DATA_REPO_TOKEN` | Fine-grained token restricted to the private data repository, Contents read/write; no administration or account access needed |
| `EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET` | Existing eBay production application |
| `RAPIDAPI_KEY` | Existing Xianyu provider |
| `TAVILY_API_KEY` or `BRAVE_SEARCH_API_KEY` | Existing supplementary discovery provider |
| `FEISHU_APP_ID`, `FEISHU_APP_SECRET`, `FEISHU_RECEIVE_ID` | Existing application-bot notification configuration |
| `FEISHU_WEBHOOK`, `FEISHU_SECRET` | Alternative webhook notification, when used instead of the application bot |

GitHub does not expose saved secret values. Populate the new repository from
your own credential records/provider dashboards; do not publish or send them
in issues, workflow inputs, logs or commits. No service subscription or billing
limit is changed by these workflows.

Before switching production, run **Sofubi Search** manually with `source=all`,
`include_xianyu=true`, `mode=search`. Verify its new result in the private data
branch. Then disable the old private search/watchdog schedules, point website
dispatch and independent recovery to this runner, and enable `RUNNER_READY`.
Do not have both repositories run full searches concurrently: Actions
concurrency groups are scoped to a repository; private storage additionally
rejects stale writes but does not replace the migration cutover.

## Efficiency without reducing coverage

- Independent marketplaces and catalogue sources run concurrently in one
  standard runner (up to four source lanes), with one serial reader per host.
- Each browser is created, used and closed on its own thread.
- Same-run page/robots observations are shared between discovery, detail,
  inventory review and photo enrichment. No previous-day stock is reused.
- After a source denial or repeatedly unavailable robots file, that source
  remains unverified instead of repeating identical failing reads per item.
- Chromium omits image/font/media payloads. Gallery URLs still come from the
  current DOM/JSON; no photo URLs are invented or dropped.
- Result reduction and SQLite updates remain on the caller thread. Report
  `performance` records runtime and request/cache counters for live comparison.

All configured queries, source-provided pagination and current/historical
candidate detail checks remain in scope. There is no product/page/time budget
that silently truncates a run. Source denials, unavailable data and provider
quota limits remain real limits and must be reported accurately.

## Costs and validation

Standard GitHub-hosted Actions in public repositories are free under current
GitHub billing rules. External search/marketplace provider allowances are
separate; moving compute does not reset them. A complete live run is required
to measure the actual time saving; offline concurrency checks are not a
production runtime forecast.

Run offline checks with Python 3.12:

```sh
python -m unittest discover
```

`config.json` in this repository is an example for regression checks, **not**
the owner's private watch list or runtime configuration. Do not add runtime
reports, databases, private preferences, `.env`, credentials or recipients.
