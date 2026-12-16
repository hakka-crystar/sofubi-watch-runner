# Public-compute daily search and independent recovery

The executable code/workflows are in `hakka-crystar/sofubi-watch-runner`.
Runtime configuration and the `sofubi-data` branch remain in the private data
repository configured by `DATA_REPOSITORY`.

## Migration gate

Until `RUNNER_READY=true`, scheduled jobs are disabled. An explicitly requested
manual search can run setup checks and then execute. Missing required secrets
stop before searching or saving anything. Do not report this migration as live
until a full result has been saved and both trigger routes are switched.

## Independent recovery after cutover

1. Read the private data repository's `latest.json` on branch `sofubi-data`.
   Only a saved search/notify report started after today's Shanghai 06:00 with
   `search_scope={"source":"all","include_xianyu":true}` satisfies today.
2. If complete, end quietly. If public `search.yml` or `daily-watchdog.yml` has
   active/queued work, end quietly and inspect again later. Do not cancel it.
3. Otherwise replay the `recover` job of the latest completed public watchdog
   run, using GitHub `rerun_workflow_job`. It checks out current public main,
   reads private saved state and dispatches public `search.yml` with
   `automatic=true`. Never replay an old complete search job.
4. Confirm the new attempt, without submitting again after an ambiguous write.
5. Normal checks stay silent. Report actual credential, quota, setup or
   scheduling blockers briefly with the actual run URL.

Never publish private data/configuration, copy credentials into a prompt, change
billing limits, or treat a historical snapshot as current verified stock.
