import copy
import datetime as dt
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch
import urllib.parse as up
import ebay_api as e
import monitor as m

NOW=dt.datetime(2026,11,2,12,tzinfo=dt.timezone.utc)
URL='https://www.ebay.com/itm/227520268073'


def record(**changes):
    return {'itemWebUrl':URL,'title':'Marmit Godzilla 1995 sofubi',
            'price':{'value':'190','currency':'USD'},'buyingOptions':['FIXED_PRICE'],
            'image':{'imageUrl':'https://i.ebayimg.com/images/g/photo1/s-l1600.jpg'},
            'additionalImages':[{'imageUrl':'https://i.ebayimg.com/images/g/photo2/s-l1600.jpg'}],**changes}


class FakeAPI:
    def __init__(self, error=None):
        self.calls=[]
        self.error=error
    def api(self,url,headers=None,body=None):
        self.calls.append((url,headers,body))
        if self.error:raise RuntimeError(self.error)
        if '/oauth2/' in url:return {'access_token':'test-token'}
        if '/item_summary/' in url:return {'itemSummaries':[record()]}
        return record(estimatedAvailabilities=[{'estimatedAvailabilityStatus':'IN_STOCK'}])
    def page(self,url):
        raise AssertionError('Official items must not fall back to page scraping')


class EbayTests(unittest.TestCase):
    def setUp(self):
        self.config=json.loads(Path('config.json').read_text())
        self.config['ebay_api']['pages_per_query']=1
        self.config['ebay_api']['watch_urls']=[]

    def test_exact_photos_and_currency_and_search_does_not_assert_stock(self):
        item=e.parse_item(record(),now=NOW)
        self.assertEqual((item.price,item.currency,item.stock),('190','USD','unknown'))
        self.assertEqual(len(item.images),2)
        self.assertEqual(item.checked_at,'')
        self.assertEqual(e.parse_item(record(price={'value':'bad','currency':'USD'}),now=NOW).price,None)
        self.assertIsNone(e.parse_item(record(itemWebUrl='https://evil.example/itm/227520268073')))

    def test_auction_price_and_expiry_and_explicit_stock(self):
        item=e.parse_item(record(buyingOptions=['AUCTION'],currentBidPrice={'value':'87','currency':'USD'},
                                itemEndDate='2026-11-01T00:00:00Z'),now=NOW)
        self.assertEqual((item.price,item.stock,item.price_type),('87','out_of_stock','auction_ended'))
        live=record(estimatedAvailabilities=[{'estimatedAvailabilityStatus':'IN_STOCK'}])
        self.assertEqual(e.parse_item(live,detail=True,now=NOW).stock,'in_stock')
        self.assertEqual(e.parse_item(live,now=NOW).stock,'unknown')
        self.assertEqual(e.parse_item(record(buyingOptions=['AUCTION']),now=NOW).price,None)

    def test_no_credentials_means_no_network_and_no_false_connection(self):
        with patch.dict(os.environ,{},clear=True):
            client=FakeAPI();items,state,notes=e.collect_ebay(client,self.config)
        self.assertEqual(state['status'],'not_configured')
        self.assertEqual(client.calls,[])

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'test-id','EBAY_CLIENT_SECRET':'test-secret'},clear=True)
    def test_official_search_details_and_photo_merge(self):
        client=FakeAPI();items,state,notes=e.collect_ebay(client,self.config)
        self.assertEqual(len(items),1)
        self.assertEqual(items[0].stock,'in_stock')
        self.assertEqual(state['pages_read'],len(e.QUERIES))
        self.assertTrue({'Godzilla Momoco', 'Godzilla Nicolas Lestang', 'Godzilla Ichibanboshi'} <=
                        {row['query'] for row in state['search_queries']})
        self.assertEqual(state['with_images'],1)
        self.assertEqual(state['products_checked'],1)
        self.assertTrue(all(up.urlsplit(call[0]).hostname=='api.ebay.com' for call in client.calls))
        self.assertIn('grant_type=client_credentials',client.calls[0][2].decode())
        self.assertIn('FIXED_PRICE|AUCTION',up.parse_qs(up.urlsplit(client.calls[1][0]).query)['filter'][0])
        self.assertNotIn('test-secret',json.dumps(state))

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'test-id','EBAY_CLIENT_SECRET':'test-secret'},clear=True)
    def test_forbidden_and_arbitrary_errors_are_redacted(self):
        for error in ['HTTP 403','secret test-secret response']:
            client=FakeAPI(error);items,state,notes=e.collect_ebay(client,self.config)
            self.assertEqual(state['status'],'failed')
            self.assertEqual(len(client.calls),1)
            self.assertNotIn('test-secret',json.dumps([state,notes]))

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'test-id','EBAY_CLIENT_SECRET':'test-secret'},clear=True)
    def test_pagination_is_bounded_and_does_not_follow_untrusted_next_url(self):
        class Pages(FakeAPI):
            def api(self,url,headers=None,body=None):
                data=super().api(url,headers,body)
                if '/item_summary/' in url:data['next']='https://evil.example/token'
                return data
        self.config['ebay_api'].update(results_per_page=1,pages_per_query=2,detail_checks=0)
        client=Pages();_,state,_=e.collect_ebay(client,self.config)
        self.assertEqual(state['pages_read'],2 * len(e.QUERIES))
        self.assertEqual(state['status'],'partial')
        self.assertTrue(all(up.urlsplit(c[0]).hostname=='api.ebay.com' for c in client.calls))

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'test-id','EBAY_CLIENT_SECRET':'test-secret'},clear=True)
    def test_unrelated_monsters_excluded_and_missing_history_photos_use_exact_id(self):
        class Other(FakeAPI):
            def api(self,url,headers=None,body=None):
                data=super().api(url,headers,body)
                if '/item_summary/' in url:data['itemSummaries']=[record(title='Marmit Hedorah ゴジラ sofubi')]
                if '/get_item_by_legacy_id' in url:
                    self.assert_id=up.parse_qs(up.urlsplit(url).query)['legacy_item_id'][0]
                return data
        client=Other();items,_,_=e.collect_ebay(client,self.config,[{'url':URL}])
        self.assertEqual(client.assert_id,'227520268073')
        self.assertEqual(len(items),1)

    @patch.dict(os.environ,{},clear=True)
    def test_native_only_search_retains_official_data_without_tavily_key(self):
        official=e.parse_item(record(),now=NOW)
        items,_=m.collect_search(FakeAPI(),self.config,api_items=[official])
        self.assertEqual(items,[official])

    @patch.dict(os.environ,{'TAVILY_API_KEY':'test'},clear=True)
    def test_indexed_discovery_cannot_overwrite_official_photos_or_prices(self):
        from test_tavily import SearchClient
        class NoPages(SearchClient):
            def page(self,url):
                raise AssertionError('Duplicate official item must skip HTML')
        self.config['web_search']['max_queries']=1
        self.config['web_search']['marketplace_priority']=False
        official=e.parse_item(record(estimatedAvailabilities=[{'estimatedAvailabilityStatus':'IN_STOCK'}]),detail=True)
        client=NoPages([{'title':official.title,'url':URL}])
        items,notes=m.collect_search(client,self.config,api_items=[official])
        self.assertEqual(items,[official])
        self.assertFalse(any('detail not verified' in note for note in notes))
        self.assertEqual(items[0].stock,'in_stock')

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'test-id','EBAY_CLIENT_SECRET':'test-secret'},clear=True)
    def test_watched_listing_outside_search_is_checked_first(self):
        class EmptySearch(FakeAPI):
            def api(self,url,headers=None,body=None):
                data=super().api(url,headers,body)
                if '/item_summary/' in url:data['itemSummaries']=[]
                return data
        self.config['ebay_api']['watch_urls']=[URL+'?tracking=1',URL,'https://evil.example/itm/227520268073']
        client=EmptySearch();items,state,_=e.collect_ebay(client,self.config)
        self.assertIn('/get_item_by_legacy_id?',client.calls[1][0])
        self.assertEqual(len(items),1)
        self.assertEqual(state['watched_items'][0]['status'],'included')
        self.assertEqual(state['watched_items'][0]['stock'],'in_stock')
        self.assertEqual(len(state['watched_items']),1)
        self.assertEqual(state['detail_attempts'],1)

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'test-id','EBAY_CLIENT_SECRET':'test-secret'},clear=True)
    def test_watch_does_not_override_relevance_and_search_reads_deeper_pages(self):
        class Older(FakeAPI):
            def api(self,url,headers=None,body=None):
                data=super().api(url,headers,body)
                if '/get_item_by_legacy_id' in url:
                    return record(title='Marmit Hedorah sofubi')
                if '/item_summary/' in url:
                    params=up.parse_qs(up.urlsplit(url).query)
                    offset=int(params['offset'][0])
                    if offset < 3:
                        return {'itemSummaries':[record(title='Marmit Hedorah sofubi', itemId=f'v1|{200000000000+offset}|0')]}
                    if offset == 3:
                        return {'itemSummaries':[record(itemId='v1|227520268073|0')]}
                    return {'itemSummaries':[]}
                return data
        self.config['ebay_api'].update(watch_urls=[URL],results_per_page=1,pages_per_query=4,detail_checks=0)
        _,state,_=e.collect_ebay(Older(),self.config)
        self.assertEqual(state['watched_items'][0]['status'],'excluded_by_relevance')
        self.assertEqual(state['pages_read'],5 * len(e.QUERIES))
        self.assertTrue(any(q['offset']==3 for q in state['search_queries']))

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'test-id','EBAY_CLIENT_SECRET':'test-secret'},clear=True)
    def test_current_rest_id_checked_before_stale_missing_photo_and_response_identity_verified(self):
        rest_id = 'v1|227520268073|123456'
        stale_url = 'https://www.ebay.com/itm/123456789012'
        class Compact(FakeAPI):
            wrong_identity = False
            def api(self,url,headers=None,body=None):
                self.calls.append((url,headers,body))
                if '/oauth2/' in url:
                    return {'access_token':'test-token'}
                if '/item_summary/' in url:
                    return {'itemSummaries':[record(itemId=rest_id)]}
                assert '/item/v1%7C227520268073%7C123456?fieldgroups=COMPACT' in url
                return {'itemId':'v1|227520268073|999' if self.wrong_identity else rest_id,
                        'estimatedAvailabilities':[{'estimatedAvailabilityStatus':'IN_STOCK'}]}
        self.config['ebay_api']['detail_checks'] = 1
        client = Compact()
        history = [{'url':stale_url,'stock':'unknown'}]
        items,state,_ = e.collect_ebay(client,self.config,history)
        self.assertEqual([(item.url,item.title,item.stock) for item in items],[(URL,record()['title'],'in_stock')])
        self.assertEqual(state['products_checked'],1)
        client.wrong_identity = True
        items,state,_ = e.collect_ebay(client,self.config,history)
        self.assertEqual(items[0].stock,'unknown')
        self.assertEqual(state['detail_failures'],2)

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'test-id','EBAY_CLIENT_SECRET':'test-secret'},clear=True)
    def test_default_detail_review_checks_every_discovered_item_beyond_previous_cap(self):
        rows = [record(itemWebUrl=f'https://www.ebay.com/itm/{100000000000+i}',
                       itemId=f'v1|{100000000000+i}|0') for i in range(141)]
        class Compact(FakeAPI):
            def api(self,url,headers=None,body=None):
                if '/oauth2/' in url:
                    return {'access_token':'test-token'}
                if '/item_summary/' in url:
                    return {'itemSummaries':rows}
                rest_id = up.unquote(up.urlsplit(url).path.rsplit('/',1)[1])
                return {'itemId':rest_id,
                        'estimatedAvailabilities':[{'estimatedAvailabilityStatus':'IN_STOCK'}]}
        self.config['ebay_api'].pop('detail_checks',None)
        items,state,_ = e.collect_ebay(Compact(),self.config)
        self.assertEqual((state['products_checked'],state['details_deferred']),(141,0))
        self.assertTrue(all(item.stock == 'in_stock' for item in items))

    def test_photo_attempts_rotate_without_refreshing_price_or_stock(self):
        class Pages:
            def __init__(self):self.urls=[]
            def page(self,url):self.urls.append(url);raise RuntimeError('blocked')
        items=[m.Item('Godzilla',URL,'eBay'),
               m.Item('Godzilla','https://jp.mercari.com/item/m1','Mercari',price='100',currency='JPY',checked_at='old'),
               m.Item('Godzilla','https://jp.mercari.com/item/m2','Mercari'),
               m.Item('Godzilla','https://auctions.yahoo.co.jp/auction/a1','Yahoo')]
        client=Pages();m.enrich_photos(client,items,2)
        self.assertEqual(client.urls,[items[1].url,items[3].url,items[2].url])
        self.assertEqual((items[1].price,items[1].checked_at),('100','old'))
        self.assertTrue(items[1].image_checked_at)
        client=Pages();m.enrich_photos(client,items,1)
        self.assertEqual(set(client.urls),{items[1].url,items[2].url,items[3].url})
        self.assertEqual(len(client.urls),3)



class EbayRecoveryTests(unittest.TestCase):
    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'fixture-id','EBAY_CLIENT_SECRET':'fixture-secret'},clear=True)
    def test_irrelevant_history_is_excluded_without_becoming_a_read_failure(self):
        class Changed(FakeAPI):
            def api(self,url,headers=None,body=None):
                if '/item_summary/' in url:
                    return {'itemSummaries':[]}
                if '/get_item_by_legacy_id' in url:
                    return record(title='Marmit Hedorah sofubi',
                                  estimatedAvailabilities=[{'estimatedAvailabilityStatus':'OUT_OF_STOCK'}])
                return super().api(url,headers,body)
        cfg=json.loads(Path('config.json').read_text());cfg['ebay_api']['watch_urls']=[]
        history=[{'url':URL,'title':'Marmit Godzilla sofubi','source':'eBay','stock':'unknown'}]
        rows,state,notes=e.collect_ebay(Changed(),cfg,history)
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0].stock,'out_of_stock')
        self.assertFalse(m.relevant(rows[0],cfg))
        self.assertEqual(state['excluded_by_relevance'],1)
        self.assertEqual(state['detail_failures'],0)
        self.assertEqual(state['detail_errors'],{})

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'fixture-id','EBAY_CLIENT_SECRET':'fixture-secret'},clear=True)
    def test_missing_fields_and_wrong_identity_remain_unverified_with_distinct_errors(self):
        for response,kind in [({'title':'Marmit Godzilla'},'missing_product_fields'),
                (record(itemWebUrl='https://www.ebay.com/itm/123456789012'),'identity_mismatch')]:
            class Broken(FakeAPI):
                def api(self,url,headers=None,body=None):
                    if '/get_item_by_legacy_id' in url:return response
                    return super().api(url,headers,body)
            cfg=json.loads(Path('config.json').read_text());cfg['ebay_api']['watch_urls']=[]
            rows,state,_=e.collect_ebay(Broken(),cfg)
            self.assertEqual(state['detail_errors'],{kind:1})
            self.assertEqual(rows[0].stock,'unknown')

    @patch.dict(os.environ,{'EBAY_CLIENT_ID':'fixture-id','EBAY_CLIENT_SECRET':'fixture-secret'},clear=True)
    def test_explicit_api_not_found_retires_exact_history_without_html_fallback(self):
        from upstream import http_error
        class Removed(FakeAPI):
            def api(self,url,headers=None,body=None):
                if '/get_item_by_legacy_id' in url:
                    raise http_error(404,{},b'{"errors":[{"errorId":11003,"message":"not found fixture-secret"}]}','api.ebay.com')
                data=super().api(url,headers,body)
                if '/item_summary/' in url:data['itemSummaries']=[]
                return data
        cfg=json.loads(Path('config.json').read_text());cfg['ebay_api']['watch_urls']=[]
        before={'url':URL,'title':'Marmit Godzilla sofubi','source':'eBay','stock':'in_stock','checked_at':'2026-01-01T00:00:00Z'}
        rows,state,notes=e.collect_ebay(Removed(),cfg,[before])
        self.assertEqual(len(rows),1)
        self.assertEqual((rows[0].stock,rows[0].link_invalid),('out_of_stock',True))
        self.assertEqual(state['unavailable_products'],1)
        self.assertEqual(state['detail_failures'],0)
        self.assertNotIn('fixture-secret',json.dumps([state,notes]))

    def test_unknown_official_stock_is_not_rechecked_by_blocked_html(self):
        client=FakeAPI();cfg=json.loads(Path('config.json').read_text())
        started='2026-01-01T00:00:00Z'
        item=m.Item('Marmit Godzilla sofubi',URL,'eBay',verification_method='ebay_api',review_attempted_at='2026-01-02T00:00:00Z')
        rows={URL:item}
        state=m.review_inventory(client,cfg,[],rows,started,include_xianyu=False)
        self.assertEqual(state['unverified'],1)
        self.assertEqual(state['attempted'],0)
        self.assertEqual(rows[URL].stock,'unknown')

if __name__ == '__main__':
    unittest.main()
