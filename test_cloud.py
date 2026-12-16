"""Checks for cloud history and notification behaviour, without real network calls."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import cloud_run
import github_state as state
import monitor as m
import notify_search

CONFIG = json.loads(Path(__file__).with_name('config.json').read_text())


class CompletionNotificationTests(unittest.TestCase):
    def test_application_bot_uses_short_lived_token_and_explicit_recipient(self):
        env = {'FEISHU_APP_ID': 'cli_123', 'FEISHU_APP_SECRET': 'test-secret',
               'FEISHU_RECEIVE_ID': 'ou_me', 'GITHUB_REPOSITORY': 'owner/repo', 'GITHUB_RUN_ID': '42'}
        calls = []
        class Client:
            def raw(self, url, headers, body):
                calls.append((url, headers, json.loads(body)))
                response = {'code': 0, 'access_token': 'short-lived-token'} if len(calls) % 2 else {'code': 0}
                return json.dumps(response).encode(), {}
        rows = [[{'tag': 'text', 'text': '搜索完成'}]]
        for recipient in ('ou_me', 'oc_mygroup'):
            env['FEISHU_RECEIVE_ID'] = recipient
            notify_search.send(Client(), 'Sofubi test', rows, env)
            auth, delivery = calls[-2:]
            self.assertEqual(auth[0], 'https://accounts.feishu.cn/oauth/v3/token')
            self.assertEqual(auth[2]['scope'], 'im:message:send_as_bot')
            self.assertEqual(auth[2]['client_secret'], 'test-secret')
            expected_type = 'open_id' if recipient.startswith('ou_') else 'chat_id'
            self.assertTrue(delivery[0].endswith('receive_id_type=' + expected_type))
            self.assertEqual(delivery[1]['Authorization'], 'Bearer short-lived-token')
            self.assertEqual(delivery[2]['receive_id'], recipient)
            self.assertEqual(json.loads(delivery[2]['content'])['zh_cn']['content'], rows)
            self.assertNotIn('test-secret', json.dumps(delivery))
        self.assertNotEqual(calls[1][2]['uuid'], calls[3][2]['uuid'])
        notify_search.send(Client(), 'Sofubi test', rows, env)
        self.assertEqual(calls[3][2]['uuid'], calls[5][2]['uuid'])

    def test_application_auth_failure_does_not_send_or_expose_response(self):
        class Client:
            calls = 0
            def raw(self, *args):
                self.calls += 1
                return b'{"code":20002,"msg":"private token and app secret"}', {}
        env = {'FEISHU_APP_ID': 'cli_123', 'FEISHU_APP_SECRET': 'test-secret',
               'FEISHU_RECEIVE_ID': 'ou_me'}
        client = Client()
        with self.assertRaises(notify_search.FeishuError) as error:
            notify_search.send(client, 'test', [], env)
        self.assertEqual(client.calls, 1)
        self.assertIn('20002', str(error.exception))
        self.assertNotIn('private', str(error.exception))

    def test_partial_app_configuration_never_falls_back_to_a_different_recipient(self):
        with patch.object(m, 'send_feishu') as hook:
            with self.assertRaisesRegex(notify_search.FeishuError, 'FEISHU_RECEIVE_ID'):
                notify_search.send(None, 'test', [], {'FEISHU_APP_ID': 'cli_123',
                    'FEISHU_APP_SECRET': 'secret', 'FEISHU_WEBHOOK': 'other-recipient'})
            hook.assert_not_called()
            notify_search.send(None, 'test', [], {'FEISHU_WEBHOOK': 'original-hook'})
            hook.assert_called_once()

    def test_success_uses_this_runs_published_inventory_even_without_changes(self):
        env = {'GITHUB_REPOSITORY': 'owner/repo', 'GITHUB_RUN_ID': '42',
               'SEARCH_OUTCOME': 'success', 'SAVE_OUTCOME': 'success'}
        report = {'run_id': 42, 'published_products': 2, 'events': [], 'warnings': ['source unavailable'],
                  'generated_at': '2026-11-12T00:30:00+00:00',
                  'started_at': '2026-11-12T00:00:00+00:00',
                  'stock_recheck': {'invalid': 2, 'sold_out': 3}}
        inventory = {'generated_at': report['generated_at'],
                     'items': [{'budget': 'within_estimate'}, {'budget': 'over_budget'}]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'latest.json').write_text(json.dumps(report))
            (root / 'inventory.json').write_text(json.dumps(inventory))
            title, rows = notify_search.message(root, env)
            rendered = json.dumps(rows, ensure_ascii=False)
            self.assertIn('完成', title)
            for expected in ('08:30', '30 分钟', '在售 2 件', '预算内 1 件',
                             '变化 0 件', '售罄 5 件', '1 条来源', '/actions/runs/42'):
                self.assertIn(expected, rendered)
            report['run_id'] = 41
            (root / 'latest.json').write_text(json.dumps(report))
            self.assertIn('失败', notify_search.message(root, env)[0])
            report['run_id'] = 42
            (root / 'latest.json').write_text(json.dumps(report))
            inventory['generated_at'] = '2026-11-11T00:30:00+00:00'
            (root / 'inventory.json').write_text(json.dumps(inventory))
            self.assertIn('失败', notify_search.message(root, env)[0])

    def test_search_or_save_failure_never_reads_previous_results(self):
        env = {'GITHUB_REPOSITORY': 'owner/repo', 'GITHUB_RUN_ID': '42',
               'SEARCH_OUTCOME': 'success', 'SAVE_OUTCOME': 'failure'}
        with patch.object(Path, 'read_text', side_effect=AssertionError('stale read')):
            title, rows = notify_search.message(Path('runtime'), env)
            self.assertIn('失败', title)
            self.assertIn('保存失败', json.dumps(rows, ensure_ascii=False))
            env.update(SEARCH_OUTCOME='failure', SAVE_OUTCOME='skipped')
            title, rows = notify_search.message(Path('runtime'), env)
            self.assertIn('搜索未完成', json.dumps(rows, ensure_ascii=False))


class CloudTests(unittest.TestCase):
    def test_full_search_removes_missing_and_sold_new_and_stored_products(self):
        cfg = copy.deepcopy(CONFIG)
        cfg['sources'] = []
        urls = {
            'old_deleted': 'https://jp.mercari.com/item/m100',
            'old_sold': 'https://auctions.yahoo.co.jp/jp/auction/a100',
            'new_missing': 'https://jp.mercari.com/item/m200',
            'blocked': 'https://www.ebay.com/itm/123456789012',
            'active': 'https://jp.mercari.com/item/m300',
        }
        class Client:
            def api(self, url):
                return {'base':'CNY', 'date':m.dt.date.today().isoformat(), 'rates':{}}
            def page(self, url):
                if url == urls['old_deleted']:
                    raise RuntimeError('HTTP 410')
                if url == urls['old_sold']:
                    return '<p>このオークションは終了しています</p>'
                if url == urls['new_missing']:
                    return '<h1>商品が見つかりませんでした</h1>'
                if url == urls['blocked']:
                    raise RuntimeError('HTTP 403')
                return '<h1>Marmit Godzilla</h1><div class="stock">In stock</div>'
        def item(url, stock='unknown'):
            return m.Item('Marmit Godzilla',url,'test',price='100',currency='CNY',stock=stock)
        with m.db_open(':memory:') as db:
            for key in ('old_deleted','old_sold','blocked','active'):
                m.observe(db,item(urls[key],'in_stock'),{'budget':'within_estimate'},cfg)
            with (
                patch.object(m,'collect_ebay',return_value=([],{},[])),
                patch.object(m,'collect_native_marketplaces',return_value=([],[],[])),
                patch.object(m,'collect_search',return_value=([item(urls['new_missing'])],[])),
            ):
                result = cloud_run.execute(cfg,Client(),db,include_xianyu=False)
            published = {row['url']:row for row in cloud_run.active_inventory(
                db, cfg, started_at=result['started_at'], include_xianyu=False)}
            self.assertEqual(set(published), {urls['active']})
            self.assertEqual(published[urls['active']]['stock'],'in_stock')
            self.assertEqual((result['stock_recheck']['invalid'],result['stock_recheck']['sold_out']),(2,1))
            self.assertFalse({i['url'] for i in result['events']} - set(published))

    def test_legacy_review_count_limit_cannot_skip_tracked_urls(self):
        cfg = copy.deepcopy(CONFIG)
        cfg['inventory_review'] = {'max_checks': 1}
        old = [m.Item('Marmit Godzilla',f'https://jp.mercari.com/item/m{i}','Mercari')
               for i in (100,200)]
        class Client:
            calls = []
            def page(self,url):
                self.calls.append(url)
                return '<h1>Marmit Godzilla</h1>'
        client = Client()
        with m.db_open(':memory:') as db:
            for item in old:
                m.observe(db,item,{'budget':'unknown'},cfg,baseline=True)
            for _ in range(2):
                history = [json.loads(row['data']) for row in db.execute('SELECT data FROM inventory')]
                changes = {}
                state = m.review_inventory(client,cfg,history,changes,m.dt.datetime.now(m.UTC).isoformat(),
                                           include_xianyu=False)
                self.assertEqual((state['attempted'], state['deferred']),(2,0))
                for item in changes.values():
                    m.observe(db,item,{'budget':'unknown'},cfg,baseline=True)
        self.assertEqual(client.calls,[i.url for i in old]*2)

    def test_recheck_prefers_current_listing_over_an_old_unknown_lead(self):
        cfg = copy.deepcopy(CONFIG)
        cfg['inventory_review'] = {'max_checks': 1}
        old = m.Item('Marmit Godzilla','https://jp.mercari.com/item/m100','Mercari')
        started_at = m.dt.datetime.now(m.UTC).isoformat()
        fresh = m.Item('Marmit Godzilla','https://jp.mercari.com/item/m200','Mercari',
                       listing_checked_at=started_at)
        class Client:
            calls = []
            def page(self, url):
                self.calls.append(url)
                return '<h1>Marmit Godzilla</h1><div class=stock>In stock</div>'
        client = Client()
        items = {fresh.url:fresh}
        m.review_inventory(client,cfg,[m.asdict(old)],items,started_at,include_xianyu=False)
        self.assertEqual(client.calls,[fresh.url,old.url])
        self.assertEqual(items[fresh.url].stock,'in_stock')

    def test_default_inventory_review_checks_all_candidates_beyond_previous_cap(self):
        cfg = copy.deepcopy(CONFIG)
        started_at = m.dt.datetime.now(m.UTC).isoformat()
        items = {url: m.Item('Marmit Godzilla',url,'Mercari',listing_checked_at=started_at)
                 for i in range(361) if (url := f'https://jp.mercari.com/item/m{i}')}
        class Client:
            def page(self, url):
                return '<h1>Marmit Godzilla</h1><div class=stock>In stock</div>'
        state = m.review_inventory(Client(),cfg,[],items,started_at,include_xianyu=False)
        self.assertEqual((state['attempted'],state['available'],state['deferred']),(361,361,0))

    def test_mandarake_search_card_needs_a_product_page_even_when_review_is_deferred(self):
        cfg = copy.deepcopy(CONFIG)
        cfg['inventory_review'] = {'max_checks': 0}
        started_at = m.dt.datetime.now(m.UTC).isoformat()
        url = 'https://order.mandarake.co.jp/order/detailPage/item?itemCode=1353301676&lang=en'
        items = {url: m.Item('Marmit Godzilla', url, 'Mandarake', stock='in_stock',
                             checked_at=started_at, stock_evidence=m.MANDARAKE_LIST_STOCK)}
        state = m.review_inventory(object(), cfg, [], items, started_at, include_xianyu=False)
        self.assertEqual(items[url].stock, 'unknown')
        self.assertEqual(state['deferred'], 1)

    def test_disabling_xianyu_does_not_query_or_publish_xianyu_events(self):
        config = copy.deepcopy(CONFIG)
        config['sources'] = []
        item = m.Item('Marmit 千禧哥斯拉 sofubi', 'https://www.goofish.com/item?id=969892557109',
                      '闲鱼', '1000', 'CNY', 'in_stock',
                      stock_evidence='Xianyu itemDO status via RapidAPI')

        class Client:
            def api(self, url):
                return {'base': 'CNY', 'date': m.dt.date.today().isoformat(), 'rates': {}}

        def fresh_xianyu(*args):
            item.checked_at = m.dt.datetime.now(m.UTC).isoformat()
            return [item], {'source': '闲鱼'}, []

        conn = m.db_open(':memory:')
        try:
            with patch.object(m, 'collect_ebay', return_value=([], {}, [])), \
                 patch.object(m, 'collect_native_marketplaces', return_value=([], [], [])), \
                 patch.object(m, 'collect_search', side_effect=lambda *a, **k: (k['api_items'], [])), \
                 patch.object(m, 'collect_xianyu', side_effect=fresh_xianyu) as xianyu:
                enabled = cloud_run.execute(config, Client(), conn, include_xianyu=True)
                disabled = cloud_run.execute(config, Client(), conn, include_xianyu=False)
            xianyu.assert_called_once()
            self.assertEqual([i['url'] for i in enabled['events']], [item.url])
            self.assertEqual(disabled['events'], [])
            self.assertEqual(disabled['candidate_products'], 0)
            self.assertEqual(list(cloud_run.active_inventory(
                conn, config, started_at=disabled['started_at'], include_xianyu=False)), [])
            self.assertEqual([i['url'] for i in cloud_run.active_inventory(
                conn, config, started_at=disabled['started_at'], include_xianyu=True)], [])
            self.assertEqual([i['url'] for i in cloud_run.active_inventory(
                conn, config, started_at=enabled['started_at'], include_xianyu=True)], [item.url])
        finally:
            conn.close()

    def test_search_records_then_acknowledges_web_events_without_sending(self):
        config = copy.deepcopy(CONFIG)
        config['sources'] = [{'name': 'test', 'kind': 'catalog'}]
        count = config['max_notifications'] + 5
        items = [m.Item('Marmit Godzilla Sofubi', f'https://example.com/{i}', 'test',
                        '1000', 'CNY', 'in_stock') for i in range(count)]
        class Client:
            def api(self, url):
                return {'base': 'CNY', 'date': m.dt.date.today().isoformat(), 'rates': {}}
        def fresh_items(*args):
            return [m.replace(item, checked_at=m.dt.datetime.now(m.UTC).isoformat()) for item in items], []

        conn = m.db_open(':memory:')
        with patch.object(m, 'collect_catalog', side_effect=fresh_items), \
             patch.object(m, 'collect_search', return_value=([], [])), \
             patch.object(m, 'send_feishu') as send:
            first = cloud_run.execute(config, Client(), conn)
            second = cloud_run.execute(config, Client(), conn)
        self.assertEqual(len(first['events']), count)
        self.assertEqual(second['events'], [])
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM inventory').fetchone()[0], count)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM pending').fetchone()[0], 0)
        send.assert_not_called()
        conn.close()

    def test_export_hides_confirmed_unavailable_and_keeps_restock_history(self):
        with m.db_open(':memory:') as conn:
            urls = {stock: f'https://example.com/{stock}'
                    for stock in ('in_stock', 'out_of_stock', 'unknown')}
            price = {'budget': 'within_estimate'}
            started_at = m.dt.datetime.now(m.UTC).isoformat()
            def published():
                return {item['url'] for item in cloud_run.active_inventory(
                    conn, CONFIG, started_at=started_at, include_xianyu=False)}
            for stock, url in urls.items():
                item = m.Item('Marmit Godzilla Sofubi', url, 'test', '1000', 'CNY', stock, checked_at=started_at)
                m.observe(conn, item, price, CONFIG)
            stale = m.Item('Marmit Godzilla Sofubi', 'https://example.com/old', 'test', stock='in_stock',
                           checked_at='2020-01-01T00:00:00+00:00')
            m.observe(conn, stale, price, CONFIG)
            self.assertEqual(published(), {urls['in_stock']})
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM inventory').fetchone()[0], 4)
            # A failed recheck cannot reintroduce a confirmed ended listing.
            item = m.Item('Marmit Godzilla Sofubi', urls['out_of_stock'], 'test',
                          '1000', 'CNY', 'unknown')
            m.observe(conn, item, price, CONFIG)
            self.assertNotIn(item.url, published())
            # A subsequent confirmed restock is eligible for the product list again.
            item.stock = 'in_stock'
            item.checked_at = started_at
            m.observe(conn, item, price, CONFIG)
            self.assertIn(item.url, published())
            self.assertEqual(conn.execute('SELECT reason FROM pending WHERE url=?',
                                          (item.url,)).fetchone()['reason'], '重新确认有货')
        conn.close()

    def test_recovered_source_is_not_a_restock_and_parser_failure_isolated(self):
        cfg = copy.deepcopy(CONFIG)
        cfg['sources'] = []
        url = 'https://jp.mercari.com/item/m100'
        class Client:
            broken = True
            def api(self, url):
                return {'base':'CNY', 'date':m.dt.date.today().isoformat(), 'rates':{}}
            def page(self, url):
                if self.broken:
                    raise TypeError('malformed remote product')
                return '<h1>Marmit Godzilla</h1><div class=stock>In stock</div><img class=product-image alt srcset>'
        client = Client()
        with m.db_open(':memory:') as db:
            m.observe(db, m.Item('Marmit Godzilla', url, 'Mercari', '100', 'CNY', 'in_stock'),
                      {'budget':'within_estimate'}, cfg, baseline=True)
            with (
                patch.object(m,'collect_ebay',return_value=([],{},[])),
                patch.object(m,'collect_native_marketplaces',return_value=([],[],[])),
                patch.object(m,'collect_search',return_value=([],[])),
            ):
                failed = cloud_run.execute(cfg, client, db, include_xianyu=False)
                client.broken = False
                recovered = cloud_run.execute(cfg, client, db, include_xianyu=False)
            self.assertEqual(failed['stock_recheck']['unverified'], 1)
            self.assertEqual(recovered['stock_recheck']['available'], 1)
            self.assertEqual(recovered['events'], [])
            self.assertEqual([i['url'] for i in cloud_run.active_inventory(
                db, cfg, started_at=recovered['started_at'], include_xianyu=False)], [url])

    def test_restore_existing_branch_missing_or_invalid_db_does_not_reset(self):
        class Broken:
            def request(self, path, **kwargs):
                return {'object': {'sha': 'a' * 40}} if path.startswith('/git/ref/') else b'not sqlite'
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(Exception):
                state.restore(Broken(), Path(temp))
            self.assertFalse((Path(temp) / 'state.sqlite3').exists())
            self.assertFalse((Path(temp) / state.MARKER).exists())

    def test_changed_history_head_refuses_write(self):
        class Changed:
            def request(self, path, **kwargs):
                return {'object': {'sha': 'b' * 40}}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / state.MARKER).write_text(json.dumps({'head': 'a' * 40}))
            with self.assertRaisesRegex(RuntimeError, 'changed'):
                state.save(Changed(), root)

    def test_publish_recovers_from_transient_ref_error_without_overwriting_new_head(self):
        old, new = 'a' * 40, 'b' * 40

        class Api:
            head = old
            writes = 0
            def request(self, path, method='GET', data=None, **kwargs):
                if method == 'GET':
                    return {'object': {'sha': self.head}}
                self.writes += 1
                if self.writes == 1:
                    raise state.GitHubStorageError('HTTP 500', retryable=True)
                self.head = data['sha']
                raise state.GitHubStorageError('Response timed out', retryable=True)

        api = Api()
        with patch.object(state.time, 'sleep'):
            state.publish(api, old, new)
        self.assertEqual(api.head, new)
        self.assertEqual(api.writes, 2)
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            state.publish(api, old, 'c' * 40)
        self.assertEqual(api.writes, 2)

    def test_first_save_publishes_database_and_reports_in_one_commit(self):
        calls = []
        class Api:
            def request(self, path, method='GET', data=None, **kwargs):
                calls.append((path, method, data))
                if path.startswith('/git/ref/heads/'):
                    return None
                if path.startswith('/git/commits/'):
                    return {'tree': {'sha': 't' * 40}}
                if path == '/git/blobs':
                    return {'sha': 'd' * 40}
                if path == '/git/trees':
                    return {'sha': 'e' * 40}
                if path == '/git/commits':
                    return {'sha': 'f' * 40}
                return {}
        with tempfile.TemporaryDirectory() as temp, patch.dict('os.environ', {'GITHUB_SHA': 'a' * 40}):
            root = Path(temp)
            state.restore(Api(), root)
            conn = m.db_open(root / 'state.sqlite3'); conn.close()
            for name in ('latest.json', 'inventory.json'):
                (root / name).write_text('{}')
            state.save(Api(), root)
        tree = next(c[2] for c in calls if c[0] == '/git/trees')
        self.assertEqual({x['path'] for x in tree['tree']}, {'state.sqlite3', 'latest.json', 'inventory.json'})
        self.assertEqual(calls[-1], ('/git/refs', 'POST', {'ref': 'refs/heads/sofubi-data', 'sha': 'f' * 40}))


if __name__ == '__main__':
    unittest.main()
