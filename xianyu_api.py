"""Read-only Xianyu discovery via the subscribed RapidAPI endpoint."""
import datetime as dt
import json
import os
import re
import time
from urllib.parse import urlencode, urlsplit, parse_qs

from product_images import merge_images
from upstream import failure_metadata, failure_hint, header

HOST = 'goofish-xianyu-api.p.rapidapi.com'
BASE = 'https://' + HOST + '/api/xianyu'
SOURCE = '闲鱼'
CN = dt.timezone(dt.timedelta(hours=8))


def identity(value):
    value = str(value)
    return value if re.fullmatch(r'[0-9]{10,16}', value) else None


def listing_id(url):
    parts = urlsplit(url)
    if parts.scheme == 'https' and parts.netloc == 'www.goofish.com' and parts.path == '/item':
        return identity(parse_qs(parts.query).get('id', [''])[0])


def reserve(conn, kind, now):
    """Record attempts without imposing monthly quotas or cooldown periods."""
    conn.execute('CREATE TABLE IF NOT EXISTS xianyu_usage (kind TEXT, started TEXT)')
    conn.execute('INSERT INTO xianyu_usage VALUES (?, ?)', (kind, now.isoformat()))
    conn.commit()
    return None


def record(value, *path):
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


def parse_search(payload, now):
    from monitor import Item, amount, plain

    rows = record(payload, 'data').get('resultList')
    if not isinstance(rows, list):
        raise ValueError('Missing Xianyu result list')
    items = {}
    for row in rows:
        main = record(row, 'data', 'item', 'main')
        card = record(main, 'exContent')
        item_id = identity(card.get('itemId'))
        title = plain(card.get('title'))
        if not item_id or not title:
            continue
        url = 'https://www.goofish.com/item?id=' + item_id
        args = record(main, 'clickParam', 'args')
        price = None
        if identity(args.get('id') or args.get('item_id')) == item_id:
            price = amount(args.get('displayPrice')) or amount(args.get('price'))
        detail = record(card, 'detailParams')
        if price is None and identity(detail.get('itemId')) == item_id:
            price = amount(detail.get('soldPrice'))
        photos = merge_images(url, card.get('picUrl'))
        items.setdefault(item_id, Item(title, url, SOURCE, price, 'CNY' if price else None,
                                       image=photos[0] if photos else '', images=photos,
                                       listing_checked_at=now.isoformat(),
                                       image_checked_at=now.isoformat() if photos else ''))
    return items


def parse_detail(payload, expected_id, now):
    from monitor import Item, amount, plain

    row = record(payload, 'data', 'itemDO')
    if identity(row.get('itemId')) != expected_id or not plain(row.get('title')):
        return None
    status, label = str(row.get('itemStatus')), plain(row.get('itemStatusStr'))
    # Do not infer sold status from the price, seller recommendations, or fetch failures.
    stock = ('in_stock' if status == '0' and label in ('在线', '在售') else
             'out_of_stock' if status == '1' and label not in ('在线', '在售') else 'unknown')
    price = amount(row.get('soldPrice')) if stock != 'out_of_stock' else None
    raw_photos = row.get('imageInfos')
    photo_fields = []
    if isinstance(raw_photos, list):
        for entry in raw_photos:
            if isinstance(entry, dict):
                photo_fields.extend(entry.get(k) for k in ('url', 'picUrl', 'imageUrl'))
            elif isinstance(entry, str):
                photo_fields.append(entry)
    url = 'https://www.goofish.com/item?id=' + expected_id
    photos = merge_images(url, photo_fields)
    return Item(plain(row['title']), url, SOURCE, price, 'CNY' if price else None, stock,
                image=photos[0] if photos else '', images=photos,
                checked_at=now.isoformat() if stock != 'unknown' else '',
                stock_evidence='Xianyu itemDO status via RapidAPI' if stock != 'unknown' else '',
                listing_checked_at=now.isoformat(),
                image_checked_at=now.isoformat() if photos else '')


def collect_xianyu(client, config, conn, history):
    from monitor import relevant

    settings = config.get('xianyu_api', {})
    state = {'source': '闲鱼 · RapidAPI', 'kind': 'marketplace_api', 'status': 'disabled',
             'products_checked': 0, 'pages_read': 0, 'detail_attempts': 0, 'requests': 0}
    if not settings.get('enabled'):
        return [], state, []
    key = os.environ.get('RAPIDAPI_KEY', '').strip()
    if not key:
        state['status'] = 'not_configured'
        return [], state, []
    now = dt.datetime.now(CN)
    def request(path, params):
        reserve(conn, 'search' if 'search-item-list' in path else 'detail', dt.datetime.now(CN))
        state['requests'] += 1
        raw, response_headers = client.raw(
            BASE + path + '?' + urlencode(params),
            {'Accept': 'application/json', 'X-RapidAPI-Host': HOST, 'X-RapidAPI-Key': key},
            redirects=0)
        left = header(response_headers,'x-ratelimit-requests-remaining')
        if str(left).isdigit():
            state['requests_remaining'] = int(left)
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get('data'), dict):
            raise ValueError('No Xianyu data')
        return payload

    found, notes = {}, []
    previous = {i: row for row in history if (i := listing_id(row.get('url', '')))}
    keywords = list(dict.fromkeys(settings.get('keywords') or
                    [str(settings.get('keyword') or 'Marmit 哥斯拉')] +
                    [brand['en']+' 哥斯拉' for brand in config['brands']]))
    state['keywords'] = keywords
    state['status'] = 'searched'
    try:
        for keyword in keywords:
            page, seen_pages = 1, set()
            while True:
                payload = request('/search-item-list/v1', {'keyword': keyword, 'page': page})
                discovered = parse_search(payload, dt.datetime.now(CN))
                state['pages_read'] += 1
                if not discovered:
                    break
                fingerprint = tuple(sorted(discovered))
                if fingerprint in seen_pages:
                    state['status'] = 'partial'
                    notes.append('闲鱼：接口重复返回同一页，无法继续该关键词：'+keyword)
                    break
                seen_pages.add(fingerprint)
                for item_id,item in discovered.items():
                    if relevant(item,config):
                        found.setdefault(item_id,item)
                if payload['data'].get('hasNextPage') is False:
                    break
                page += 1
        state['discovered_links'] = len(found)
    except Exception as exc:
        error = str(exc) if re.fullmatch(r'HTTP \d{3}', str(exc)) or str(exc) == 'Provider quota exhausted' else type(exc).__name__
        state.update(status='partial' if state['pages_read'] else 'failed', error_type=error)
        state['failure'] = failure_metadata(exc)
        notes.append('闲鱼搜索未完成（'+error+'），不能视为市场无货。')
        notes.append('闲鱼：'+failure_hint(exc))
    watch = identity(settings.get('watch_item_id'))
    candidates = list(dict.fromkeys(([watch] if watch else []) + list(found) + list(previous)))
    if state.get('error_type') in ('HTTP 401','HTTP 403','HTTP 429'):
        state['details_deferred'] = len(candidates)
        state['with_images'] = sum(bool(i.image) for i in found.values())
        return list(found.values()), state, notes
    for index,detail_id in enumerate(candidates):
        state['detail_attempts'] += 1
        try:
            payload = request('/get-item-detail/v1', {'itemId': detail_id})
            item = parse_detail(payload, detail_id, dt.datetime.now(CN))
            if not item:
                raise ValueError('Xianyu detail identity mismatch')
            if relevant(item, config) or detail_id in previous:
                if detail_id in found:
                    seed = found[detail_id]
                    item.images = merge_images(item.url, item.images, seed.images)
                    item.image = item.images[0] if item.images else ''
                    if item.price is None and item.stock != 'out_of_stock':
                        item.price, item.currency = seed.price, seed.currency
                found[detail_id] = item
                state['details_verified'] = state.get('details_verified',0) + int(item.stock != 'unknown')
        except Exception as exc:
            error = str(exc) if re.fullmatch(r'HTTP \d{3}', str(exc)) or str(exc) == 'Provider quota exhausted' else type(exc).__name__
            state['status'] = 'partial'
            state['failure'] = failure_metadata(exc)
            notes.append('闲鱼详情未核验（'+error+'）：'+detail_id)
            if error in ('HTTP 401','HTTP 403','HTTP 429','Provider quota exhausted'):
                state['details_deferred'] = len(candidates)-index
                break
    state.update(products_checked=len(found), with_images=sum(bool(i.image) for i in found.values()))
    return list(found.values()), state, notes
