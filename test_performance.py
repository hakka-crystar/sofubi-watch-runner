"""Concurrency, freshness and private-data boundary regressions; no network calls."""
import concurrent.futures
from email.message import Message
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import monitor as m
from source_pool import SourcePool, checked_results
from github_state import GitHub
from runner_setup import prepare
import daily_watchdog


class SchedulingTests(unittest.TestCase):
    def test_independent_hosts_overlap_but_same_host_and_browser_thread_stay_serial(self):
        entered = [threading.Event(), threading.Event()]
        release = threading.Event()
        closed = []
        class Reader:
            def __init__(self): self.owner = threading.get_ident()
            def close(self): closed.append((self.owner, threading.get_ident()))
        pool = SourcePool(Reader)
        try:
            def first(reader, index):
                self.assertEqual(reader.owner, threading.get_ident())
                entered[index].set()
                self.assertTrue(release.wait(3))
                return index
            one = pool.submit('one.example', first, 0)
            two = pool.submit('two.example', first, 1)
            self.assertTrue(all(event.wait(3) for event in entered))
            behind = threading.Event()
            three = pool.submit('one.example', lambda reader: behind.set())
            self.assertFalse(behind.is_set())
            release.set()
            self.assertEqual([one.result(3), two.result(3)], [0, 1])
            three.result(3)
        finally:
            release.set()
            pool.close()
        self.assertTrue(all(owner == closer for owner, closer in closed))

    def test_every_candidate_is_retained_in_order_including_failures(self):
        pool = SourcePool(lambda: type('Reader', (), {'close': lambda self: None})())
        client = type('Client', (), {'source_pool': pool})()
        candidates = [(f'https://host{i % 4}.example/products/{i}', str(i)) for i in range(61)]
        def check(reader, candidate):
            if candidate[1] == '20': raise RuntimeError('fixture denial')
            return candidate[1]
        try:
            result = list(checked_results(client, candidates, check))
        finally:
            pool.close()
        self.assertEqual([candidate for candidate, _, _ in result], candidates)
        self.assertEqual(sum(error is None for _, _, error in result), 60)
        self.assertEqual(str(result[20][2]), 'fixture denial')

    def test_page_observations_are_reused_only_within_one_run(self):
        client = m.HTTP(delay=0)
        headers = Message(); headers['Content-Type'] = 'text/html; charset=utf-8'
        try:
            with patch.object(client, 'check_robots'), patch.object(client, 'raw', return_value=(b'current', headers)) as raw:
                self.assertEqual(client.page('https://example.com/products/a'), 'current')
                self.assertEqual(client.page('https://example.com/products/a#photo'), 'current')
                self.assertEqual(raw.call_count, 1)
                self.assertEqual(client.metrics['page_cache_hits'], 1)
            self.assertEqual(client.worker_copy().cache, client.cache)
            self.assertEqual(m.HTTP(parallel=False).cache, {})
        finally:
            client.close()

    def test_repeated_unavailable_robots_does_not_repeat_network_or_imply_stock(self):
        client = m.HTTP(delay=0)
        try:
            with patch.object(client, 'raw', side_effect=RuntimeError('Network request failed or timed out')) as request:
                for suffix in ('one', 'two', 'three'):
                    with self.assertRaisesRegex(RuntimeError, 'robots.txt unavailable'):
                        m.check_product(client, 'fixture', 'https://example.com/products/' + suffix)
                self.assertEqual(request.call_count, 1)
        finally:
            client.close()

    def test_access_denial_stops_same_source_without_hiding_other_sources(self):
        client = m.HTTP(delay=0)
        headers = Message()
        try:
            with patch.object(client, 'check_robots'), patch.object(client, 'raw', side_effect=[RuntimeError('HTTP 403'), (b'other source', headers)]) as request:
                for path in ('one', 'two'):
                    with self.assertRaisesRegex(RuntimeError, 'HTTP 403'):
                        client.page('https://denied.example/products/' + path)
                self.assertEqual(client.page('https://other.example/products/a'), 'other source')
                self.assertEqual(request.call_count, 2)
        finally:
            client.close()

    def test_host_pacing_is_preserved(self):
        client = m.HTTP(delay=0.8)
        try:
            with patch.object(m.time, 'monotonic', return_value=100), patch.object(m.time, 'sleep') as sleep:
                client.pace('https://example.com/one')
                client.pace('https://example.com/two')
                client.pace('https://another.example/one')
                self.assertAlmostEqual(sleep.call_args.args[0], 0.8)
                self.assertEqual(sleep.call_count, 1)
        finally:
            client.close()


class PrivateDataTests(unittest.TestCase):
    def test_storage_credentials_are_distinct_from_public_workflow_credentials(self):
        env = {'GITHUB_REPOSITORY': 'owner/public-code', 'GITHUB_TOKEN': 'public-fixture',
               'SOFUBI_DATA_REPOSITORY': 'owner/private-data', 'SOFUBI_DATA_TOKEN': 'private-fixture'}
        with patch.dict(os.environ, env, clear=True):
            data, workflow = GitHub(), GitHub(for_workflow=True)
        self.assertEqual((data.repo, data.token), ('owner/private-data', 'private-fixture'))
        self.assertEqual((workflow.repo, workflow.token), ('owner/public-code', 'public-fixture'))

    def test_recovery_reads_private_report_and_dispatches_only_public_runner(self):
        from unittest.mock import MagicMock
        workflow, data = MagicMock(), MagicMock()
        data.request.return_value = None
        workflow.request.side_effect = lambda path, *args, **kwargs: {'workflow_runs': []} if '/runs?' in path else None
        import datetime as dt
        daily_watchdog.recover(workflow, dt.datetime.fromisoformat('2026-12-16T08:00:00+08:00'), data)
        self.assertEqual(data.request.call_args.args[0], '/git/ref/heads/sofubi-data')
        self.assertIn('/dispatches', workflow.request.call_args.args[0])
        self.assertFalse(any('/contents/' in call.args[0] for call in workflow.request.call_args_list))

    def environment(self):
        return {name: 'fixture' for name in ('SOFUBI_DATA_REPOSITORY', 'SOFUBI_DATA_TOKEN',
                'EBAY_CLIENT_ID', 'EBAY_CLIENT_SECRET', 'RAPIDAPI_KEY', 'TAVILY_API_KEY',
                'FEISHU_APP_ID', 'FEISHU_APP_SECRET', 'FEISHU_RECEIVE_ID')} | {'GITHUB_REPOSITORY': 'owner/public'}

    def test_missing_keys_stop_before_reading_or_saving_inventory(self):
        from unittest.mock import MagicMock
        api = MagicMock()
        with self.assertRaisesRegex(RuntimeError, 'Missing repository secrets'):
            prepare({}, api, Path('must-not-exist.json'))
        api.request.assert_not_called()

    def test_public_data_destination_is_rejected(self):
        from unittest.mock import MagicMock
        api = MagicMock(); api.repo = 'owner/another-public'
        api.request.return_value = {'private': False}
        with self.assertRaisesRegex(RuntimeError, 'must remain private'):
            prepare(self.environment(), api, Path('must-not-exist.json'))
        self.assertEqual(api.request.call_count, 1)

    def test_private_configuration_is_pinned_and_not_logged(self):
        from unittest.mock import MagicMock
        api = MagicMock(); api.repo = 'owner/private'
        config = {'brands': [{'name': 'fixture'}], 'owned_regex': 'private preference'}
        api.request.side_effect = [{'private': True, 'default_branch': 'main'},
                                   {'object': {'sha': 'a' * 40}}, json.dumps(config).encode()]
        with tempfile.TemporaryDirectory() as directory, patch('builtins.print') as log:
            target = Path(directory) / 'config.json'
            env = {key: value for key, value in self.environment().items()
                   if not key.startswith('FEISHU_')}
            prepare(env, api, target)
            self.assertEqual(json.loads(target.read_text()), config)
            self.assertNotIn('private preference', str(log.call_args_list))
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(api.request.call_args.args[0], '/contents/config.json?ref=' + 'a' * 40)


if __name__ == '__main__':
    unittest.main()
