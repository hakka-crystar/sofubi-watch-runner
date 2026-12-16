"""Offline tests. No accounts, notifications or network calls."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch
import monitor as m

CONFIG = json.loads(Path(__file__).with_name('config.json').read_text())


def page(stock='InStock', price='125.50', currency='USD'):
    return '<script type="application/ld+json">' + json.dumps({
        '@context': 'https://schema.org', '@type': 'Product',
        'name': 'Marmit Godzilla 1995 Sofubi', 'description': 'Japanese soft vinyl figure',
        'offers': {'@type': 'Offer', 'availability': 'https://schema.org/' + stock,
                   'price': price, 'priceCurrency': currency}
    }) + '</script>'


class MonitorTests(unittest.TestCase):
    def test_mandarake_primary_stock_and_price_ignore_other_condition_copies(self):
        url = 'https://order.mandarake.co.jp/order/detailPage/item?itemCode=1129595375&lang=en'
        body = '''<title>Marmit Godzilla 2016 | Mandarake</title>
          <table><tr><td>Price</td><td>25,000 yen</td></tr>
          <tr><td>Item Information</td><td><span>In Stock</span> Marmit Godzilla</td></tr></table>
          <h3>Different Condition Items</h3><div class="stock sold-out">Sold Out</div>
          <table><tr><td>Price</td><td>99,000 yen</td></tr></table>'''
        item = m.product_page('Mandarake', url, body)
        self.assertEqual((item.stock, item.price, item.currency), ('in_stock', '25000', 'JPY'))
        self.assertEqual(item.stock_evidence, 'Mandarake primary item information')
        unknown = body.replace('<span>In Stock</span>', '<span>Store Front Item</span>')
        self.assertEqual(m.product_page('Mandarake', url, unknown).stock, 'unknown')
        sold = body.replace('<span>In Stock</span>', '<span>Sold Out</span>')
        self.assertEqual(m.product_page('Mandarake', url, sold).stock, 'out_of_stock')

    def test_browser_reader_is_source_scoped_and_runs_only_after_robots(self):
        from browser_pages import supported
        self.assertTrue(supported('https://jp.mercari.com/item/m123'))
        self.assertTrue(supported('https://order.mandarake.co.jp/order/listPage/list?keyword=godzilla'))
        for url in ('https://jp.mercari.com.example.org/item/m123', 'https://jp.mercari.com/login',
                    'https://user:password@jp.mercari.com/item/m123', 'http://jp.mercari.com/item/m123'):
            self.assertFalse(supported(url), url)
        calls = []
        class Reader:
            def read(self, url, deadline, timeout):
                calls.append('browser')
                return '<h1>Marmit Godzilla</h1>'
            def close(self):
                calls.append('close')
        client = m.HTTP(browser=True); client.browser_reader = Reader()
        url = 'https://jp.mercari.com/item/m123'
        with patch.object(client, 'check_robots', side_effect=RuntimeError('robots.txt disallows this URL')):
            with self.assertRaisesRegex(RuntimeError, 'disallows'):
                client.page(url)
        self.assertEqual(calls, [])
        with patch.object(client, 'check_robots', side_effect=lambda _: calls.append('robots')):
            self.assertIn('Godzilla', client.page(url))
            client.page(url)
        client.close()
        self.assertEqual(calls, ['robots', 'browser', 'close'])

    def test_godzilla_subject_regressions_from_real_marketplace_titles(self):
        fixtures=json.loads(Path(__file__).with_name('godzilla-fixtures.json').read_text())
        for fixture in fixtures:
            self.assertEqual(m.classify_godzilla(fixture['title']),fixture['expected'],fixture['title'])

    def test_other_characters_with_godzilla_search_tags_are_not_relevant(self):
        for title in ['M1号 ヘドラ ソフビ ゴジラ','マーミット メカゴジラ ゴジラ',
                      'ENKA King Ghidorah Godzilla Sofubi','メディコム ポセイドン（検索:M1号 ゴジラ）']:
            self.assertFalse(m.relevant(m.Item(title,'https://example.com/item/a','test'),CONFIG),title)
        self.assertTrue(m.relevant(m.Item('M１号 モスゴジ','https://example.com/item/a','test'),CONFIG))

    def test_paypay_uses_exact_listing_status_despite_recommendations_or_stale_schema(self):
        url='https://paypayfleamarket.yahoo.co.jp/item/z691578592'
        record={'id':'z691578592','title':'Passion Tank ゴジラ 1964 ソフビ',
                'price':55000,'status':'SOLD'}
        data={'props':{'initialState':{'itemsState':{'items':{'item':record}},
                                      'recommendations':[{'id':'z714258836','status':'OPEN'}]}}}
        def markup():
            return page()+'<script id="__NEXT_DATA__" type="application/json">'+json.dumps(data)+'</script>'
        self.assertEqual(m.product_page('Yahoo!フリマ',url,markup()).stock,'out_of_stock')
        record['status']='OPEN'
        item=m.product_page('Yahoo!フリマ',url,markup())
        self.assertEqual((item.stock,item.price,item.currency),('in_stock','55000','JPY'))
        self.assertTrue(m.relevant(item,CONFIG))
        record['id']='z714258836'
        self.assertEqual(m.product_page('Yahoo!フリマ',url,markup()).stock,'unknown')

    def test_updated_makers_exclude_removed_manufacturer_but_keep_search_tags_on_target_brand(self):
        for title in ('PassionTank ゴジラ1964', 'Spiral Toy ゴジラ',
                      'Tofu ソフビ シン・ゴジラ', 'とうふ Godzilla',
                      '肩胛頭 KKS-002 ゴジラ1995', 'KATA Studio Godzilla 1989',
                      'Passion Tank ゴジラ 検 マルサン'):
            self.assertTrue(m.relevant(m.Item(title,'https://example.com/product/a','test'),CONFIG),title)
        self.assertFalse(m.relevant(m.Item('マルサン ゴジラ 検 Marmit',
                         'https://example.com/product/a','test'),CONFIG))
        self.assertFalse(any(b['name']=='丸三' for b in CONFIG['brands']))

    def test_failed_recheck_does_not_resurrect_a_known_sold_listing(self):
        conn=m.db_open(':memory:')
        self.addCleanup(conn.close)
        old=m.Item('Marmit Godzilla','https://example.com/product/a','test',stock='out_of_stock',checked_at='2026-10-31T00:00:00Z')
        info={'budget':'unknown','estimated_cny':None,'item_cny':None}
        m.observe(conn,old,info,CONFIG)
        m.observe(conn,m.Item(old.title,old.url,old.source),info,CONFIG)
        row=json.loads(conn.execute('SELECT data FROM inventory').fetchone()[0])
        self.assertEqual(row['stock'],'out_of_stock')
        self.assertEqual(row['checked_at'],old.checked_at)

    def test_visible_sold_out_overrides_stale_schema_but_related_items_do_not(self):
        sold = page() + '<div class="summary"><p class="stock out-of-stock">Sold out</p></div>'
        item = m.product_page('shop', 'https://example.com/product/a', sold)
        self.assertEqual(item.stock, 'out_of_stock')
        self.assertIn('sold-out', item.stock_evidence)
        related = page() + '<section class="related products"><p class="stock out-of-stock">Sold out</p></section>'
        self.assertEqual(m.product_page('shop', 'https://example.com/product/a', related).stock, 'in_stock')

    def test_ended_auction_is_sold_out_even_when_old_price_remains(self):
        item = m.product_page('日拍', 'https://auctions.yahoo.co.jp/jp/auction/a123',
                              page() + '<p>このオークションは終了しています</p>')
        self.assertEqual(item.stock, 'out_of_stock')
        self.assertEqual(item.price_type, 'auction_ended')
        self.assertEqual(item.price, '125.50')

    def test_scripts_and_translations_are_not_live_stock_signals(self):
        content = '<script>const translation = "売り切れました";</script><p>Godzilla</p>'
        item = m.product_page('Mercari','https://jp.mercari.com/item/m123',content)
        self.assertEqual(item.stock,'unknown')

    def test_secure_photo_fallback_survives_insecure_primary_url(self):
        content = ('<meta property="og:image" content="http://cdn.example/photo.jpg">'
                   '<meta property="og:image:secure_url" content="https://cdn.example/photo.jpg">')
        item = m.product_page('shop','https://example.com/product/a',content)
        self.assertEqual(item.image,'https://cdn.example/photo.jpg')
        content = ('<meta property="og:image" content="data:image/png;base64,abc">'
                   '<meta name="twitter:image:src" content="/real.jpg">')
        self.assertEqual(m.product_page('shop','https://example.com/product/a',content).image,'https://example.com/real.jpg')

    def test_invalid_first_schema_photo_does_not_hide_valid_later_photo(self):
        data = {'@type':'Product','name':'Marmit Godzilla',
                'image':['http://cdn.example/no.jpg',{'contentUrl':'https://cdn.example/real.jpg?x=1&y=2'}]}
        item = m.product_page('shop','https://example.com/product/a',
            '<script type="application/ld+json">'+json.dumps(data)+'</script>')
        self.assertEqual(item.image,'https://cdn.example/real.jpg?x=1&y=2')
        self.assertEqual(m.safe_image_url('https://example.com/a','javascript:alert(1)','https://user:pass@example.com/x','https://cdn.example:8443/a.jpg'),'')

    def test_open_graph_photo_and_product_price_survive_missing_jsonld(self):
        content = ('<meta property="og:title" content="Marmit Godzilla">'
                   '<meta property="og:image" content="//cdn.example/a.jpg">'
                   '<meta property="product:price:amount" content="18000">'
                   '<meta property="product:price:currency" content="JPY">')
        item = m.product_page('shop','https://example.com/product/a',content)
        self.assertEqual(item.title, 'Marmit Godzilla')
        self.assertEqual(item.image, 'https://cdn.example/a.jpg')
        self.assertEqual(item.price, '18000')
        self.assertEqual(item.stock, 'unknown')

    def test_unmatched_related_product_schemas_cannot_supply_the_main_stock(self):
        content = '<script type="application/ld+json">'+json.dumps([
            {'@type':'Product','url':'https://example.com/product/b','name':'B','offers':{'availability':'https://schema.org/InStock'}},
            {'@type':'Product','url':'https://example.com/product/c','name':'C','offers':{'availability':'https://schema.org/InStock'}}])+ '</script>'
        self.assertEqual(m.product_page('shop','https://example.com/product/a',content).stock,'unknown')

    def test_queries_are_combinations_not_all_brands_at_once(self):
        q = m.generated_queries(CONFIG)
        self.assertIn('ゴジラ ソフビ マーミット', q)
        self.assertIn('Godzilla sofubi Sarujirushi', q)
        self.assertIn('哥斯拉 sofubi M1号', q)
        self.assertFalse(any('マーミット M1号 サルジルシ' in x for x in q))

    def test_filter_broadens_models_but_excludes_owned_and_frogtree(self):
        # Ownership is a private runtime setting, so the fixture is explicit.
        config = dict(CONFIG, owned_regex=r'(?:サルジルシ).*1964.*12期')
        item = m.Item('Marmit Godzilla 1989 Sofubi', 'https://example.com/a', 'test')
        self.assertTrue(m.relevant(item, config))
        self.assertFalse(m.relevant(m.replace(item, title='Frog Tree Godzilla sofubi 検 Marmit'), config))
        self.assertFalse(m.relevant(m.replace(item, title='サルジルシ ゴジラ1964 12期 ソフビ'), config))
        self.assertTrue(m.relevant(m.replace(item, title='サルジルシ ゴジラ1964 8期 ソフビ'), config))
        self.assertFalse(m.relevant(m.replace(item, title='Marmit Godzilla ソフビキット'), config))

    def test_structured_stock_distinguishes_available_soldout_preorder(self):
        for input_, expected in [('InStock', 'in_stock'), ('OutOfStock', 'out_of_stock'), ('PreOrder', 'preorder')]:
            item = m.product_page('test', 'https://example.com/a', page(input_))
            self.assertEqual(item.stock, expected)
            self.assertEqual(item.price, '125.50')
            self.assertEqual(item.currency, 'USD')
        self.assertEqual(m.product_page('test', 'https://example.com/a', '<title>in stock!!</title>').stock, 'unknown')

    def test_soldout_cheapest_variant_is_not_the_available_price(self):
        data = {'@type': 'Product', 'name': 'Godzilla', 'offers': [
            {'availability': 'https://schema.org/OutOfStock', 'price': '100', 'priceCurrency': 'USD'},
            {'availability': 'https://schema.org/InStock', 'price': '250', 'priceCurrency': 'USD'}]}
        item = m.product_page('x','https://example.com/a','<script type="application/ld+json">'+json.dumps(data)+'</script>')
        self.assertEqual(item.price, '250'); self.assertEqual(item.stock, 'in_stock')

    def test_shopify_jpy_uses_correct_scale_and_active_currency(self):
        item = m.shopify_product('shop', 'https://example.com/products/a',
             'Shopify.currency = {"active":"JPY","rate":"1.0"};',
             {'title':'Marmit Godzilla', 'variants':[{'available':True,'price':5750000}]})
        self.assertEqual(item.price,'57500'); self.assertEqual(item.currency,'JPY')
        self.assertEqual(item.stock,'in_stock')

    def test_price_is_minor_unit_independent_and_fx_keeps_fee_reserve(self):
        item = m.Item('Godzilla', 'https://example.com/a','test', '45000','JPY','in_stock')
        info = m.price_info(item, {'date':'2026-10-28','rates':{'JPY':25}}, CONFIG)
        self.assertEqual(info['item_cny'], 1800)
        self.assertEqual(info['estimated_cny'],2100)
        self.assertEqual(info['budget'],'within_estimate')
        self.assertEqual(m.price_info(m.replace(item,currency='???'),{},CONFIG)['budget'],'unknown')
        self.assertIsNone(m.amount('199,50'))

    def test_robots_longest_match_wildcards_specific_agent(self):
        rules = 'User-agent: *\nAllow: /\nDisallow: /private*\nAllow: /private/public\n'
        self.assertFalse(m.robots_allows(rules,'https://example.com/private/x'))
        self.assertTrue(m.robots_allows(rules,'https://example.com/private/public/x'))
        self.assertFalse(m.robots_allows('User-agent: SofubiWatch\nDisallow: /\nUser-agent: *\nAllow: /', 'https://example.com/a'))

    def test_canonical_tracker_dedup_and_ssrf_guard(self):
        self.assertEqual(m.canonical('https://example.com/products/a?_pos=1&utm_source=x#z'),'https://example.com/products/a')
        self.assertEqual(m.canonical('https://www.ebay.co.uk/itm/123456789012'),'https://www.ebay.com/itm/123456789012')
        with self.assertRaises(ValueError): m.canonical('http://example.com/a')
        with patch.dict('os.environ',{'HTTPS_PROXY':'','https_proxy':''}), patch('socket.getaddrinfo',return_value=[(2,1,6,'',('127.0.0.1',443))]):
            with self.assertRaises(ValueError): m.public_url('https://example.com/a')

    def test_new_restock_price_drop_and_budget_crossing(self):
        conn = m.db_open(':memory:')
        item = m.Item('Marmit Godzilla 1995 Sofubi','https://example.com/a','test','100','USD','in_stock')
        within = {'budget':'within_estimate','estimated_cny':1000,'item_cny':700,'fx_date':'2026-10-28'}
        m.observe(conn,item,within,CONFIG)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM pending').fetchone()[0],1)
        conn.execute('DELETE FROM pending')
        m.observe(conn,item,within,CONFIG)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM pending').fetchone()[0],0)
        m.observe(conn,m.replace(item,stock='out_of_stock'),within,CONFIG)
        m.observe(conn,item,within,CONFIG)
        self.assertEqual(conn.execute('SELECT reason FROM pending').fetchone()[0],'重新确认有货')
        conn.execute('DELETE FROM pending')
        m.observe(conn,m.replace(item,price='90'),within,CONFIG)
        self.assertEqual(conn.execute('SELECT reason FROM pending').fetchone()[0],'价格下降')
        conn.execute('DELETE FROM pending')
        m.observe(conn,item,{**within,'budget':'above_estimate'},CONFIG)
        m.observe(conn,item,within,CONFIG)
        self.assertEqual(conn.execute('SELECT reason FROM pending').fetchone()[0],'进入预算估算范围')

    def test_out_of_stock_cancels_unsent_available_notification(self):
        conn=m.db_open(':memory:'); item=m.Item('Marmit Godzilla Sofubi','https://example.com/a','test',stock='in_stock')
        info={'budget':'unknown'}
        m.observe(conn,item,info,CONFIG)
        m.observe(conn,m.replace(item,stock='out_of_stock'),info,CONFIG)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM pending').fetchone()[0],0)

    def test_price_changes_track_both_directions_without_the_old_drop_threshold(self):
        conn = m.db_open(':memory:')
        item = m.Item('Marmit Godzilla Sofubi','https://example.com/change','test','100','USD','in_stock')
        info = {'budget':'within_estimate'}
        m.observe(conn,item,info,CONFIG,baseline=True)
        # Even a deliberately high legacy threshold must not hide small real changes.
        cfg = {**CONFIG, 'price_drop_percent':99}
        for price, expected in [('99.99','价格下降'), ('100.01','价格上涨'), ('100.010',None)]:
            conn.execute('DELETE FROM pending')
            self.assertEqual(m.observe(conn,m.replace(item,price=price),info,cfg),expected)
            row = conn.execute('SELECT reason FROM pending').fetchone()
            self.assertEqual(row[0] if row else None,expected)
        m.observe(conn,m.replace(item,price='200'),{'budget':'above_estimate'},cfg,baseline=True)
        self.assertEqual(m.observe(conn,item,info,cfg),'价格下降')
        conn.close()

    def test_price_changes_do_not_compare_different_currencies_or_unverified_prices(self):
        info = {'budget':'within_estimate'}
        for previous in [
                m.Item('Marmit Godzilla Sofubi','https://example.com/change','test','100','JPY','in_stock'),
                m.Item('Marmit Godzilla Sofubi','https://example.com/change','test','100','USD','in_stock',price_type='last_seen')]:
            conn = m.db_open(':memory:')
            m.observe(conn,previous,info,CONFIG,baseline=True)
            current = m.replace(previous,price='101',currency='USD',price_type='asking')
            self.assertIsNone(m.observe(conn,current,info,CONFIG))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM pending').fetchone()[0],0)
            conn.close()

    def test_feishu_signature_matches_documented_fixture(self):
        p = m.feishu_payload('Sofubi',[[{'tag':'text','text':'test'}]],'fixture',1700000000)
        import hmac,hashlib,base64
        expected=base64.b64encode(hmac.new(b'1700000000\nfixture',b'',hashlib.sha256).digest()).decode()
        self.assertEqual(p['sign'],expected)

    def test_pending_survives_push_failure(self):
        config={**CONFIG,'sources':[], 'web_search':{'enabled':False}}
        conn=m.db_open(':memory:')
        item=m.Item('Marmit Godzilla Sofubi','https://example.com/a','test',stock='in_stock')
        class Client:
            def api(self,*a): raise RuntimeError('offline')
        with patch.object(m,'collect_search',return_value=([item],[])), patch.object(m,'send_feishu',side_effect=RuntimeError('test failure')):
            with self.assertRaises(RuntimeError): m.run(config,Client(),conn)
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM pending').fetchone()[0],1)
        with patch.object(m,'collect_search',return_value=([item],[])), patch.object(m,'send_feishu') as sent:
            m.run(config,Client(),conn); sent.assert_called_once()
        self.assertEqual(conn.execute('SELECT COUNT(*) FROM pending').fetchone()[0],0)

    def test_catalog_link_scope(self):
        links=m.catalog_links('<a href="/products/a?utm_source=x">Marmit Godzilla</a><a href="https://evil.test/products/b">b</a>',
                              'https://example.com/collection',['/products/'])
        self.assertEqual(list(links),['https://example.com/products/a'])




class ProductGalleryTests(unittest.TestCase):
    def test_gallery_keeps_main_product_photos_and_excludes_related_items(self):
        content = ('<title>Marmit Godzilla 1995</title><meta property="og:image" content="https://cdn.example/front.jpg">'
                   '<div class="product-gallery"><img data-src="/side.jpg"><img srcset="/back-small.jpg 200w, /back.jpg 900w"></div>'
                   '<section class="related products"><div class="product-gallery"><img src="/wrong.jpg"></div></section>'
                   '<a href="/products/another"><img itemprop="image" src="/wrong-too.jpg"></a>')
        item=m.product_page('test','https://example.com/products/godzilla',content)
        self.assertIn('https://example.com/side.jpg',item.images)
        self.assertIn('https://example.com/back.jpg',item.images)
        self.assertFalse(any('wrong' in u for u in item.images))
        self.assertEqual(item.image,item.images[0])

    def test_mercari_hydration_photos_require_exact_listing_identity(self):
        from product_images import extract_images
        content='<script>"https://static.mercdn.net/item/detail/orig/photos/m123_2.jpg";"https://static.mercdn.net/item/detail/orig/photos/m999_1.jpg"</script>'
        self.assertEqual(extract_images('https://jp.mercari.com/item/m123',content),['https://static.mercdn.net/item/detail/orig/photos/m123_2.jpg'])

    def test_shopify_gallery_survives_failed_later_read_without_refreshing_stock(self):
        item=m.shopify_product('shop','https://example.com/products/godzilla','',{
            'title':'Marmit Godzilla','featured_image':'//cdn.example/front.jpg',
            'images':['//cdn.example/front.jpg','//cdn.example/back.jpg']})
        self.assertEqual(len(item.images),2)
        conn=m.db_open(':memory:');self.addCleanup(conn.close)
        info={'budget':'unknown','item_cny':None,'estimated_cny':None}
        m.observe(conn,item,info,CONFIG,baseline=True)
        m.observe(conn,m.Item(item.title,item.url,item.source),info,CONFIG,baseline=True)
        row=json.loads(conn.execute('select data from inventory').fetchone()[0])
        self.assertEqual(row['images'],item.images)
        self.assertEqual(row['image_checked_at'],item.image_checked_at)
        self.assertEqual(row['checked_at'],item.checked_at)
        self.assertEqual(row['stock'],'unknown')

    def test_invalid_photos_are_excluded_without_truncating_gallery(self):
        from product_images import merge_images
        candidates=['/database/images/no_photo.jpg','http://bad.example/a.jpg']+[f'/real/{i}.jpg' for i in range(40)]
        photos=merge_images('https://example.com/a',candidates)
        self.assertEqual(len(photos),40)
        self.assertTrue(all('/real/' in u for u in photos))

    def test_photo_only_pass_never_updates_stock_price_or_reads_unknown_hosts(self):
        rows=[m.Item('Marmit Godzilla','https://jp.mercari.com/item/m123','Mercari',price='100',currency='JPY',stock='in_stock',checked_at='2026-01-01T00:00:00Z'),
              m.Item('Marmit Godzilla','https://unconfirmed.example/item/a','other')]
        class Client:
            def page(self,url):
                self.called=url
                return '<meta property="og:image" content="https://cdn.example/a.jpg">'
        client=Client();result=m.enrich_photos(client,rows)
        self.assertEqual(result['attempted'],1)
        self.assertEqual(rows[0].checked_at,'2026-01-01T00:00:00Z')
        self.assertEqual(rows[0].stock,'in_stock')
        self.assertEqual(rows[0].price,'100')
        self.assertEqual(rows[0].images,['https://cdn.example/a.jpg'])
        self.assertEqual(rows[1].images,[])

    def test_native_photo_query_is_preserved_and_legacy_artifact_is_narrowly_repaired(self):
        from native_marketplaces import safe_image_url
        url='https://jp.mercari.com/item/m123'
        photo='https://static.mercdn.net/item/detail/orig/photos/m123_1.jpg?1789912666'
        self.assertEqual(safe_image_url(url,photo),photo)
        self.assertEqual(safe_image_url(url,photo+'='),photo)
        signed=photo.split('?')[0]+'?signature=abc='
        self.assertEqual(safe_image_url(url,signed),signed)
        self.assertEqual(safe_image_url(url,photo.replace('m123_1','m456_1')+'='),photo.replace('m123_1','m456_1')+'=')

    def test_existing_thumbnail_is_enriched_and_attempt_does_not_change_price_or_stock(self):
        photo='https://static.mercdn.net/thumb/item/webp/m123_1.jpg?1789912666'
        item=m.Item('Marmit Godzilla','https://jp.mercari.com/item/m123','Mercari',image=photo,price='123',currency='JPY',checked_at='old')
        class Client:
            def page(self,url):
                return '<script type="application/ld+json">'+json.dumps({'@type':'Product','url':url,'image':['https://static.mercdn.net/item/detail/orig/photos/m123_1.jpg?1789912666','https://static.mercdn.net/item/detail/orig/photos/m123_2.jpg?1789912666']})+'</script>'
        rows=[item];result=m.enrich_photos(Client(),rows)
        self.assertEqual(result['expanded'],1)
        self.assertEqual(len(rows[0].images),3)
        self.assertEqual((rows[0].price,rows[0].checked_at),('123','old'))
        self.assertEqual(m.enrich_photos(Client(),rows)['attempted'],0)

class SourceRecoveryTests(unittest.TestCase):
    def test_mandarake_primary_sold_control_overrides_hidden_placeholder_and_related_copy(self):
        url='https://order.mandarake.co.jp/order/detailPage/item?itemCode=1353301676&lang=en'
        body='''<title>Marmit Godzilla</title><div class="entry detail"><div class="detail_panel">
          <table><tr><th>Price</th><td>60,000 yen</td></tr></table>
          <div class="operate"><div class="soldout">Sold Out</div></div>
          <table><tr><th>Item Information</th><td><strong id="stock_state" style="display:none">In Stock</strong>Marmit</td></tr></table>
          </div></div><div class="related"><div class="operate">In Stock</div></div>'''
        item=m.product_page('Mandarake',url,body)
        self.assertEqual((item.stock,item.price),('out_of_stock','60000'))
        loading=body.replace('<div class="soldout">Sold Out</div>','Now checking stock...')
        self.assertEqual(m.product_page('Mandarake',url,loading).stock,'unknown')
        storefront=loading.replace('style="display:none">In Stock','>Store Front Item')
        item=m.product_page('Mandarake',url,storefront)
        self.assertEqual(item.stock,'unknown')
        self.assertIn('shop confirmation',item.stock_evidence)

    def test_mandarake_cart_requires_exact_item_and_webshop_not_storefront(self):
        url='https://order.mandarake.co.jp/order/detailPage/item?itemCode=1129595375&lang=en'
        body='''<title>Marmit Godzilla</title><div class="entry detail"><div class="detail_panel">
          <div class="operate"><input id="addbasket" type="hidden" data-index="1129595375" data-shoptype="webshop">
          <div class="addcart">Add to Cart</div></div></div></div>'''
        self.assertEqual(m.product_page('Mandarake',url,body).stock,'in_stock')
        for change in [body.replace('1129595375','9999999999'),body.replace('webshop','shop')]:
            self.assertEqual(m.product_page('Mandarake',url,change).stock,'unknown')

    def test_http_recovers_temporary_errors_and_preserves_credentials_on_same_request_only(self):
        import io
        from unittest.mock import MagicMock
        from email.message import Message
        url='https://api.example.com/search'
        client=m.HTTP(delay=0)
        response=MagicMock();response.__enter__.return_value=response
        response.read.return_value=b'{}';response.headers=Message()
        headers=Message();headers['Retry-After']='2'
        failure=m.ur.HTTPError(url,429,'Limited',headers,io.BytesIO(b'{"message":"Too many requests"}'))
        with patch.object(client.opener,'open',side_effect=[failure,response]) as request,patch('monitor.public_url'),patch('monitor.time.sleep') as sleep:
            self.assertEqual(client.raw(url,{'Authorization':'Bearer fixture-secret'})[0],b'{}')
        self.assertEqual(request.call_count,2)
        sleep.assert_called_once_with(2)

    def test_quota_denial_is_not_retried_and_diagnostics_never_include_response_secrets(self):
        import io
        from email.message import Message
        from upstream import UpstreamError, failure_metadata
        client=m.HTTP(delay=0);headers=Message()
        body=b'{"message":"You have exceeded the MONTHLY quota for requests. fixture-secret"}'
        failure=m.ur.HTTPError('https://provider.p.rapidapi.com/a',429,'Denied',headers,io.BytesIO(body))
        with patch.object(client.opener,'open',side_effect=failure) as request,patch('monitor.public_url'):
            with self.assertRaises(UpstreamError) as caught:client.raw('https://provider.p.rapidapi.com/a')
        self.assertEqual(request.call_count,1)
        self.assertEqual(failure_metadata(caught.exception)['kind'],'quota_exhausted')
        self.assertNotIn('fixture-secret',json.dumps(failure_metadata(caught.exception)))

    def test_japanese_redirect_transport_keeps_already_encoded_query_bytes(self):
        from unittest.mock import MagicMock
        client=m.HTTP(delay=0)
        response=MagicMock();response.__enter__.return_value=response;response.read.return_value=b'ok'
        with patch.object(client.opener,'open',return_value=response) as request,patch('monitor.public_url'):
            client.raw('https://www.suruga-ya.jp/search?search_word=ゴジラ&ref=%E3%82%B4')
        sent=request.call_args.args[0].full_url
        self.assertIn('search_word=%E3%82%B4%E3%82%B8%E3%83%A9',sent)
        self.assertIn('ref=%E3%82%B4',sent)

    def test_surugaya_uses_observed_canonical_host(self):
        self.assertEqual(m.canonical('https://suruga-ya.jp/product/detail/602106041'),
                         'https://www.suruga-ya.jp/product/detail/602106041')


class AliasHistoryTests(unittest.TestCase):
    def test_host_normalization_keeps_baseline_without_false_new_find(self):
        import tempfile
        from dataclasses import asdict
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'history.sqlite3'
            conn=m.db_open(path)
            item=m.Item('Marmit Godzilla Sofubi','https://suruga-ya.jp/product/detail/602106041','骏河屋','100','JPY','in_stock')
            data={**asdict(item),'budget':'within_estimate','last_confirmed_stock':'in_stock'}
            conn.execute('INSERT INTO inventory VALUES(?,?,?)',(item.url,json.dumps(data),'2026-11-01'))
            conn.commit();conn.close()
            conn=m.db_open(path)
            current=m.replace(item,url=m.canonical(item.url))
            self.assertIsNone(m.observe(conn,current,{'budget':'within_estimate'},CONFIG))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM inventory').fetchone()[0],1)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM pending').fetchone()[0],0)
            conn.close()

if __name__ == '__main__':
    unittest.main()
