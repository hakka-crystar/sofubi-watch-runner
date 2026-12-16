"""Read-only marketplace diagnostics from the same runner as the daily search."""
import json
import argparse
import re
import base64
import os
import sqlite3
import urllib.parse as up
from pathlib import Path

import monitor as m
from native_marketplaces import parse_native


def ebay_diagnostics(client, config):
    """Inspect a few exact public listing responses; never log credentials or raw payloads."""
    import ebay_api as e
    identity, secret = os.environ.get('EBAY_CLIENT_ID'), os.environ.get('EBAY_CLIENT_SECRET')
    if not identity or not secret:
        return
    try:
        auth = client.api('https://api.ebay.com/identity/v1/oauth2/token',
            {'Authorization':'Basic '+base64.b64encode((identity+':'+secret).encode()).decode(),
             'Content-Type':'application/x-www-form-urlencoded'},
            up.urlencode({'grant_type':'client_credentials','scope':'https://api.ebay.com/oauth/api_scope'}).encode())
        headers = {'Authorization':'Bearer '+auth['access_token'], 'X-EBAY-C-MARKETPLACE-ID':'EBAY_US'}
        urls = list(config['ebay_api'].get('watch_urls', []))
        path = Path('runtime/state.sqlite3')
        if path.exists():
            with sqlite3.connect('file:'+str(path.resolve())+'?mode=ro', uri=True) as conn:
                old = [json.loads(r[0]) for r in conn.execute('SELECT data FROM inventory')]
            urls.extend(r['url'] for r in sorted(old,key=lambda r:r.get('review_attempted_at',''),reverse=True)
                        if e.legacy_id(r.get('url','')) and r.get('stock') == 'unknown')
        # This is a diagnostic sample, never the production discovery/recheck plan.
        for url in list(dict.fromkeys(urls))[:4]:
            item_id = e.legacy_id(url)
            if not item_id:
                continue
            try:
                data = client.api(e.BASE+'item/get_item_by_legacy_id?legacy_item_id='+item_id,headers)
                item = e.parse_item(data,detail=True)
                print(json.dumps({'platform':'ebay_diagnostic','id':item_id,'keys':sorted(data),
                    'parsed':item is not None,'response_id':e.legacy_id(data.get('itemWebUrl','')),
                    'title':data.get('title','')[:180], 'relevant':m.relevant(item,config) if item else None,
                    'stock':item.stock if item else None},ensure_ascii=False),flush=True)
            except Exception as exc:
                print(json.dumps({'platform':'ebay_diagnostic','id':item_id,
                    'failure':m.failure_metadata(exc)},ensure_ascii=False),flush=True)
    except Exception as exc:
        print(json.dumps({'platform':'ebay_diagnostic','failure':m.failure_metadata(exc)}),flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--render', action='store_true')
    args = parser.parse_args()
    config = json.loads(Path('config.json').read_text())
    client = m.HTTP(25, browser=args.render)
    keyword = up.quote('ゴジラ マーミット')
    pages = [('mercari', 'https://jp.mercari.com/search?keyword=' + keyword),
             ('yahoo', 'https://auctions.yahoo.co.jp/search/search/'+up.quote('ゴジラ TYGTOY')+'/0/?b=893'),
             ('yahoo', 'https://auctions.yahoo.co.jp/search/search/'+up.quote('ゴジラ TOFU')+'/0/?b=1081'),
             ('surugaya', 'https://www.suruga-ya.jp/robots.txt'),
             ('mandarake', 'https://order.mandarake.co.jp/order/listPage/list?' +
              up.urlencode({'keyword': 'ゴジラ マーミット', 'soldOut': 1, 'lang': 'en'}))]
    for platform, url in pages:
        result = {'platform': platform, 'url': url, 'method': 'browser_render' if args.render else 'http'}
        try:
            body = client.page(url)
            rows, next_url, total = parse_native(platform, body, url)
            page = m.Page(); page.feed(body)
            result.update(bytes=len(body), title=page.title[:180], records=len(rows),
                          next_page=next_url, total=total,
                          item_mentions=len(re.findall(r'/item/m\d+', body)),
                          flight='self.__next_f.push' in body,
                          next_data='__NEXT_DATA__' in body,
                          sample=rows[:2],
                          relevant_records=sum(m.relevant(m.Item(r['title'], r['url'], platform), config) for r in rows))
            if platform == 'mandarake':
                detail = next((row for row in rows if row.get('stock') == 'in_stock' and m.relevant(m.Item(row['title'], row['url'], platform), config)), None)
                if detail:
                    product = m.check_product(client, 'Mandarake', detail['url'])
                    result['detail'] = {'url': product.url, 'title': product.title, 'stock': product.stock, 'evidence': product.stock_evidence, 'price': product.price}
            if platform == 'mercari':
                # Structural evidence only, never tokens, cookies or API response headers.
                result['empty_markers'] = [word for word in ('該当する商品が見つかりません',
                    '検索結果がありません', 'アクセスが集中', 'Access Denied', 'enable JavaScript') if word in body]
                result['visible_preview'] = m.plain(body)[:500]
                detail = next((row for row in rows if m.relevant(m.Item(row['title'], row['url'], platform), config)), None)
                if detail:
                    product = m.check_product(client, 'Mercari', detail['url'])
                    result['detail'] = {'url': product.url, 'title': product.title, 'stock': product.stock,
                                        'evidence': product.stock_evidence, 'price': product.price}
                if next_url:
                    second = client.page(next_url)
                    following, _, _ = parse_native(platform, second, next_url)
                    result['next_records'] = len(following)
                    result['next_new_records'] = len({r['url'] for r in following}-{r['url'] for r in rows})
            if platform == 'yahoo':
                from native_marketplaces import NativePage, visible_text
                native = NativePage(); native.feed(body)
                initial = native.initial or {}
                result['props_keys'] = list(initial.get('props',{}))
                search = initial.get('props',{}).get('pageProps',{}).get('initialState',{}).get('search',{})
                result['search_keys'] = list(search)
                listing = search.get('items',{}).get('listing',{})
                result['listing_shape'] = {k:({'length':len(v)} if isinstance(v,list) else
                    {'keys':list(v)} if isinstance(v,dict) else v if isinstance(v,(int,bool)) else type(v).__name__)
                    for k,v in listing.items()}
                result['listing_pagination'] = {k:listing.get('metadata',{}).get(k)
                    for k in ('limit','sort','isVectorSearch','searchEngineStatus')}
                result['rewrite_types'] = listing.get('rewriteQueryTypes')
                result['item_sections'] = {k:({'length':len(v)} if isinstance(v,list) else
                    {'keys':list(v)} if isinstance(v,dict) else type(v).__name__)
                    for k,v in search.get('items',{}).items()}
                result['visible_preview'] = visible_text(body)[:1500]
                result['navigation'] = [{'url':a['url'],'text':' '.join(a['parts'])[:80]} for a in native.anchors
                    if '次' in ' '.join(a['parts']) or up.urlsplit(a['url']).path.startswith('/search/search/')][-8:]
        except Exception as exc:
            result['error'] = str(exc)[:200]
            if platform == 'surugaya':
                try:
                    client.raw(url)
                    result['robots_raw'] = 'readable'
                except Exception as raw_exc:
                    result['robots_failure'] = m.failure_metadata(raw_exc)
        print(json.dumps(result, ensure_ascii=False), flush=True)
    if not args.render:
        ebay_diagnostics(client,config)
    client.close()


if __name__ == '__main__':
    main()
