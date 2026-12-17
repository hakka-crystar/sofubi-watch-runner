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

## Coverage-first execution and recovery

- Production restores the serial source order used before the migration. The
  source pool remains opt-in (`HTTP(parallel=True)`) for isolated experiments;
  it must not become the default before live coverage parity is demonstrated.
- Successful page observations are reused only within the current run. Stock
  evidence from a previous run is never used to fill missing current results.
- A transient HTTP 429 does not permanently disable a host. Per-request retries
  respect Retry-After, including the final response before later queued work;
  absent that header, rate-limit retries wait 30 then 60 seconds.
- Failed native search pages receive one later recovery pass after the other
  queries, including continuation pages. Persistent failures remain in the
  unread-work count and make coverage incomplete; they are not treated as empty.
- Inventory review also retains its queue after the first exhausted temporary
  rate limit and gives that host one later recovery attempt. Permanent quota
  exhaustion is not retried. Persistently unavailable products stay unverified;
  `stock_recheck` records recovery attempts, recovered hosts and deferred work.
- HTTP 401/403, explicit verification challenges and robots disallows remain
  access failures. No proxy, identity change or alternate transport bypass is used.
- Temporarily unavailable robots files remain unverified. Their negative cache
  expires after 60 seconds so later work may read the public rules again.
- Chromium omits image/font/media bytes; product/gallery URLs still come from
  current DOM/JSON. No photo URLs are invented or removed by this optimization.
- `performance.strategy` identifies `serial_baseline` versus an explicitly
  enabled `parallel_hosts_serial_per_host` experiment.

All configured queries, source-provided pagination and current/historical
candidate detail checks remain in scope. There is no product/page/time budget
that silently truncates a run. Request retry bounds and source backoff are
network recovery policies, not limits on the complete work set.

Live acceptance compares source-by-source discovery, detail verification and
unread work against the last pre-migration report using the same private config.
A larger or identical published count is not proof of parity: listings, prices
and stock change between runs. Provider quota exhaustion must remain explicit;
compute migration does not repair it. Keep the migration gate closed until
coverage regressions are reviewed and website/scheduler cutover is verified.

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

### eBay 限流恢复

官方详情在传输层重试后仍遇到临时 429 时，按 Retry-After（缺失时等待60秒）恢复当前请求一次，随后继续完整队列，不截断件数。恢复仍失败则保留未核验候选，禁止用历史在售补齐。只读查询官方 Developer Analytics，报告仅保留资源名、调用次数、剩余额度和重置时间；诊断失败不等于额度耗尽。仅明确对应方法剩余为0时标记额度耗尽，不修改套餐或凭证。多轮全量搜索会累计消耗服务商调用额度，不能把429统一归因于密钥错误。一次恢复不能保证外部来源恢复；以新轮保存报告的实际核验覆盖为准。
