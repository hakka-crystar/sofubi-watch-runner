"""Daily window, retry and deduplication regressions; no external requests."""
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import daily_schedule as daily
import daily_watchdog as watchdog


def clock(value):
    return dt.datetime.fromisoformat(value)


def report(start='2026-12-05T06:00:00+08:00', finish='2026-12-05T08:00:00+08:00', **changes):
    return {'started_at': start, 'generated_at': finish, 'mode': 'search',
            'search_scope': {'source': 'all', 'include_xianyu': True}, **changes}


class DailyScheduleTests(unittest.TestCase):
    def test_local_six_oclock_boundary_even_with_utc_clock(self):
        self.assertFalse(daily.decision(clock('2026-12-04T21:59:59+00:00'))[0])
        self.assertTrue(daily.decision(clock('2026-12-04T22:00:00+00:00'))[0])

    def test_late_or_duplicate_triggers_skip_saved_full_search(self):
        for hour in [8, 12, 19, 23]:
            self.assertEqual(daily.decision(clock(f'2026-12-05T{hour:02}:01:00+08:00'), report())[:2],
                             (False, '2026-12-05'))

    def test_yesterday_evening_search_does_not_satisfy_today(self):
        old = report('2026-12-04T18:58:00+08:00', '2026-12-04T20:49:00+08:00')
        self.assertTrue(daily.decision(clock('2026-12-05T06:00:00+08:00'), old)[0])

    def test_before_six_or_cross_window_completion_does_not_satisfy_daily_search(self):
        old = report('2026-12-05T05:25:00+08:00', '2026-12-05T07:16:00+08:00')
        self.assertTrue(daily.decision(clock('2026-12-05T08:00:00+08:00'), old)[0])
        overnight = report('2026-12-04T23:30:00+08:00', '2026-12-05T07:00:00+08:00')
        self.assertTrue(daily.decision(clock('2026-12-05T08:00:00+08:00'), overnight)[0])

    def test_manual_requests_always_bypass_daily_deduplication(self):
        self.assertEqual(daily.decision(clock('2026-12-05T04:00:00+08:00'), report(), manual=True)[:2],
                         (True, ''))

    def test_partial_scope_baseline_or_old_schema_cannot_suppress_daily_run(self):
        now = clock('2026-12-05T09:00:00+08:00')
        for data in [report(mode='baseline'), report(search_scope={'source':'all','include_xianyu':False}),
                     report(search_scope={'source':'one shop','include_xianyu':True}), report(search_scope=None)]:
            self.assertTrue(daily.decision(now, data)[0])

    def test_source_warnings_or_notification_failure_do_not_repeat_entire_search(self):
        self.assertFalse(daily.decision(clock('2026-12-05T09:00:00+08:00'),
                                       report(warnings=['API quota'], notification_status='failed'))[0])

    def test_failed_or_unsaved_attempt_can_retry_until_results_are_published(self):
        now = clock('2026-12-05T09:00:00+08:00')
        old = report('2026-12-04T06:00:00+08:00', '2026-12-04T08:00:00+08:00')
        self.assertTrue(daily.decision(now, old)[0])
        self.assertTrue(daily.decision(now, old)[0])
        self.assertFalse(daily.decision(now, report())[0])

    def test_bad_or_future_timestamps_are_errors_not_permission_to_start_again(self):
        now = clock('2026-12-05T09:00:00+08:00')
        for data in [report(finish='invalid'), report(finish='2026-12-06T08:00:00+08:00'),
                     report(finish='2026-12-05T05:00:00+08:00'), report(start='2026-12-05T06:00:00')]:
            with self.assertRaises((ValueError, TypeError)):
                daily.decision(now, data)

    def test_history_read_is_pinned_and_unavailable_history_is_not_reset(self):
        calls = []
        class API:
            def request(self, path, **kwargs):
                calls.append(path)
                return {'object':{'sha':'a'*40}} if '/git/ref/' in path else json.dumps(report()).encode()
        self.assertEqual(daily.saved_report(API()), report())
        self.assertEqual(calls[-1], '/contents/latest.json?ref='+'a'*40)
        class Broken:
            def request(self, *a, **k): raise RuntimeError('unavailable')
        with self.assertRaises(RuntimeError): daily.saved_report(Broken())

    def test_manual_cli_does_not_need_history_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)/'output'
            with patch.dict(os.environ, {'GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_OUTPUT':str(output)}, clear=True), patch.object(daily,'GitHub') as api:
                daily.main()
            api.assert_not_called()
            self.assertIn('should_run=true',output.read_text())

    def test_dispatched_automatic_search_still_checks_saved_history(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)/'output'
            with patch.dict(os.environ, {'GITHUB_EVENT_NAME':'workflow_dispatch','AUTOMATIC_SEARCH':'true',
                                        'GITHUB_OUTPUT':str(output)}, clear=True), \
                 patch.object(daily,'saved_report',return_value=report()) as read, \
                 patch.object(daily,'GitHub'), patch.object(daily,'decision',return_value=(False,'2026-12-05','already saved')):
                daily.main()
            read.assert_called_once()
            self.assertIn('should_run=false',output.read_text())

    def test_workflow_keeps_history_lock_and_gates_every_expensive_step(self):
        workflow = Path('.github/workflows/search.yml').read_text()
        self.assertIn("cron: '0 22 * * *'", workflow)
        self.assertIn("cron: '17 * * * *'", Path('.github/workflows/daily-watchdog.yml').read_text())
        self.assertIn('group: sofubi-search-history', workflow)
        self.assertIn('cancel-in-progress: false', workflow)
        for step in ['Set up Python','Offline checks','Set up public marketplace browser reader',
                     'Restore previous search history','Search public sources','Save results and history']:
            self.assertIn(f"- name: {step}\n        if: steps.daily.outputs.should_run == 'true'", workflow)
        self.assertIn('continue-on-error: true', workflow)


class RecoveryTests(unittest.TestCase):
    def test_successful_github_dispatch_accepts_204_without_json_body(self):
        from unittest.mock import MagicMock
        from github_state import GitHub
        with patch.dict(os.environ, {'GITHUB_REPOSITORY':'owner/repo','GITHUB_TOKEN':'fixture-only'}):
            api = GitHub()
        response = MagicMock()
        response.__enter__.return_value = response
        response.status, response.read.return_value = 204, b''
        with patch.object(api.opener,'open',return_value=response) as request:
            self.assertIsNone(api.request('/actions/workflows/search.yml/dispatches','POST',{'ref':'main'}))
        self.assertEqual(request.call_count,1)

    def api(self, active=False):
        from unittest.mock import MagicMock
        api = MagicMock()
        def request(path, *args, **kwargs):
            if '/git/ref/' in path: return None
            if '/runs?' in path: return {'workflow_runs':[{'id':1}] if active else []}
            return None
        api.request.side_effect = request
        return api

    def test_missing_today_dispatches_current_main_with_automatic_guard(self):
        api = self.api()
        watchdog.recover(api,clock('2026-12-05T08:00:00+08:00'))
        call = api.request.call_args
        self.assertEqual(call.args[0],'/actions/workflows/search.yml/dispatches')
        self.assertEqual(call.args[2]['ref'],'main')
        self.assertTrue(call.args[2]['inputs']['automatic'])

    def test_active_search_is_never_dispatched_again(self):
        api = self.api(active=True)
        self.assertIn('already active', watchdog.recover(api,clock('2026-12-05T08:00:00+08:00')))
        self.assertTrue(all('/dispatches' not in c.args[0] for c in api.request.call_args_list))

    def test_saved_search_needs_no_active_run_queries_or_dispatch(self):
        api = self.api()
        with patch.object(watchdog,'saved_report',return_value=report()):
            watchdog.recover(api,clock('2026-12-05T09:00:00+08:00'))
        api.request.assert_not_called()

    def test_dispatch_timeout_is_not_immediately_retried(self):
        api = self.api()
        request = api.request.side_effect
        def fail(path,*args,**kwargs):
            if '/dispatches' in path: raise RuntimeError('uncertain write')
            return request(path,*args,**kwargs)
        api.request.side_effect = fail
        with self.assertRaises(RuntimeError):
            watchdog.recover(api,clock('2026-12-05T08:00:00+08:00'))
        self.assertEqual(sum('/dispatches' in c.args[0] for c in api.request.call_args_list),1)


if __name__ == '__main__':
    unittest.main()
