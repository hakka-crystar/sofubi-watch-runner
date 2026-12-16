"""Transient source recovery must restore work without asserting stale stock."""
import copy
from email.message import Message
import unittest
from unittest.mock import patch

import monitor as m
from upstream import UpstreamError
from test_monitor import CONFIG


class RecoveryTests(unittest.TestCase):
    def history(self):
        return [{'url': 'https://paypayfleamarket.yahoo.co.jp/item/z10000000'+str(i),
                 'title': 'Marmit Godzilla sofubi', 'source': 'Yahoo!フリマ',
                 'stock': 'in_stock', 'checked_at': '2026-12-15T00:00:00+00:00'}
                for i in range(1, 3)]

    def test_inventory_recovers_exact_product_then_finishes_remaining_queue(self):
        history = self.history()
        items = {}
        class Client:
            def page(self, url): pass
        def current(row):
            return m.Item(row['title'], row['url'], row['source'], stock='in_stock',
                          checked_at='2026-12-16T10:00:00+00:00')
        with patch.object(m, 'check_product', side_effect=[UpstreamError(429),
                          current(history[0]), current(history[1])]) as check:
            state = m.review_inventory(Client(), CONFIG, history, items,
                        '2026-12-16T09:00:00+00:00', include_xianyu=True)
        self.assertEqual(check.call_args_list[0].args[2], check.call_args_list[1].args[2])
        self.assertEqual((state['available'], state['unverified'], state['deferred']), (2, 0, 0))
        self.assertEqual(state['candidates'], 2)
        self.assertEqual(state['recovery_attempts'], 1)
        self.assertEqual(state['recovered_sources'], ['paypayfleamarket.yahoo.co.jp'])
        self.assertEqual(len(items), 2)

    def test_inventory_persistent_rate_limit_retains_truthful_unverified_counts(self):
        class Client:
            def page(self, url): pass
        items = {}
        with patch.object(m, 'check_product', side_effect=UpstreamError(429)) as check:
            state = m.review_inventory(Client(), CONFIG, self.history(), items,
                        '2026-12-16T09:00:00+00:00', include_xianyu=True)
        self.assertEqual(check.call_count, 2)
        self.assertEqual((state['unverified'], state['deferred']), (1, 1))
        self.assertEqual(state['available'], 0)
        self.assertTrue(all(item.stock == 'unknown' for item in items.values()))
        self.assertEqual(state['recovered_sources'], [])

    def test_inventory_does_not_retry_permanent_denial_or_quota_exhaustion(self):
        class Client:
            def page(self, url): pass
        for error in (UpstreamError(403), UpstreamError(429, kind='quota_exhausted')):
            with self.subTest(error=error.public()), patch.object(m, 'check_product', side_effect=error) as check:
                state = m.review_inventory(Client(), CONFIG, self.history(), {},
                            '2026-12-16T09:00:00+00:00', include_xianyu=True)
                self.assertEqual(check.call_count, 1)
                self.assertEqual(state['recovery_attempts'], 0)
                self.assertEqual((state['unverified'], state['deferred']), (1, 1))

    def test_production_default_restores_serial_baseline(self):
        client = m.HTTP()
        self.addCleanup(client.close)
        self.assertIsNone(client.source_pool)

    def test_temporary_rate_limit_does_not_poison_other_product_pages(self):
        client = m.HTTP(delay=0)
        self.addCleanup(client.close)
        with patch.object(client, 'check_robots'), patch.object(client, 'raw', side_effect=[
                UpstreamError(429), (b'current page', Message())]):
            with self.assertRaisesRegex(RuntimeError, 'HTTP 429'):
                client.page('https://example.com/products/a')
            self.assertEqual(client.page('https://example.com/products/b'), 'current page')
        self.assertNotIn('example.com', client.source_failures)

    def test_temporary_robots_error_is_retried_after_backoff(self):
        client = m.HTTP(delay=0)
        self.addCleanup(client.close)
        with patch.object(m.time, 'monotonic', return_value=100), patch.object(client, 'raw',
                side_effect=RuntimeError('Network request failed or timed out')):
            with self.assertRaisesRegex(RuntimeError, 'robots.txt unavailable'):
                client.check_robots('https://example.com/products/a')
        with patch.object(m.time, 'monotonic', return_value=161), patch.object(client, 'raw',
                return_value=(b'User-agent: *\nAllow: /', Message())) as request:
            client.check_robots('https://example.com/products/b')
            self.assertEqual(request.call_count, 1)

    def test_final_rate_limit_preserves_retry_after_for_next_request(self):
        client = m.HTTP(delay=0)
        self.addCleanup(client.close)
        with patch.object(m.time, 'monotonic', return_value=100), patch.object(m.time, 'sleep'), \
                patch.object(client, '_raw_once', side_effect=UpstreamError(429, retry_after=17)):
            with self.assertRaises(UpstreamError):
                client.raw('https://example.com/products/a')
        with patch.object(m.time, 'monotonic', return_value=101), patch.object(m.time, 'sleep') as sleep:
            client.pace('https://example.com/products/b')
            sleep.assert_called_once_with(16)

    def test_transient_pagination_recovery_preserves_all_queries_and_next_pages(self):
        for status in (429, 500, 503):
            with self.subTest(status=status):
                config = copy.deepcopy(CONFIG)
                config['brands'] = config['brands'][:2]
                calls = []
                failed = set()
                class Client:
                    def page(self, url):
                        calls.append(url)
                        if url not in failed:
                            failed.add(url)
                            raise UpstreamError(status)
                        return url
                def parse(platform, content, url):
                    number = '3' if 'next=1' in url else str(len(failed))
                    return ([{'url': 'https://paypayfleamarket.yahoo.co.jp/item/z'+str(100000000+int(number)),
                              'title': 'Marmit Godzilla sofubi'}],
                            None if 'next=1' in url else url+('&' if '?' in url else '?')+'next=1', None)
                with patch.object(m, 'parse_native', side_effect=parse), \
                        patch.object(m, 'native_result_state', return_value='results'):
                    items, coverage, notes = m.collect_native_marketplaces(Client(), config, platforms=['paypay'])
                self.assertTrue(items)
                self.assertEqual(coverage[0]['status'], 'searched')
                self.assertEqual(coverage[0]['pages_remaining'], 0)
                self.assertEqual(coverage[0]['pages_recovered'], 4)
                self.assertEqual(len(calls), 8)
                self.assertEqual(notes, [])

    def test_persistent_failure_keeps_unread_page_and_reports_partial_work(self):
        config = copy.deepcopy(CONFIG)
        config['brands'] = config['brands'][:1]
        class Client:
            def page(self, url): raise UpstreamError(429)
        _, coverage, notes = m.collect_native_marketplaces(Client(), config, platforms=['paypay'])
        self.assertEqual(coverage[0]['status'], 'failed')
        self.assertEqual(coverage[0]['pages_remaining'], 1)
        self.assertEqual(coverage[0]['pages_attempted'], 2)
        self.assertTrue(notes)

    def test_access_denial_is_not_retried(self):
        config = copy.deepcopy(CONFIG)
        config['brands'] = config['brands'][:1]
        class Client:
            calls = 0
            def page(self, url):
                self.calls += 1
                raise UpstreamError(403)
        client = Client()
        m.collect_native_marketplaces(client, config, platforms=['paypay'])
        self.assertEqual(client.calls, 1)
