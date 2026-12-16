"""Regression checks for the accuracy/completeness policy; no paid network calls."""
import copy
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import monitor as m
import ebay_api as ebay
import xianyu_api as xianyu
from test_ebay import record
from test_xianyu import listing, detail, ID

CONFIG=json.loads(Path('config.json').read_text())

class ExhaustiveChecks(unittest.TestCase):
    def test_http_ignores_legacy_total_runtime_but_keeps_request_timeout(self):
        client=m.HTTP(timeout=27,max_runtime=0)
        self.assertEqual(client.deadline,float('inf'))
        self.assertEqual(client.timeout,27)

    def test_native_search_follows_all_31_pages_despite_legacy_one_page_cap(self):
        config=copy.deepcopy(CONFIG)
        config['brands']=config['brands'][:1]
        config['native_search']['max_pages_per_platform']=1
        class Client:
            def page(self,url): return url
        def parse(platform,content,url):
            page=int(parse_qs(urlsplit(url).query).get('testpage',['1'])[0])
            if platform!='mercari': return [],None,None
            rows=[{'url':f'https://jp.mercari.com/item/m{page}', 'title':'Marmit Godzilla sofubi'}]
            next_url=f'https://jp.mercari.com/search?testpage={page+1}' if page<31 else None
            return rows,next_url,31
        with patch.object(m,'parse_native',side_effect=parse):
            items,coverage,_=m.collect_native_marketplaces(Client(),config)
        source=next(c for c in coverage if c['platform']=='mercari')
        self.assertEqual((source['pages_read'],len(items),source['pages_remaining']),(31,31,0))
        self.assertEqual(source['status'],'searched')
        self.assertIsNone(source['page_limit'])

    @patch.dict('os.environ',{'EBAY_CLIENT_ID':'fixture','EBAY_CLIENT_SECRET':'fixture'},clear=True)
    def test_ebay_follows_17_pages_and_verifies_every_item_ignoring_old_caps(self):
        config=copy.deepcopy(CONFIG)
        config['ebay_api'].update(results_per_page=1,pages_per_query=1,detail_checks=1,watch_urls=[])
        class Client:
            def api(self,url,headers=None,body=None):
                if '/oauth2/' in url: return {'access_token':'fixture'}
                if '/item_summary/' in url:
                    page=int(parse_qs(urlsplit(url).query)['offset'][0])
                    return {'itemSummaries':[record(itemWebUrl=f'https://www.ebay.com/itm/{200000000000+page}',itemId=f'v1|{200000000000+page}|0')], 'total':17}
                rest_id=urlsplit(url).path.rsplit('/',1)[1]
                from urllib.parse import unquote
                return {'itemId':unquote(rest_id),'estimatedAvailabilities':[{'estimatedAvailabilityStatus':'IN_STOCK'}]}
        with patch.object(ebay,'QUERIES',['Godzilla Marmit']):
            items,state,notes=ebay.collect_ebay(Client(),config)
        self.assertEqual((state['pages_read'],state['detail_attempts'],state['details_deferred']),(17,17,0))
        self.assertEqual(len(items),17)
        self.assertTrue(all(i.stock=='in_stock' for i in items))
        self.assertEqual(notes,[])

    @patch.dict('os.environ',{'RAPIDAPI_KEY':'fixture'},clear=True)
    def test_xianyu_pages_and_full_history_rechecked_on_each_search(self):
        config=copy.deepcopy(CONFIG); config['xianyu_api']['keywords']=['Marmit 哥斯拉']
        class Client:
            def __init__(self): self.calls=[]
            def raw(self,url,headers,redirects):
                self.calls.append(url)
                params=parse_qs(urlsplit(url).query)
                if '/search-item-list/' in url:
                    page=int(params['page'][0]); payload=listing()
                    card=payload['data']['resultList'][0]['data']['item']['main']
                    identity=str(int(ID)+page-1)
                    card['exContent']['itemId']=identity; card['clickParam']['args']['id']=identity
                    payload['data']['hasNextPage']=page<3
                else:
                    payload=detail(0,'在线');payload['data']['itemDO']['itemId']=params['itemId'][0]
                return json.dumps(payload).encode(),{}
        history=[{'url':f'https://www.goofish.com/item?id={int(ID)+10+i}','stock':'in_stock'} for i in range(41)]
        conn=m.db_open(':memory:');self.addCleanup(conn.close)
        for _ in range(2):
            client=Client();items,state,_=xianyu.collect_xianyu(client,config,conn,history)
            self.assertEqual((state['pages_read'],state['detail_attempts'],state['details_verified']),(3,44,44))
            self.assertEqual(len(items),44)

    @patch.dict('os.environ',{'BRAVE_SEARCH_API_KEY':'fixture'},clear=True)
    def test_brave_follows_provider_pagination_until_last_page(self):
        config=copy.deepcopy(CONFIG)
        config['web_search'].update(provider='brave',marketplace_priority=False,shopping_only=False,max_queries=1)
        class Client:
            def __init__(self): self.offsets=[]
            def api(self,url,headers=None,body=None):
                offset=int(parse_qs(urlsplit(url).query)['offset'][0]);self.offsets.append(offset)
                return {'web':{'results':[{'title':'Marmit Godzilla','url':f'https://example.com/products/{offset}'}]},
                        'query':{'more_results_available':offset<6}}
            def page(self,url): return '<h1>Marmit Godzilla</h1><div class="stock">In stock</div>'
        client=Client()
        with patch.object(m,'generated_queries',return_value=['Marmit Godzilla']):
            items,notes=m.collect_search(client,config)
        self.assertEqual(client.offsets,list(range(7)))
        self.assertEqual(len(items),7)

    def test_repeated_catalog_pages_are_reported_and_do_not_loop(self):
        class Client:
            def __init__(self): self.calls=0
            def page(self,url):
                self.calls+=1
                page=int(parse_qs(urlsplit(url).query).get('page',['1'])[0])
                return f'<a href="/products/a">Marmit Godzilla</a><a href="?page={page+1}">Next</a>'
        client=Client()
        with patch.object(m,'check_product',return_value=m.Item('Marmit Godzilla','https://example.com/products/a','Fixture')):
            items,notes=m.collect_catalog(client,{'name':'Fixture','pages':['https://example.com/search']})
        self.assertEqual(client.calls,2)
        self.assertEqual(len(items),1)
        self.assertTrue(any('repeated' in note for note in notes))

    def test_catalog_follows_all_rendered_next_pages(self):
        class Client:
            def page(self,url):
                page=int(parse_qs(urlsplit(url).query).get('page',['1'])[0])
                return f'<a href="/products/{page}">Marmit Godzilla</a>'+ (f'<a href="?q=Godzilla&page={page+1}">Next</a>' if page<26 else '')
        source={'name':'Fixture','pages':['https://example.com/search?q=Godzilla'],'max_products':1}
        with patch.object(m,'check_product',side_effect=lambda client,source,url,*a:m.Item('Marmit Godzilla',url,source)):
            items,notes=m.collect_catalog(Client(),source)
        self.assertEqual(len(items),26)
        self.assertEqual(notes,[])

if __name__=='__main__': unittest.main()
