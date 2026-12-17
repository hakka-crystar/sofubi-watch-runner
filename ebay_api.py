"""Optional official eBay Browse integration. Credentials stay in the Actions process.

Only fixed api.ebay.com endpoints are requested; pagination links are not followed.
No page scraping fallback, purchases, bidding, or account access.
"""
import base64
import datetime as dt
import os
import re
import time
import urllib.parse as up
from product_images import merge_images
from upstream import UpstreamError, failure_metadata, failure_hint
from ebay_limits import recover_request

BASE = 'https://api.ebay.com/buy/browse/v1/'
QUERIES = ['Godzilla Marmit', 'Godzilla M1', 'Godzilla Sarujirushi',
           'Godzilla Anraku Ansaku', 'Godzilla TYG', 'Godzilla ENKA',
           'Godzilla Momoco', 'Godzilla Nicolas Lestang', 'Godzilla Ichibanboshi', 'Godzilla Passion Tank', 'Godzilla Spiral Toy',
           'Godzilla Tofu', 'Godzilla KATA Studio']
MARKETS = {'EBAY_US','EBAY_GB','EBAY_DE','EBAY_AU','EBAY_CA','EBAY_FR','EBAY_IT'}


class DetailResponseError(ValueError):
    """Safe, actionable reason without retaining provider bodies or credentials."""
    def __init__(self, kind):
        super().__init__(kind)
        self.kind = kind


def legacy_id(url):
    try:
        parsed = up.urlsplit(url)
        if parsed.scheme != 'https' or parsed.hostname not in ('ebay.com','www.ebay.com') or parsed.username or parsed.password:
            return None
        match = re.fullmatch(r'/itm/(?:[^/]+/)?(\d{9,15})/?', parsed.path)
        return match[1] if match else None
    except (TypeError, ValueError):
        return None


def parse_item(record, detail=False, now=None):
    # Local import avoids a module cycle and shares all canonicalization rules.
    from monitor import Item, amount, plain
    now = now or dt.datetime.now(dt.timezone.utc)
    timestamp = now.isoformat()
    url = record.get('itemWebUrl', '')
    item_id = legacy_id(url)
    if not item_id or not plain(record.get('title')):
        return None
    url = 'https://www.ebay.com/itm/' + item_id
    options = record.get('buyingOptions') or []
    auction = 'AUCTION' in options and 'FIXED_PRICE' not in options
    money = record.get('currentBidPrice') if auction else record.get('price')
    money = money if isinstance(money, dict) else {}
    price = amount(money.get('value'))
    currency = money.get('currency')
    if not isinstance(currency, str) or not re.fullmatch('[A-Z]{3}', currency):
        price, currency = None, None
    photos = merge_images(url, record.get('image'), record.get('additionalImages'), record.get('thumbnailImages'))
    stock, evidence = 'unknown', ''
    end = None
    if isinstance(record.get('itemEndDate'), str):
        try:
            end = dt.datetime.fromisoformat(record['itemEndDate'].replace('Z','+00:00'))
            if end.tzinfo is None:
                end = None
        except ValueError:
            pass
    ended = end is not None and end <= now
    avail = record.get('estimatedAvailabilities') or []
    statuses = [a.get('estimatedAvailabilityStatus') for a in avail if isinstance(a,dict)]
    if ended or detail and statuses and all(s in ('OUT_OF_STOCK','TEMPORARILY_UNAVAILABLE') for s in statuses):
        stock, evidence = 'out_of_stock', 'eBay Browse API: ended or unavailable'
    elif detail and 'IN_STOCK' in statuses:
        stock, evidence = 'in_stock', 'eBay Browse API: IN_STOCK'
    elif detail and not statuses and auction and end and record.get('currentBidPrice'):
        stock, evidence = 'in_stock', 'eBay Browse API: exact auction detail and future end time'
    return Item(plain(record['title']), url, 'eBay', price=price, currency=currency,
                stock=stock, checked_at=timestamp if stock!='unknown' else '',
                stock_evidence=evidence, price_type='auction_ended' if auction and ended else 'auction_current' if auction else 'asking',
                listing_checked_at=timestamp, image=photos[0] if photos else '', images=photos,
                image_checked_at=timestamp, verification_method='ebay_api')


def collect_ebay(client, config, previous=()):
    from monitor import Item, relevant
    settings = config.get('ebay_api', {})
    state = {'source':'eBay · 官方接口','kind':'official_api','status':'disabled',
             'pages_attempted':0,'pages_read':0,'discovered_links':0,'products_checked':0,
             'with_images':0,'detail_attempts':0,'available_products':0}
    if not settings.get('enabled', False):
        return [], state, []
    client_id = os.environ.get('EBAY_CLIENT_ID','').strip()
    client_secret = os.environ.get('EBAY_CLIENT_SECRET','').strip()
    if not client_id or not client_secret:
        state['status'] = 'not_configured'
        return [], state, []
    marketplace = settings.get('marketplace','EBAY_US')
    if marketplace not in MARKETS:
        state['status'] = 'invalid_config'
        return [], state, ['eBay 官方接口：marketplace 配置无效']
    state['marketplace'] = marketplace
    found, summaries, notes = {}, {}, []
    old = {r['url']:r for r in previous if legacy_id(r.get('url',''))}
    discovered_urls = set()
    state.update(detail_failures=0, unavailable_products=0, detail_errors={},
                 excluded_by_relevance=0)

    def detail_api(url, headers):
        return recover_request(client, url, headers, state, time.sleep)

    def detail_error(data):
        errors = data.get('errors', [])
        if errors:
            ids = [r.get('errorId') for r in errors if isinstance(r,dict)]
            if any(i in (11001,11003) for i in ids):
                raise UpstreamError(404,kind='item_not_found',error_ids=[i for i in ids if i in (11001,11003)])
            raise DetailResponseError('api_business_error')

    def unavailable(url, exc):
        if not isinstance(exc,UpstreamError) or exc.kind != 'item_not_found':
            return False
        row = found.get(url)
        fields = {k:old.get(url,{}).get(k) for k in Item.__dataclass_fields__ if k in old.get(url,{})}
        item = row or Item(**{**fields,'title':fields.get('title','eBay item '+legacy_id(url)),'url':url,'source':'eBay'})
        item.stock, item.link_invalid = 'out_of_stock', True
        item.stock_evidence = 'eBay Browse API: exact listing not found'
        item.checked_at = item.review_attempted_at = dt.datetime.now(dt.timezone.utc).isoformat()
        item.verification_method = 'ebay_api'
        found[url] = item
        state['unavailable_products'] += 1
        state['products_checked'] += 1
        return True
    try:
        basic = base64.b64encode((client_id+':'+client_secret).encode()).decode()
        auth = client.api('https://api.ebay.com/identity/v1/oauth2/token',
                          {'Authorization':'Basic '+basic,'Content-Type':'application/x-www-form-urlencoded'},
                          up.urlencode({'grant_type':'client_credentials','scope':'https://api.ebay.com/oauth/api_scope'}).encode())
        token = auth.get('access_token')
        if not isinstance(token,str) or not token:
            raise ValueError('Missing access token')
        headers = {'Authorization':'Bearer '+token,'X-EBAY-C-MARKETPLACE-ID':marketplace,'Accept':'application/json'}
        state['status'] = 'searched'
        limit = min(200,max(1,int(settings.get('results_per_page',100))))
        # User-supplied listings are checked independently of search ranking.
        # Canonical numeric IDs only; never fetch the supplied URL or its query.
        watch_ids = list(dict.fromkeys(i for url in settings.get('watch_urls', [])
                                      if (i := legacy_id(url))))
        state['watched_items'] = []
        for item_id in watch_ids:
            result = {'url':'https://www.ebay.com/itm/'+item_id,'status':'unverified'}
            state['watched_items'].append(result)
            state['detail_attempts'] += 1
            try:
                data = detail_api(BASE+'item/get_item_by_legacy_id?'+up.urlencode({'legacy_item_id':item_id}),headers)
                detail_error(data)
                item = parse_item(data, detail=True)
                if not item:
                    raise DetailResponseError('missing_product_fields')
                if legacy_id(item.url) != item_id:
                    raise DetailResponseError('identity_mismatch')
                result.update(title=item.title,price=item.price,currency=item.currency,
                              stock=item.stock,with_images=bool(item.images))
                found[item.url] = item
                state['products_checked'] += 1
                if relevant(item,config):
                    result['status'] = 'included'
                else:
                    result['status'] = 'excluded_by_relevance'
                    state['excluded_by_relevance'] += 1
            except Exception as exc:
                if unavailable(result['url'],exc):
                    result['status'] = 'not_found'
                    continue
                code = str(exc) if re.fullmatch(r'HTTP \d{3}',str(exc)) else type(exc).__name__
                result['error_type'] = code
                kind = exc.kind if isinstance(exc,DetailResponseError) else failure_metadata(exc)['kind']
                result['status'] = kind
                state['detail_errors'][kind] = state['detail_errors'].get(kind,0)+1
                state['detail_failures'] += 1
                if code in ('HTTP 401','HTTP 403','HTTP 429'):
                    raise
                state['status'] = 'partial'
        state['search_queries'] = []
        pending = list(QUERIES)
        page = 0
        seen_pages = {query:set() for query in pending}
        while pending:
            next_queries = []
            for query in pending:
                state['pages_attempted'] += 1
                params = {'q':query,'limit':limit,'offset':page*limit,'sort':'newlyListed',
                          'filter':'buyingOptions:{FIXED_PRICE|AUCTION}'}
                data = client.api(BASE+'item_summary/search?'+up.urlencode(params),headers)
                if data.get('errors'):
                    raise ValueError('eBay API error')
                rows = data.get('itemSummaries',[])
                if not isinstance(rows,list):
                    raise ValueError('Invalid search response')
                state['pages_read'] += 1
                state['search_queries'].append({'query':query,'offset':page*limit,
                                               'returned':len(rows),'total':data.get('total')})
                for row in rows:
                    if not isinstance(row,dict):
                        continue
                    item = parse_item(row)
                    if item and relevant(item,config):
                        found.setdefault(item.url,item)
                        discovered_urls.add(item.url)
                        rest_id = row.get('itemId')
                        if (isinstance(rest_id,str) and
                                re.fullmatch(r'v1\|' + legacy_id(item.url) + r'\|[0-9]{1,20}',rest_id)):
                            summaries.setdefault(item.url,row)
                fingerprint = tuple(str(row.get('itemId') or row.get('itemWebUrl')) for row in rows if isinstance(row,dict))
                total = data.get('total')
                more = bool(data.get('next')) or (len(rows) >= limit and
                        (not isinstance(total,int) or (page+1)*limit < total))
                if more:
                    if fingerprint in seen_pages[query]:
                        state['status'] = 'partial'
                        notes.append('eBay 官方接口重复返回同一页，无法继续该关键词：'+query)
                    elif (page+1)*limit >= 10000:
                        state['status'] = 'partial'
                        notes.append('eBay 单个查询触及服务端 10000 条结果窗口：'+query)
                    else:
                        next_queries.append(query)
                seen_pages[query].add(fingerprint)
            pending = next_queries
            page += 1
        # First refresh stock on current search hits. Reserve a share of detail calls
        # for older listings even when newer results fill the entire first page.
        current = [url for url in found if legacy_id(url) not in watch_ids and found[url].stock != 'out_of_stock']
        historical = [url for url in old if url not in found and legacy_id(url) not in watch_ids
                      and old[url].get('stock') != 'out_of_stock']
        def order(url):
            row = old.get(url, {})
            return row.get('stock') != 'in_stock', row.get('review_attempted_at', '')
        current.sort(key=order)
        historical.sort(key=order)
        total = len(current)+len(historical)
        # Interleave stored listings with current search hits so both advance when a source is slow.
        urls = []
        for index in range(max((len(current)+3)//4, len(historical))):
            urls.extend(current[index*4:index*4+4])
            urls.extend(historical[index:index+1])
        state['details_deferred'] = total-len(urls)
        for index, url in enumerate(urls):
            state['detail_attempts'] += 1
            item_id = legacy_id(url)
            summary = summaries.get(url)
            attempt_time = dt.datetime.now(dt.timezone.utc).isoformat()
            if url not in found and old[url].get('title'):
                fields = {key: old[url][key] for key in Item.__dataclass_fields__ if key in old[url]}
                found[url] = Item(**{**fields, 'stock':'unknown', 'stock_evidence':'', 'verification_method':'ebay_api'})
            if url in found:
                found[url].review_attempted_at = attempt_time
            try:
                if summary:
                    rest_id = summary['itemId']
                    data = detail_api(BASE+'item/'+up.quote(rest_id,safe='')+'?fieldgroups=COMPACT',headers)
                    detail_error(data)
                    if data.get('itemId') != rest_id:
                        raise DetailResponseError('identity_mismatch')
                    data = {**summary, **data, 'estimatedAvailabilities':data.get('estimatedAvailabilities')}
                else:
                    data = detail_api(BASE+'item/get_item_by_legacy_id?'+up.urlencode({'legacy_item_id':item_id}),headers)
                detail_error(data)
                item = parse_item(data, detail=True)
                if not item:
                    raise DetailResponseError('missing_product_fields')
                if legacy_id(item.url) != item_id:
                    raise DetailResponseError('identity_mismatch')
                if not relevant(item,config):
                    state['excluded_by_relevance'] += 1
                    # Keep the fresh exact-listing observation for tracked history,
                    # especially sold stock; publishing still applies relevance.
                    item.review_attempted_at = attempt_time
                    found[url] = item
                    state['products_checked'] += 1
                    continue
                if item.url in found:
                    item.images=merge_images(item.url,item.images,found[item.url].images)
                    item.image=item.images[0] if item.images else ''
                item.review_attempted_at = attempt_time
                found[item.url]=item
                state['products_checked']+=1
            except Exception as exc:
                if unavailable(url,exc):
                    continue
                kind = exc.kind if isinstance(exc,DetailResponseError) else 'invalid_response' if isinstance(exc,ValueError) else failure_metadata(exc)['kind']
                state['detail_errors'][kind] = state['detail_errors'].get(kind,0)+1
                state['detail_failures'] += 1
                if str(exc) in ('HTTP 401','HTTP 403','HTTP 429'):
                    state['details_deferred'] += len(urls)-index-1
                    raise
                state['status']='partial'
    except Exception as exc:
        code = str(exc) if re.fullmatch(r'HTTP \d{3}',str(exc)) else type(exc).__name__
        state['status']='partial' if state['pages_read'] else 'failed'
        state['error_type']=code
        state['failure']=failure_metadata(exc)
        notes.append('eBay：'+failure_hint(exc))
        notes.append('eBay 官方接口未完成（'+code+'）；未核验商品保留在历史候选中，不作为本轮在售发布。')
    # Retain every historical candidate without silently falling back to denied HTML.
    for url,row in old.items():
        if url not in found and row.get('title') and row.get('stock') != 'out_of_stock':
            fields = {k:row[k] for k in Item.__dataclass_fields__ if k in row}
            found[url] = Item(**{'title':'eBay item '+legacy_id(url),'source':'eBay',**fields,'url':url,'stock':'unknown','stock_evidence':'',
                                 'verification_method':'ebay_api','review_attempted_at':''})
    state['discovered_links']=len(discovered_urls)
    state['candidate_links']=len(found)
    if state['detail_failures']:
        notes.append(f"eBay：{state['detail_failures']} 件详情未核验，错误分类见 detail_errors。")
    if state.get('details_deferred'):
        notes.append(f"eBay：{state['details_deferred']} 件未完成官方库存核验。")
    state['with_images']=sum(bool(i.image) for i in found.values())
    state['available_products']=sum(i.stock=='in_stock' for i in found.values())
    state['unverified_products']=sum(i.stock=='unknown' for i in found.values())
    if state['unverified_products'] and state['status'] == 'searched':
        state['status'] = 'partial'
    return list(found.values()),state,notes
