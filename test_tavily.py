"""Offline provider integration and exhaustive discovery checks. No real credits used."""
import copy
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import monitor as m
from native_marketplaces import parse_native

CONFIG = json.loads(Path(__file__).with_name('config.json').read_text())


class SearchClient:
    def __init__(self, results=None, failure=None):
        self.calls = []
        self.results = results if results is not None else []
        self.failure = failure

    def api(self, url, headers=None, body=None):
        self.calls.append((url, headers, json.loads(body) if body else None))
        if self.failure:
            raise RuntimeError(self.failure)
        if 'tavily' in url:
            return {'results': self.results, 'usage': {'credits': 1}}
        return {'web': {'results': self.results}}

    def page(self, url):
        raise RuntimeError('robots.txt disallows this URL; source skipped')


class TavilyTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict('os.environ', {'TAVILY_API_KEY': 'offline-fixture', 'BRAVE_SEARCH_API_KEY': ''})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.config = copy.deepcopy(CONFIG)
        self.config['native_search']['enabled'] = False
        self.config['web_search']['marketplace_priority'] = False
        self.config['web_search']['shopping_only'] = False
        self.config['web_search']['max_queries'] = 1

    def test_basic_search_keeps_multilingual_query_and_never_escalates(self):
        client = SearchClient()
        with patch.object(m, 'generated_queries', return_value=['ゴジラ ソフビ サルジルシ', '哥斯拉 sofubi 山吉屋', 'Godzilla sofubi Marmit']):
            self.config['web_search']['max_queries'] = 3
            m.collect_search(client, self.config)
        self.assertEqual([c[2]['language'] for c in client.calls], ['ja', 'zh-cn', 'en'])
        for url, headers, payload in client.calls:
            self.assertEqual(url, 'https://api.tavily.com/search')
            self.assertEqual(headers['Authorization'], 'Bearer offline-fixture')
            self.assertEqual(payload['search_depth'], 'basic')
            self.assertFalse(payload['auto_parameters'])
            self.assertFalse(payload['include_answer'])
            self.assertFalse(payload['include_raw_content'])
            self.assertFalse(payload['filter_by_language'])
        self.assertEqual(client.search_state['queries_succeeded'], 3)
        self.assertEqual(client.search_state['reported_credits'], 3)

    def test_snippets_do_not_become_stock_or_price_and_bad_urls_do_not_drop_query(self):
        client = SearchClient([
            {'title': 'Marmit Godzilla sofubi', 'url': 'javascript:alert(1)'},
            {'title': 'Marmit Godzilla sofubi', 'url': 'https://example.com/product?utm_source=x', 'content': 'In stock $1'},
            {'title': 'Marmit Godzilla sofubi', 'url': 'https://example.com/product'},
            {'title': 'Frog Tree Godzilla sofubi', 'url': 'https://example.com/frog'},
        ])
        items, warnings = m.collect_search(client, self.config)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, 'https://example.com/product')
        self.assertEqual(items[0].stock, 'unknown')
        self.assertIsNone(items[0].price)
        self.assertEqual(client.search_state['discovered_links'], 1)
        self.assertTrue(warnings)

    def test_invalid_key_stops_after_one_attempt_without_fallback_or_leak(self):
        self.config['web_search']['max_queries'] = 17
        client = SearchClient(failure='HTTP 401')
        with patch.dict('os.environ', {'BRAVE_SEARCH_API_KEY': 'other-fixture'}):
            items, warnings = m.collect_search(client, self.config)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.search_state['provider'], 'tavily')
        self.assertEqual(client.search_state['status'], 'failed')
        self.assertFalse(items)
        self.assertNotIn('offline-fixture', str(warnings))
        self.assertNotIn('other-fixture', str(warnings))

    def test_quota_and_rate_limit_do_not_retry_or_switch_provider(self):
        for code in (429, 432, 433):
            client = SearchClient(failure='HTTP ' + str(code))
            m.collect_search(client, self.config)
            self.assertEqual(len(client.calls), 1)
            self.assertEqual(client.search_state['status'], 'failed')

    def test_restored_monthly_counter_cannot_stop_search(self):
        conn = m.db_open(':memory:')
        self.addCleanup(conn.close)
        for _ in range(900):
            self.assertIsNot(m.reserve_search(conn, 'tavily'), False)
        client = SearchClient()
        _, warnings = m.collect_search(client, self.config, usage_conn=conn)
        self.assertEqual(len(client.calls), len(m.search_plan(self.config)))
        self.assertEqual(client.search_state['status'], 'searched')
        self.assertEqual(client.search_state['monthly_attempts'], 900+len(client.calls))
        self.assertIsNone(client.search_state['monthly_limit'])
        self.assertFalse(any('900' in w for w in warnings))

    def test_attempts_persist_and_are_counted_conservatively_even_on_timeout(self):
        conn = m.db_open(':memory:')
        self.addCleanup(conn.close)
        for _ in range(2):
            client = SearchClient(failure='Network request failed or timed out')
            m.collect_search(client, self.config, usage_conn=conn)
        self.assertEqual(conn.execute('SELECT attempts FROM search_usage').fetchone()[0], 2*len(m.search_plan(self.config)))

    def test_missing_keys_report_not_connected_and_do_not_search(self):
        client = SearchClient()
        with patch.dict('os.environ', {'TAVILY_API_KEY': '', 'BRAVE_SEARCH_API_KEY': ''}):
            m.collect_search(client, self.config)
        self.assertFalse(client.calls)
        self.assertEqual(client.search_state['status'], 'not_connected')

    def test_legacy_brave_remains_available_when_tavily_key_absent(self):
        client = SearchClient()
        with patch.dict('os.environ', {'TAVILY_API_KEY': '', 'BRAVE_SEARCH_API_KEY': 'legacy-fixture'}):
            m.collect_search(client, self.config)
        self.assertTrue(client.calls[0][0].startswith('https://api.search.brave.com/'))
        self.assertEqual(client.search_state['provider'], 'brave')

    def test_search_queries_run_before_catalogs(self):
        config = copy.deepcopy(self.config)
        config['sources'] = [{'name': 'store', 'kind': 'catalog'}]
        calls = []
        class Client(SearchClient):
            def api(self, url, headers=None, body=None):
                if url == config['fx_url']:
                    return {'base': 'CNY', 'date': m.dt.date.today().isoformat(), 'rates': {}}
                calls.append('search')
                return super().api(url, headers, body)
        def catalog(*args):
            calls.append('catalog')
            return [], []
        conn = m.db_open(':memory:')
        with patch.object(m, 'collect_catalog', side_effect=catalog):
            output = m.run(config, Client(), conn, dry_run=True)
        conn.close()
        self.assertEqual(calls, ['search']*len(m.search_plan(config)) + ['catalog'])
        self.assertEqual(output['web_search']['queries_succeeded'], len(m.search_plan(config)))


class MarketplaceTests(unittest.TestCase):
    def test_legacy_detail_and_candidate_limits_cannot_truncate_full_verification(self):
        config = copy.deepcopy(CONFIG)
        config['web_search']['max_checks'] = 1
        config['web_search']['max_candidates'] = 2
        config['web_search']['max_queries'] = 1
        results = [{'title':'Marmit Godzilla','url':f'https://auctions.yahoo.co.jp/jp/auction/a{n}'} for n in range(81)]
        class Client(SearchClient):
            details = []
            def page(self, url):
                self.details.append(url)
                return '<h1>Marmit Godzilla</h1><div class="stock">In stock</div>'
        client = Client(results)
        items, warnings = m.collect_search(client, config)
        self.assertEqual(len(items),81)
        self.assertEqual(set(client.details), {row['url'] for row in results})
        self.assertTrue(all(i.stock=='in_stock' for i in items))
        self.assertEqual(client.search_state['detail_checks_deferred'],0)
        self.assertFalse(any('cap reached' in warning for warning in warnings))

    def test_brand_only_queries_cover_titles_that_omit_sofubi(self):
        plan = m.search_plan(self.config)
        ebay = [p['query'] for p in plan if p['platform'] and p['platform']['id']=='ebay']
        self.assertIn('Godzilla Marmit',ebay)
        self.assertTrue(m.shopping_link('https://www.ebay.com/itm/227520268073'))

    def test_unread_candidates_are_checked_before_recently_verified_ones(self):
        first,second=self.urls[:2]
        result=m.fair_candidates({first:'Marmit Godzilla',second:'Marmit Godzilla'},self.config,{first:{'checked_at':'2026-11-01'}})
        # Within a platform, an earlier live check cannot monopolize future runs.
        same_platform={first:'Marmit Godzilla','https://auctions.yahoo.co.jp/jp/auction/b123':'Marmit Godzilla'}
        self.assertEqual(m.fair_candidates(same_platform,self.config,{first:{'checked_at':'2026-11-01'}})[0][0],
                         'https://auctions.yahoo.co.jp/jp/auction/b123')

    def setUp(self):
        self.config = copy.deepcopy(CONFIG)
        self.config['native_search']['enabled'] = False
        self.env = patch.dict('os.environ', {'TAVILY_API_KEY': 'offline-fixture'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.urls = [
            'https://auctions.yahoo.co.jp/jp/auction/a1234567890',
            'https://paypayfleamarket.yahoo.co.jp/item/z691578592',
            'https://jp.mercari.com/item/m12345678900',
            'https://www.suruga-ya.jp/product/detail/602285980',
            'https://order.mandarake.co.jp/order/detailPage/item?itemCode=1234567890',
            'https://www.ebay.com/itm/123456789012',
        ]

    def test_all_platforms_get_four_queries_and_each_brand_gets_its_own_query(self):
        plan = m.search_plan(self.config)
        self.assertEqual(len(plan), 4 * len(m.MARKETPLACES) + len(self.config['brands']))
        self.assertEqual([t['platform']['id'] for t in plan[:len(m.MARKETPLACES)]], [p['id'] for p in m.MARKETPLACES])
        for p in m.MARKETPLACES:
            self.assertEqual(sum(t['platform'] == p for t in plan), 4)
        self.assertEqual([t['query'] for t in plan[4*len(m.MARKETPLACES):]],
                         [b.get('indexed_query', 'Godzilla ' + b['en']) for b in self.config['brands']])

    def test_domains_are_restricted_and_other_sites_cannot_consume_a_platforms_quota(self):
        self.config['web_search']['max_checks'] = len(m.MARKETPLACES)
        client = SearchClient([{'title': 'Marmit Godzilla sofubi', 'url': u,
                                'content': 'In stock, only $1'} for u in self.urls])
        items, _ = m.collect_search(client, self.config)
        self.assertEqual(len(client.calls), len(m.search_plan(self.config)))
        for index, (_, _, payload) in enumerate(client.calls[:4*len(m.MARKETPLACES)]):
            self.assertEqual(payload['include_domains'], m.MARKETPLACES[index % len(m.MARKETPLACES)]['domains'])
            self.assertEqual(payload['include_domains_mode'], 'restrict')
        self.assertEqual({m.marketplace_for(i.url)['id'] for i in items},
                         {p['id'] for p in m.MARKETPLACES})
        for detail in client.search_state['platforms']:
            self.assertEqual(detail['queries_succeeded'], 4)
            self.assertEqual(detail['discovered_links'], 1)
            self.assertEqual(detail['detail_attempts'], 1)
            self.assertEqual(detail['status'], 'details_unverified')
            self.assertEqual(detail['available_products'], 0)
        self.assertTrue(all(i.price is None and i.stock == 'unknown' for i in items))

    def test_search_category_buyback_and_article_urls_are_never_product_candidates(self):
        for u in self.urls:
            self.assertTrue(m.shopping_link(u), u)
        for u in ['https://jp.mercari.com/search?keyword=godzilla',
                  'https://auctions.yahoo.co.jp/closedsearch/closedsearch/godzilla/0',
                  'https://www.suruga-ya.jp/kaitori/kaitori_detail/602285980',
                  'https://www.ebay.com/sch/i.html?_nkw=godzilla',
                  'https://order.mandarake.co.jp/order/listPage/list?keyword=godzilla',
                  'https://www.medicomtoy.tv/blog?p=59541',
                  'https://godzilla.fandom.com/wiki/Godzilla',
                  'https://shop.example/blogs/news/godzilla']:
            self.assertFalse(m.shopping_link(u), u)
        self.assertIsNone(m.marketplace_for('https://jp.mercari.com.example.org/item/m1234'))

    def test_no_indexed_listings_does_not_claim_platform_has_no_stock(self):
        client = SearchClient()
        m.collect_search(client, self.config)
        self.assertTrue(all(p['status'] == 'no_indexed_products' for p in client.search_state['platforms']))
        self.assertTrue(all(p['available_products'] == 0 and p['products_checked'] == 0
                            for p in client.search_state['platforms']))

    def test_key_failure_keeps_unattempted_platforms_visible(self):
        client = SearchClient(failure='HTTP 401')
        m.collect_search(client, self.config)
        self.assertEqual([p['status'] for p in client.search_state['platforms']],
                         ['search_failed'] + ['not_checked'] * (len(m.MARKETPLACES)-1))

    def test_fair_rotation_prevents_one_site_from_using_every_detail_slot(self):
        found = {f'https://jp.mercari.com/item/m{n}': 'Marmit Godzilla sofubi' for n in range(10)}
        found[self.urls[-1]] = 'Marmit Godzilla sofubi Millennium'
        first_two = m.fair_candidates(found, self.config)[:2]
        self.assertEqual({m.marketplace_for(u)['id'] for u, _ in first_two}, {'mercari', 'ebay'})

    def test_platform_coverage_survives_into_the_published_report(self):
        self.config['sources'] = []
        client = SearchClient()
        conn = m.db_open(':memory:')
        self.addCleanup(conn.close)
        result = m.run(self.config, client, conn, dry_run=True)
        indexed=[p for p in result['coverage'] if p.get('kind')=='indexed_search']
        self.assertEqual(len(indexed), len(m.MARKETPLACES))
        self.assertEqual([p['source'] for p in indexed], [p['name'] for p in m.MARKETPLACES])
        self.assertEqual(result['coverage'][0]['kind'],'official_api')


class NativeSearchTests(unittest.TestCase):
    def test_paypay_search_reads_primary_results_and_preserves_filters_when_paginating(self):
        from native_marketplaces import parse_native
        url='https://paypayfleamarket.yahoo.co.jp/search/ゴジラ%20Passion%20Tank?page=1'
        data={'props':{'initialState':{'searchState':{'search':{'result':{
            'totalResultsAvailable':2,'offset':0,'items':[
                {'id':'z691578592','title':'Passion Tank ゴジラ 1964 ソフビ',
                 'price':55000,'itemStatus':'OPEN','thumbnailImageUrl':'https://img.example/item.jpg'}]}}}}}}
        html='<script id="__NEXT_DATA__" type="application/json">'+json.dumps(data)+'</script>'
        rows,next_url,total=parse_native('paypay',html,url)
        self.assertEqual(rows[0]['url'],'https://paypayfleamarket.yahoo.co.jp/item/z691578592')
        self.assertEqual(rows[0].get('stock','unknown'),'unknown')
        self.assertTrue(next_url.endswith('?page=2'))
        self.assertEqual(total,2)

    def test_mandarake_home_redirect_is_a_source_failure_not_a_search_page(self):
        client=m.HTTP(delay=0)
        url='https://order.mandarake.co.jp/order/listPage/list?keyword=momoco&lang=en'
        response=m.ur.HTTPError(url,302,'Found',{'Location':'https://www.mandarake.co.jp/'},None)
        with patch.object(m,'public_url'), patch.object(client,'check_robots'), patch.object(client.opener,'open',side_effect=response) as read:
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError,'redirected to the storefront home'):
                    client.page(url)
            self.assertEqual(read.call_count,1)

    def test_mandarake_robots_redirect_does_not_mark_the_store_as_inaccessible(self):
        from email.message import Message
        client = m.HTTP(delay=0)
        class Response:
            headers = Message()
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, *args): return b'<html><title>Mandarake</title></html>'
        robots = 'https://order.mandarake.co.jp/robots.txt'
        redirect = m.ur.HTTPError(robots, 302, 'Found', {'Location':'https://www.mandarake.co.jp/'}, None)
        www_missing = m.ur.HTTPError('https://www.mandarake.co.jp/robots.txt', 404, 'Not found', {}, None)
        with patch.object(m, 'public_url'), patch.object(client.opener, 'open', side_effect=[redirect, www_missing, Response()]):
            client.check_robots('https://order.mandarake.co.jp/order/listPage/list?keyword=godzilla')
        self.assertNotIn('order.mandarake.co.jp', client.source_failures)

    def test_mandarake_saved_watch_does_not_resurrect_sold_stock_or_replace_current_rows(self):
        from cloud_run import active_inventory
        config = dict(CONFIG, native_search={'mandarake_watch': [{
            'url': 'https://order.mandarake.co.jp/order/detailPage/item?itemCode=1234567890&lang=en',
            'title': 'Marmit Godzilla sofubi fixture', 'price': '60000',
            'observed_at': '2000-01-01'}]})
        old = next(m.mandarake_watch_seeds(config,[],[]))
        self.assertEqual((old.stock, old.price_type, old.checked_at),('unknown','last_seen',''))
        self.assertEqual(list(m.mandarake_watch_seeds(config,[old],[])),[])
        conn=m.db_open(':memory:'); self.addCleanup(conn.close)
        sold=m.replace(old,stock='out_of_stock',price='55000',price_type='asking')
        info={'budget':'unknown'}
        m.observe(conn,sold,info,CONFIG,baseline=True)
        history=[json.loads(row['data']) for row in conn.execute('SELECT data FROM inventory')]
        fallback=next(m.mandarake_watch_seeds(config,[],history))
        self.assertEqual(fallback.price,'55000')
        m.observe(conn,fallback,info,CONFIG,baseline=True)
        self.assertEqual(list(active_inventory(conn, CONFIG, started_at=m.dt.datetime.now(m.UTC).isoformat(), include_xianyu=False)),[])

    def test_mandarake_merges_title_and_photo_and_scopes_price_and_stock_to_each_card(self):
        url = 'https://order.mandarake.co.jp/order/listPage/list?keyword=godzilla&soldOut=1&lang=en'
        markup = '''
          <div class="block" data-itemidx="1353301676">
            <p class="stock">Store Front Item</p>
            <div class="pic"><a href="/order/detailPage/item?itemCode=1353301676&amp;ref=list">
              <img src="https://img.mandarake.co.jp/shopimg/00/02/431/145/s_0002431145_1.jpg"></a></div>
            <div class="title"><p><a href="/order/detailPage/item?itemCode=1353301676&amp;lang=en">
              Momoco Studio Gallery of Hakaba Space Godzilla</a></p></div>
            <div class="addcart"><a class="addbasket" data-index="1353301676">Cart</a></div>
            <div class="price"><p>60,000 yen</p></div>
          </div>
          <div class="block" data-itemidx="1352598896">
            <div class="title"><a href="/order/detailPage/item?itemCode=1352598896">Marmit Godzilla 2016</a></div>
            <div class="soldout"><p>Sold Out</p></div><div class="price"><p>15,000円</p></div>
          </div>
          <a href="/order/listPage/list?page=2&amp;keyword=godzilla&amp;lang=en">Unfiltered results</a>
          <a href="/order/listPage/list?page=3&amp;keyword=godzilla&amp;soldOut=1&amp;lang=en">3</a>
          <a href="/order/listPage/list?page=2&amp;keyword=godzilla&amp;soldOut=1&amp;lang=en">Next page</a>
        '''
        rows, next_url, _ = parse_native('mandarake', markup, url)
        self.assertEqual([(i['price'], i['stock']) for i in rows],
                         [('60,000','unknown'), ('15,000','out_of_stock')])
        self.assertTrue(rows[0]['image'].endswith('/s_0002431145_1.jpg'))
        self.assertEqual(rows[0]['title'], 'Momoco Studio Gallery of Hakaba Space Godzilla')
        self.assertEqual(rows[0]['url'], m.canonical(rows[0]['url']+'&ref=list&keyword=momoco'))
        self.assertTrue(m.relevant(m.Item(rows[0]['title'],rows[0]['url'],'Mandarake'),CONFIG))
        self.assertIn('page=2&keyword=godzilla&soldOut=1', next_url)

    def test_mandarake_native_coverage_and_stock_survive_blocked_indexed_detail(self):
        config=copy.deepcopy(CONFIG); config['brands']=config['brands'][:1]
        config['native_search']['max_pages_per_platform']=1
        config['web_search']['max_queries']=1
        listing = '''<div class="block" data-itemidx="1352598896">
            <div class="title"><a href="/order/detailPage/item?itemCode=1352598896">Marmit Godzilla 2016</a></div>
            <a class="addbasket" data-index="1352598896" href="javascript:void(0)">Cart</a>
            <div class="price">15,000 yen</div></div>'''
        class Client(SearchClient):
            def page(self,url):
                if url.startswith('https://order.mandarake.co.jp/order/listPage/list?'):
                    assert 'soldOut=1' in url and 'lang=en' in url
                    return listing
                return super().page(url)
        client=Client([{'title':'Marmit Godzilla 2016','url':
                        'https://order.mandarake.co.jp/order/detailPage/item?itemCode=1352598896&ref=list'}])
        rows, coverage, _=m.collect_native_marketplaces(client,config)
        source=next(c for c in coverage if c['platform']=='mandarake')
        self.assertEqual((source['pages_read'], source['discovered_links']), (1,1))
        self.assertFalse(client.calls)
        with patch.dict('os.environ',{'TAVILY_API_KEY':'offline-fixture'}):
            rows,_=m.collect_search(client,config,initial_items=rows)
        self.assertEqual(len(rows),1)
        self.assertEqual((rows[0].price,rows[0].stock,rows[0].price_type),('15000','in_stock','catalogue'))
        self.assertTrue(rows[0].checked_at)

    def test_new_makers_are_searched_and_lestang_name_order_is_recognised(self):
        class Client:
            def __init__(self):
                self.urls=[]
            def page(self,url):
                self.urls.append(url)
                return '<html></html>'
        client=Client()
        m.collect_native_marketplaces(client,CONFIG)
        self.assertTrue(any('keyword=momoco&soldOut=1' in url for url in client.urls))
        self.assertTrue(any('LESTANG+NICOLAS' in url for url in client.urls if 'mandarake.co.jp' in url))
        for brand in ('LESTANG NICOLAS', 'Nicolas Lestang', 'ニコラ・レスタン'):
            self.assertTrue(m.relevant(m.Item(brand+' Burning Godzilla',
                            'https://example.com/product/a','test'),CONFIG))

    def test_ichibanboshi_stays_inside_the_query_budget_and_filters_by_character(self):
        plan = m.search_plan(CONFIG)
        self.assertIn('ゴジラ 一番星', [query['query'] for query in plan])
        for brand in ('一番星玩具', 'Ichibanboshi', 'Ichiban Boshi', '1ban-boshi'):
            self.assertTrue(m.relevant(m.Item(brand+' ゴジラ 1971 ソフビ',
                            'https://example.com/product/a','test'),CONFIG))
        self.assertFalse(m.relevant(m.Item('一番星 ヘドラ ソフビ',
                         'https://example.com/product/b','test'),CONFIG))

    def test_deferred_native_listing_keeps_the_original_stock_timestamp(self):
        config=copy.deepcopy(CONFIG);config['web_search']['max_queries']=1;config['web_search']['max_checks']=0
        conn=m.db_open(':memory:');self.addCleanup(conn.close)
        old=m.Item('Marmit Godzilla','https://jp.mercari.com/item/m123','Mercari',stock='in_stock',checked_at='2026-10-20T00:00:00Z')
        m.observe(conn,old,{'budget':'unknown'},config,baseline=True)
        seed=m.Item(old.title,old.url,old.source,price='100',currency='JPY',price_type='catalogue')
        with patch.dict('os.environ',{'TAVILY_API_KEY':'offline-fixture'}):
            rows,_=m.collect_search(SearchClient(),config,usage_conn=conn,initial_items=[seed])
        self.assertEqual(rows[0].checked_at,old.checked_at)
        self.assertEqual(rows[0].price,'100')

    def test_native_lazy_image_skips_data_placeholder_and_keeps_actual_srcset(self):
        prefix = '<a href="/shops/product/shop123"><img alt="Marmit Godzilla" '
        for attrs in ['src="data:image/gif;base64,AAA" data-src="https://cdn.example/real.jpg"',
                      'src="https://cdn.example/placeholder.gif" srcset="https://cdn.example/small.jpg 200w, https://cdn.example/real.jpg 600w"',
                      'src="" data-lazy-src="//cdn.example/real.jpg"']:
            rows,_,_ = parse_native('mercari',prefix+attrs+'></a>','https://jp.mercari.com/search?keyword=godzilla')
            self.assertEqual(rows[0]['image'],'https://cdn.example/real.jpg')

    def test_lazy_photo_is_taken_from_the_matching_server_render_data_only(self):
        page=('<a href="/item/m123"><img alt="Marmit Godzilla">¥100</a>'
              '<script>"https://static.mercdn.net/thumb/item/webp/m123_1.jpg?123"</script>')
        rows,_,_=parse_native('mercari',page,'https://jp.mercari.com/search?keyword=godzilla')
        self.assertIn('m123_1.jpg',rows[0]['image'])
        rows,_,_=parse_native('mercari',page.replace('m123_1.jpg','m999_1.jpg'),'https://jp.mercari.com/search?keyword=godzilla')
        self.assertEqual(rows[0]['image'],'')
    def test_yahoo_public_render_state_and_pagination_are_parsed_without_private_api(self):
        data={'props':{'pageProps':{'initialState':{'search':{'items':{'listing':{
            'items':[{'auctionId':'a123','title':'Marmit Godzilla','price':20000,'imageUrl':'https://img.example/a.jpg'}],
            'totalResultsAvailable':2}}}}}}}
        page='<script id="__NEXT_DATA__" type="application/json">'+json.dumps(data)+'</script>'
        rows,next_url,total=parse_native('yahoo',page,'https://auctions.yahoo.co.jp/search/search/test/0/')
        self.assertEqual(rows[0]['url'],'https://auctions.yahoo.co.jp/jp/auction/a123')
        self.assertEqual(total,2)
        self.assertIn('b=2',next_url)
        self.assertNotIn('stock',rows[0])

    def test_mercari_retains_listing_photo_price_and_only_same_query_next_page(self):
        page=('<a href="/item/m123"><img alt="Marmit Godzillaのサムネイル" src="https://cdn.example/a.jpg">¥ 20,000</a>'
              '<a href="/search?keyword=godzilla&amp;page_token=v1%3A1">次へ</a>')
        rows,next_url,_=parse_native('mercari',page,'https://jp.mercari.com/search?keyword=godzilla')
        self.assertEqual(rows[0]['title'],'Marmit Godzilla')
        self.assertEqual(rows[0]['price'],'20,000')
        self.assertEqual(rows[0]['image'],'https://cdn.example/a.jpg')
        self.assertIn('page_token=',next_url)
        self.assertIsNone(parse_native('mercari',page,'https://jp.mercari.com/search?keyword=m1')[1])

    def test_native_listing_does_not_claim_stock_or_consume_search_api_credits(self):
        config=copy.deepcopy(CONFIG);config['brands']=config['brands'][:1]
        config['native_search']={'enabled':True,'max_pages_per_platform':1}
        class Client:
            def page(self,url):
                return '<a href="/item/m123"><img alt="Marmit Godzilla" src="https://cdn.example/a.jpg">¥20,000</a>' if 'mercari' in url else '<html></html>'
            def api(self,*args): raise AssertionError('Native discovery must not use a search API')
        rows,coverage,_=m.collect_native_marketplaces(Client(),config)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0].price,'20000')
        self.assertEqual(rows[0].stock,'unknown')
        self.assertEqual(rows[0].price_type,'catalogue')
        self.assertEqual(coverage[1]['pages_read'],1)

    def test_native_seed_survives_a_blocked_detail_and_no_search_results(self):
        config=copy.deepcopy(CONFIG);config['web_search']['max_queries']=1
        seed=m.Item('Marmit Godzilla','https://jp.mercari.com/item/m123','Mercari',
                    price='20000',currency='JPY',image='https://cdn.example/a.jpg',price_type='catalogue')
        with patch.dict('os.environ',{'TAVILY_API_KEY':'offline-fixture'}):
            rows,_=m.collect_search(SearchClient(),config,initial_items=[seed])
        self.assertEqual(rows[0].image,seed.image)
        self.assertEqual(rows[0].price_type,'catalogue')
        self.assertEqual(rows[0].stock,'unknown')



class NativeCompletionTests(unittest.TestCase):
    def test_yahoo_shrinking_total_exhausts_only_a_valid_empty_listing(self):
        from native_marketplaces import native_result_state
        data={'props':{'pageProps':{'initialState':{'search':{'items':{'listing':{
            'items':[],'totalResultsAvailable':988}}}}}}}
        body='<script id="__NEXT_DATA__" type="application/json">'+json.dumps(data)+'</script>'
        url='https://auctions.yahoo.co.jp/search/search/test/0/?b=1081'
        self.assertEqual(native_result_state('yahoo',body,[],988,url),'exhausted')
        self.assertEqual(native_result_state('yahoo',body,[],988,url.replace('1081','901')),'unrecognized')
        self.assertEqual(native_result_state('yahoo','<h1>Unexpected template</h1>',[],988,url),'unrecognized')

    def test_mercari_next_cannot_change_filters_or_repeat_current_page(self):
        current='https://jp.mercari.com/search?keyword=godzilla&status=on_sale&page_token=v1%3A1'
        for target in [current,current.replace('on_sale','sold_out'),current.replace('v1%3A1','v1%3A2').replace('https:','http:')]:
            body='<a href="'+target+'">次へ</a>'
            self.assertIsNone(parse_native('mercari',body,current)[1])
        target=current.replace('v1%3A1','v1%3A2')
        self.assertEqual(parse_native('mercari','<a href="'+target+'">次へ</a>',current)[1],target)

    def test_transient_unrecognized_native_response_is_refetched_before_marking_failure(self):
        config=copy.deepcopy(CONFIG);config['brands']=config['brands'][:1]
        class Client:
            refreshed=[]
            def page(self,url): return '<h1>Loading</h1>'
            def refresh_page(self,url):
                self.refreshed.append(url)
                return '<a href="/item/m123"><img alt="Marmit Godzilla"></a>' if 'mercari' in url else '<h1>検索結果 0 件</h1>'
        client=Client();items,coverage,_=m.collect_native_marketplaces(client,config)
        source=next(c for c in coverage if c['platform']=='mercari')
        self.assertEqual(source['page_retries'],1)
        self.assertEqual(source['status'],'searched')
        self.assertEqual(len(items),1)

    def test_real_zero_results_are_distinct_from_an_unrecognized_template(self):
        from native_marketplaces import native_result_state
        url='https://order.mandarake.co.jp/order/listPage/list?keyword=godzilla&lang=en'
        empty='<h1>Search result: 0 items</h1>'
        records,_,total=parse_native('mandarake',empty,url)
        self.assertEqual(native_result_state('mandarake',empty,records,total),'empty')
        broken='<h1>New template</h1><script>Search result: 0 items</script>'
        records,_,total=parse_native('mandarake',broken,url)
        self.assertEqual(native_result_state('mandarake',broken,records,total),'unrecognized')


class YahooRewrittenSearchTests(unittest.TestCase):
    def test_yahoo_explicit_vector_rewrite_is_not_paged_as_a_thousand_exact_results(self):
        from native_marketplaces import native_result_state
        listing={'items':[{'auctionId':'a123','title':'TOYO vehicle tyres','price':100}],
                 'totalResultsAvailable':962,'metadata':{'limit':50,'isVectorSearch':True},
                 'rewriteQueryTypes':['VECTOR_SEARCH']}
        data={'props':{'pageProps':{'initialState':{'search':{'items':{'listing':listing}}}}}}
        body='<script id="__NEXT_DATA__" type="application/json">'+json.dumps(data)+'</script>'
        rows,nxt,total=parse_native('yahoo',body,'https://auctions.yahoo.co.jp/search/search/test/0/')
        self.assertEqual((rows,nxt,total),([],None,0))
        self.assertEqual(native_result_state('yahoo',body,rows,total),'rewritten')
        listing['metadata']['isVectorSearch']=False
        body='<script id="__NEXT_DATA__" type="application/json">'+json.dumps(data)+'</script>'
        rows,nxt,total=parse_native('yahoo',body,'https://auctions.yahoo.co.jp/search/search/test/0/')
        self.assertEqual(len(rows),1)
        self.assertIn('b=51',nxt)

    def test_vector_recommendations_after_zero_matches_are_not_crawled_as_exact_results(self):
        data={'props':{'initialState':{'searchState':{'search':{'result':{
            'items':[{'id':'z691578592','title':'Unrelated Godzilla','price':100}],
            'totalResultsAvailable':13267,'offset':0,
            'metadata':{'retriedWithVectorSearch':True}}}}}}}
        body='一致する商品が見つからなかったため、検索キーワードに近い商品を表示しています<script id="__NEXT_DATA__" type="application/json">'+json.dumps(data)+'</script>'
        rows,nxt,total=parse_native('paypay',body,'https://paypayfleamarket.yahoo.co.jp/search/TOFU?page=1')
        self.assertEqual((rows,nxt,total),([],None,0))
        # The same response without the no-exact-match notice must not discard results.
        rows,_,_=parse_native('paypay',body.replace('一致する商品が見つからなかったため',''), 'https://paypayfleamarket.yahoo.co.jp/search/TOFU?page=1')
        self.assertEqual(len(rows),1)

    def test_explicit_empty_404_does_not_mark_the_platform_failed(self):
        from upstream import UpstreamError
        class Client:
            def page(self,url):
                if 'paypayfleamarket' in url:raise UpstreamError(404,kind='empty_search')
                return '<p>Search result: 0 items</p>'
        config=copy.deepcopy(CONFIG);config['brands']=config['brands'][:1]
        _,coverage,_=m.collect_native_marketplaces(Client(),config)
        source=next(c for c in coverage if c['platform']=='paypay')
        self.assertEqual(source['status'],'no_products')
        self.assertEqual(source['empty_pages'],1)
        self.assertNotIn('pages_failed',source)

if __name__ == '__main__':
    unittest.main()
