"""Idempotent daily search gate. Call only while holding the history concurrency lock."""
import datetime as dt
import json
import os

from github_state import GitHub, BRANCH

LOCAL = dt.timezone(dt.timedelta(hours=8))


def decision(now, report=None, *, manual=False):
    if now.tzinfo is None:
        raise ValueError('An aware clock is required')
    now = now.astimezone(LOCAL)
    if manual:
        return True, '', 'manual request'
    if now.hour < 6:
        return False, '', 'before 06:00 Asia/Shanghai'
    day = now.date().isoformat()
    window = now.replace(hour=6, minute=0, second=0, microsecond=0)
    if report is not None:
        # Only an atomically published, full-scope search satisfies the daily run.
        # Source warnings do not cause endless repetitions of a completed search.
        started = dt.datetime.fromisoformat(report['started_at'])
        finished = dt.datetime.fromisoformat(report['generated_at'])
        if started.tzinfo is None or finished.tzinfo is None or finished < started or finished > now:
            raise ValueError('Invalid saved search timestamps')
        if (window <= started <= finished and report.get('mode') in ('search', 'notify')
                and report.get('search_scope') == {'source': 'all', 'include_xianyu': True}):
            return False, day, 'full search already saved for this daily window'
    return True, day, 'daily search missing; run or retry'


def saved_report(api):
    ref = api.request('/git/ref/heads/' + BRANCH, allow_missing=True)
    if ref is None:
        return None
    # Pin to one commit. An unavailable or corrupt history is an error, never empty history.
    head = ref['object']['sha']
    return json.loads(api.request('/contents/latest.json?ref=' + head, raw=True))


def main():
    manual = (os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
              and os.environ.get('AUTOMATIC_SEARCH', 'false') != 'true')
    report = None if manual else saved_report(GitHub())
    run, day, reason = decision(dt.datetime.now(dt.timezone.utc), report, manual=manual)
    print('Daily search gate: ' + reason, flush=True)
    output = os.environ.get('GITHUB_OUTPUT')
    if output:
        with open(output, 'a') as target:
            target.write(f'should_run={str(run).lower()}\ndaily_date={day}\n')
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as target:
            target.write(f'## Daily search gate\n\n{reason}. Timezone: Asia/Shanghai.\n')


if __name__ == '__main__':
    main()
