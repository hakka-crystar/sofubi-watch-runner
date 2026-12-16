import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor
import xianyu_api as xianyu

ID = '969892557109'
NOW = dt.datetime(2026, 11, 5, 17, tzinfo=xianyu.CN)
PHOTO = 'https://img.alicdn.com/example.jpg'
TITLE = 'Marmit 千禧哥斯拉 sofubi'
CONFIG = json.loads(Path('config.json').read_text())


def listing():
    return {'data': {'resultList': [{'data': {'item': {'main': {
        'clickParam': {'args': {'id': ID, 'displayPrice': '1100'}},
        'exContent': {'itemId': ID, 'title': TITLE, 'picUrl': PHOTO, 'price': []},
    }}}}]}}


def detail(status, label):
    return {'data': {'itemDO': {'itemId': ID, 'title': TITLE, 'itemStatus': status,
                               'itemStatusStr': label, 'soldPrice': '6000',
                               'imageInfos': [{'url': PHOTO}]},
                     'sellerDO': {'sellerItems': [{'itemId': '1084850674894', 'title': 'Other'}]}}}


class XianyuTests(unittest.TestCase):
    def test_card_amount_is_yuan_and_stock_unverified(self):
        item = xianyu.parse_search(listing(), NOW)[ID]
        self.assertEqual((item.price, item.currency, item.stock, item.image), ('1100', 'CNY', 'unknown', PHOTO))
        self.assertEqual(xianyu.listing_id(item.url), ID)

    def test_detail_accepts_only_exact_id_and_distinguishes_sold(self):
        live = xianyu.parse_detail(detail(0, '在线'), ID, NOW)
        sold = xianyu.parse_detail(detail(1, '已卖出'), ID, NOW)
        self.assertEqual((live.stock, live.price, live.image), ('in_stock', '6000', PHOTO))
        self.assertEqual((sold.stock, sold.price), ('out_of_stock', None))
        self.assertIsNone(xianyu.parse_detail(detail(0, '在线'), '1084850674894', NOW))
        self.assertEqual(xianyu.parse_detail(detail(5, ''), ID, NOW).stock, 'unknown')

    @patch.dict('os.environ', {'RAPIDAPI_KEY': 'fixture-only'}, clear=True)
    def test_repeated_runs_always_search_and_recheck_without_cooldown(self):
        class Client:
            def __init__(self):
                self.calls = []
            def raw(self, url, headers, redirects):
                self.calls.append((url, redirects))
                self.assertions(headers)
                data = listing() if '/search-item-list/' in url else detail(0, '在线')
                if '/search-item-list/' in url: data['data']['hasNextPage'] = False
                return json.dumps(data).encode(), {'x-ratelimit-requests-remaining': '40'}
            def assertions(self, headers):
                assert headers['X-RapidAPI-Host'] == xianyu.HOST
                assert headers['X-RapidAPI-Key'] == 'fixture-only'

        config = json.loads(json.dumps(CONFIG))
        config['xianyu_api']['keywords'] = ['Marmit 哥斯拉']
        conn = monitor.db_open(':memory:')
        client = Client()
        try:
            found, report, notes = xianyu.collect_xianyu(client, config, conn, [])
            self.assertEqual((len(found), found[0].stock), (1, 'in_stock'))
            self.assertEqual(report['requests'], 2)
            self.assertEqual(report['details_verified'], 1)
            self.assertTrue(client.calls[0][0].startswith(xianyu.BASE + '/search-item-list/v1?'))
            self.assertTrue(client.calls[1][0].startswith(xianyu.BASE + '/get-item-detail/v1?'))
            self.assertTrue(all(redirects == 0 for _, redirects in client.calls))
            _, skipped, _ = xianyu.collect_xianyu(client, config, conn, [])
            self.assertEqual(skipped['status'], 'searched')
            self.assertEqual(len(client.calls), 4)
            self.assertNotIn('fixture-only', json.dumps([report, notes]))
        finally:
            conn.close()

    def test_usage_history_never_imposes_quota_or_cooldown(self):
        conn = monitor.db_open(':memory:')
        try:
            xianyu.reserve(conn, 'search', NOW)
            conn.executemany('INSERT INTO xianyu_usage VALUES (?,?)',
                             [('search', NOW.isoformat())] * 1000)
            self.assertIsNone(xianyu.reserve(conn, 'detail', NOW))
            self.assertIsNone(xianyu.reserve(conn, 'search', NOW))
        finally:
            conn.close()

class XianyuQuotaTests(unittest.TestCase):
    @patch.dict('os.environ',{'RAPIDAPI_KEY':'fixture-only'},clear=True)
    def test_successful_zero_remaining_header_is_not_an_internal_stop(self):
        class Client:
            calls=0
            def raw(self,url,headers,redirects):
                self.calls+=1
                payload=listing() if '/search-item-list/' in url else detail(0,'在线')
                if '/search-item-list/' in url:payload['data']['hasNextPage']=False
                return json.dumps(payload).encode(),{'x-ratelimit-requests-remaining':'0'}
        cfg=json.loads(json.dumps(CONFIG));cfg['xianyu_api']['keywords']=['Marmit 哥斯拉']
        conn=monitor.db_open(':memory:')
        try:
            client=Client();rows,state,_=xianyu.collect_xianyu(client,cfg,conn,[])
            self.assertEqual((client.calls,len(rows),rows[0].stock),(2,1,'in_stock'))
        finally:conn.close()
