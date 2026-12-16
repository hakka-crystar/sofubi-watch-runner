"""Parse public marketplace HTML, including browser-rendered pages. No private APIs."""
from html.parser import HTMLParser
import html
import ipaddress
import json
import re
import unicodedata
import urllib.parse as up


MANDARAKE_HOST = 'order.mandarake.co.jp'
MANDARAKE_LIST = '/order/listPage/list'
MANDARAKE_DETAIL = '/order/detailPage/item'


def visible_text(content):
    class Text(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts, self.ignored = [], 0
        def handle_starttag(self, tag, attrs):
            if tag in ('script','style','template'):
                self.ignored += 1
        def handle_endtag(self, tag):
            if tag in ('script','style','template'):
                self.ignored = max(0,self.ignored-1)
        def handle_data(self, text):
            if not self.ignored:
                self.parts.append(text)
    page = Text(); page.feed(content)
    return re.sub(r'\s+',' ',' '.join(page.parts)).strip()


def native_result_state(platform, content, records, total, page_url=None):
    if platform == 'yahoo' and yahoo_rewritten_search(content):
        return 'rewritten'
    if records:
        return 'parsed'
    if platform == 'yahoo' and page_url and isinstance(total,int):
        offset = up.parse_qs(up.urlsplit(page_url).query).get('b',['1'])[0]
        if offset.isdigit() and int(offset) > total:
            # Live totals can shrink during pagination as auctions end. A valid
            # listing response beyond the new total is an exhausted result window.
            page = NativePage(); page.feed(content)
            try:
                listing = page.initial['props']['pageProps']['initialState']['search']['items']['listing']
                if isinstance(listing['items'],list) and not listing['items']:
                    return 'exhausted'
            except (KeyError,TypeError):
                pass
    text = visible_text(content)
    if total == 0 or re.search(r'no (?:items|results|products) (?:were )?found|該当する商品は(?:ありません|見つかりません)|検索結果(?:は)?\s*0\s*件',text,re.I):
        return 'empty'
    return 'unrecognized'


def yahoo_rewritten_search(content, page=None):
    """An explicitly rewritten vector recommendation is not an exact search page."""
    if page is None:
        page = NativePage(); page.feed(content)
    try:
        listing = page.initial['props']['pageProps']['initialState']['search']['items']['listing']
        return (listing.get('metadata',{}).get('isVectorSearch') is True
                and 'VECTOR_SEARCH' in listing.get('rewriteQueryTypes',[]))
    except (KeyError,TypeError,AttributeError):
        return False


def paypay_no_exact_results(content, page=None):
    if page is None:
        page = NativePage(); page.feed(content)
    try:
        search = page.initial['props']['initialState']['searchState']['search']
        result = search['result']
        if isinstance(result.get('items'),list) and result.get('totalResultsAvailable') == 0:
            return True
        rewritten = result.get('metadata',{}).get('retriedWithVectorSearch') is True
        return rewritten and '一致する商品が見つからなかったため' in visible_text(content)
    except (KeyError,TypeError,AttributeError):
        return False


def mandarake_item_url(url):
    parts = up.urlsplit(url)
    if (parts.scheme != 'https' or parts.netloc.lower() != MANDARAKE_HOST
            or parts.path.rstrip('/') != MANDARAKE_DETAIL):
        return None
    codes = up.parse_qs(parts.query).get('itemCode', [])
    if len(codes) == 1 and re.fullmatch(r'[0-9]{1,15}', codes[0]):
        return f'https://{MANDARAKE_HOST}{MANDARAKE_DETAIL}?itemCode={codes[0]}&lang=en'
    return None


def safe_image_url(page_url, *candidates):
    """Use a real HTTPS URL from the response; skip invalid candidates, never guess paths."""
    for candidate in candidates:
        if isinstance(candidate, dict):
            candidate = candidate.get('contentUrl') or candidate.get('url') or ''
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        try:
            value = html.unescape(candidate.strip())
            if re.search(r'[{}\s]', value):
                continue
            resolved = up.urljoin(page_url, value)
            parts = up.urlsplit(resolved)
            if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
                    or parts.port not in (None, 443)):
                continue
            hostname=parts.hostname.lower()
            if hostname in ('localhost','localhost.localdomain') or hostname.endswith(('.local','.localhost','.internal')):
                continue
            try:
                if not ipaddress.ip_address(hostname).is_global:
                    continue
            except ValueError:
                if '.' not in hostname:
                    continue
            if re.search(r'(?:^|/)(?:placeholder|transparent|spacer|blank|no_photo|no[-_]?image)(?:[._/-]|$)', parts.path, re.I):
                continue
            # Undo a precisely identified legacy canonicalizer artifact only.
            # Do not strip arbitrary query parameters or alter signed URLs.
            page=up.urlsplit(page_url)
            identity=re.fullmatch(r'/item/(m\d+)/?',page.path)
            if (page.hostname=='jp.mercari.com' and identity and hostname=='static.mercdn.net'
                    and re.search(r'/'+re.escape(identity[1])+r'_\d+\.jpg$',parts.path)
                    and re.fullmatch(r'\d{10}=',parts.query)):
                resolved=resolved[:-1]
            return resolved
        except (ValueError, TypeError):
            continue
    return ''


class NativePage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.anchors, self.anchor, self.script, self.initial = [], None, None, None

    def handle_starttag(self, tag, attrs):
        attrs = {key: value or '' for key, value in attrs}
        if tag == 'a':
            self.anchor = {'url':attrs.get('href',''), 'parts':[], 'title':'', 'image':'', 'images':[]}
        if tag == 'img' and self.anchor is not None:
            self.anchor['title'] = attrs.get('alt','').removesuffix('のサムネイル').strip()
            candidates = [attrs.get(key, '') for key in ('data-src', 'data-lazy-src', 'data-original')]
            for key in ('data-srcset', 'srcset'):
                candidates.extend(part.strip().split()[0] for part in reversed(attrs.get(key, '').split(',')) if part.strip())
            candidates.append(attrs.get('src', ''))
            self.anchor['images'].extend(candidates)
        if tag == 'script' and attrs.get('id') == '__NEXT_DATA__' and attrs.get('type') == 'application/json':
            self.script = []

    def handle_data(self, value):
        if self.anchor is not None:
            self.anchor['parts'].append(value)
        if self.script is not None:
            self.script.append(value)

    def handle_endtag(self, tag):
        if tag == 'a' and self.anchor is not None:
            self.anchors.append(self.anchor)
            self.anchor = None
        if tag == 'script' and self.script is not None:
            try:
                self.initial = json.loads(''.join(self.script))
            except (TypeError, ValueError):
                pass
            self.script = None


class MandarakePage(NativePage):
    """Mandarake renders separate title and image links within one data-itemidx card."""
    VOID = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}
    FIELDS = {'title', 'price', 'stock', 'soldout'}

    def __init__(self, page_url):
        super().__init__()
        self.page_url, self.stack, self.cards, self.card = page_url, [], [], None

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        a = {key: value or '' for key, value in attrs}
        classes = set(a.get('class', '').split())
        root = (not self.card and 'block' in classes and re.fullmatch(r'[0-9]{1,15}', a.get('data-itemidx', '')))
        if root:
            self.card = {'id':a['data-itemidx'], 'links':[], 'cart':False,
                         **{field:[] for field in self.FIELDS}}
        if self.card and tag == 'a' and 'addbasket' in classes:
            if (a.get('data-index') == self.card['id'] and 'disabled' not in a
                    and a.get('aria-disabled') != 'true'):
                self.card['cart'] = True
        if tag not in self.VOID:
            self.stack.append((tag, root, classes & self.FIELDS))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_data(self, value):
        if self.card and value.strip() and not any(tag in ('script','style') for tag, _, _ in self.stack):
            for field in set().union(*(fields for _, _, fields in self.stack)):
                self.card[field].append(value.strip())
        super().handle_data(value)

    def handle_endtag(self, tag):
        anchor = self.anchor if tag == 'a' else None
        super().handle_endtag(tag)
        if self.card and anchor is not None:
            self.card['links'].append(anchor)
        for i in range(len(self.stack)-1, -1, -1):
            if self.stack[i][0] == tag:
                if any(root for _, root, _ in self.stack[i:]):
                    self.cards.append(self.card)
                    self.card = None
                del self.stack[i:]
                break

    def records(self):
        for card in self.cards:
            url = mandarake_item_url(f'https://{MANDARAKE_HOST}{MANDARAKE_DETAIL}?itemCode={card["id"]}')
            anchors = [a for a in card['links'] if mandarake_item_url(up.urljoin(self.page_url,a['url'])) == url]
            title = ' '.join(card['title']) or next((a['title'] for a in anchors if a['title']), '')
            if not anchors or not title:
                continue
            price_text = unicodedata.normalize('NFKC', ' '.join(card['price']))
            price = re.search(r'(?:[¥￥]\s*([0-9,]+)|([0-9,]+)\s*(?:yen\b|円|JPY\b))', price_text, re.I)
            stock_text = ' '.join(card['stock'] + card['soldout'])
            if card['soldout'] or re.search(r'sold\s*out|out\s*of\s*stock|売り切れ|売切|品切れ|在庫なし', stock_text, re.I):
                stock = 'out_of_stock'
            elif card['cart'] and not re.search(r'store\s*front|店頭|check required|要確認', stock_text, re.I):
                stock = 'in_stock'
            else:
                stock = 'unknown'
            yield {'url':url, 'title':title, 'currency':'JPY',
                   'price':(price[1] or price[2]) if price else None, 'stock':stock,
                   'image':safe_image_url(self.page_url, *(img for a in anchors for img in a['images']))}

    def next_page(self):
        current = up.urlsplit(self.page_url)
        filters = up.parse_qs(current.query)
        raw_page = filters.pop('page', ['1'])[0]
        if not re.fullmatch(r'[0-9]{1,8}', raw_page):
            return None
        page = int(raw_page)
        for a in self.anchors:
            url = up.urljoin(self.page_url, a['url'])
            parts = up.urlsplit(url)
            query = up.parse_qs(parts.query)
            target = query.pop('page', [])
            if (parts.scheme == 'https' and parts.netloc == MANDARAKE_HOST
                    and parts.path == MANDARAKE_LIST and query == filters
                    and target == [str(page+1)]):
                return up.urlunsplit(parts._replace(fragment=''))
        return None


def parse_native(platform, content, page_url):
    if platform == 'mandarake':
        page = MandarakePage(page_url); page.feed(content)
        count = re.search(r'(?:Search result:\s*|検索結果\s*)([0-9,]+)',visible_text(content),re.I)
        total = int(count[1].replace(',','')) if count else None
        return list(page.records()), page.next_page(), total
    page = NativePage(); page.feed(content)
    items, next_url, total = [], None, None
    if platform == 'paypay':
        # Yahoo may return HTTP 404 with thousands of vector recommendations after
        # an exact query has no matches. Those are not matches and must not be paged.
        if paypay_no_exact_results(content,page):
            return [], None, 0
        try:
            result = page.initial['props']['initialState']['searchState']['search']['result']
            records = result['items']
            total = int(result['totalResultsAvailable'])
            offset = int(result['offset'])
        except (KeyError, TypeError, ValueError):
            return [], None, None
        for record in records:
            identity = str(record.get('id', ''))
            if not re.fullmatch(r'[a-zA-Z][0-9]{8,14}', identity):
                continue
            items.append({'url':'https://paypayfleamarket.yahoo.co.jp/item/'+identity,
                          'title':record.get('title',''), 'image':record.get('thumbnailImageUrl',''),
                          'price':record.get('price'), 'currency':'JPY'})
        if records and offset+len(records) < total:
            parts = up.urlsplit(page_url)
            query = dict(up.parse_qsl(parts.query))
            current = query.get('page', '1')
            if re.fullmatch(r'[0-9]{1,8}', current):
                query['page'] = str(int(current)+1)
                next_url = up.urlunsplit((parts.scheme,parts.netloc,parts.path,up.urlencode(query),''))
    elif platform == 'yahoo':
        if yahoo_rewritten_search(content,page):
            return [], None, 0
        try:
            listing = page.initial['props']['pageProps']['initialState']['search']['items']['listing']
            records = listing['items']
            total = int(listing['totalResultsAvailable'])
        except (KeyError, TypeError, ValueError):
            records = []
        for record in records:
            identity = str(record.get('auctionId', ''))
            if not re.fullmatch('[a-zA-Z0-9]+', identity):
                continue
            items.append({'url':'https://auctions.yahoo.co.jp/jp/auction/'+identity,
                          'title':record.get('title',''), 'image':record.get('imageUrl',''),
                          'price':record.get('price'), 'currency':'JPY'})
        if records and total is not None:
            parts = up.urlsplit(page_url); query = dict(up.parse_qsl(parts.query))
            offset = int(query.get('b','1'))
            # Use the response's declared page width, not the number of cards
            # remaining after source-side filtering (which can be much smaller).
            width = listing.get('metadata',{}).get('limit')
            width = int(width) if str(width).isdigit() and int(width)>0 else len(records)
            if offset + width <= total:
                query['b'] = str(offset+width)
                next_url = up.urlunsplit((parts.scheme,parts.netloc,parts.path,up.urlencode(query),''))
    elif platform == 'mercari':
        # Image URLs can be in the server-delivered hydration text while <img> is lazy.
        # Read only URLs actually present in this response; never invent thumbnail paths.
        images = {}
        for image in re.findall(r'https://static\.mercdn\.net/[^"\\<>\s]+', content):
            identity = re.search(r'/(m\d+)_1\.', image)
            if identity:
                images.setdefault(identity[1],html.unescape(image))
        for anchor in page.anchors:
            text = re.sub(r'\s+',' ', ' '.join(anchor['parts'])).strip()
            url = up.urljoin(page_url, anchor['url'])
            parts = up.urlsplit(url)
            if parts.hostname != 'jp.mercari.com':
                continue
            if re.fullmatch(r'/(?:item/m\d+|shops/product/[^/]+)/?',parts.path):
                price = re.search(r'[¥￥]\s*([\d,]+)',text)
                items.append({'url':url, 'title':anchor['title'] or text,
                              'image':safe_image_url(page_url, *anchor['images'], images.get(parts.path.rsplit('/',1)[-1],'')),
                              'price':price[1] if price else None,'currency':'JPY'})
            elif parts.path == '/search' and text in ('次へ','次のページ','Next'):
                # Only follow the rendered next page with the same keyword, not recommendations.
                def filters(value):
                    return {k:v for k,v in up.parse_qs(value).items() if k not in ('page_token','page')}
                if (parts.scheme == 'https' and filters(parts.query) == filters(up.urlsplit(page_url).query)
                        and up.parse_qs(parts.query) != up.parse_qs(up.urlsplit(page_url).query)):
                    next_url = url
    # Browser-rendered virtualized lists may repeat an already observed card.
    return list({item['url']: item for item in items}.values()), next_url, total
