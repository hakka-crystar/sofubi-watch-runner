"""Short, safely replayable entry point for independent missed-run recovery."""
import datetime as dt

from daily_schedule import decision, saved_report
from github_state import GitHub


def recover(api, now, data_api=None):
    should_run, day, reason = decision(now, saved_report(data_api or api))
    if not should_run:
        return reason
    # Query existence, not a bounded list of historic runs. Any active search owns
    # the shared history lock and must finish (or fail) before another is needed.
    for status in ('queued', 'in_progress', 'waiting', 'pending', 'requested'):
        active = api.request('/actions/workflows/search.yml/runs?status=' + status + '&per_page=1')
        if active['workflow_runs']:
            return 'search already active; no duplicate dispatch'
    # No retry after an ambiguous POST response. A later check reads state first;
    # the search job also deduplicates under its history lock.
    api.request('/actions/workflows/search.yml/dispatches', 'POST', {
        'ref': 'main', 'inputs': {'mode':'search', 'automatic':True,
                                 'budget_cny':'4800', 'include_xianyu':True}})
    return 'requested automatic recovery for ' + day


if __name__ == '__main__':
    print(recover(GitHub(for_workflow=True), dt.datetime.now(dt.timezone.utc), GitHub()), flush=True)
