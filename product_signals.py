"""Read public product metadata and visible stock controls, without executing scripts."""
from html.parser import HTMLParser
import re


class MandarakeDetailFields(HTMLParser):
    """Primary price rows and visible purchase controls; never related copies."""
    VOID = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}

    def __init__(self, expected_id=None):
        super().__init__(convert_charrefs=True)
        self.row, self.cell, self.fields, self.stack = [], None, {}, []
        self.expected_id, self.webshop_cart, self.operate = expected_id, False, []

    def handle_starttag(self, tag, attrs):
        attrs = {key:value or '' for key,value in attrs}
        classes = set(attrs.get('class','').split())
        ignored = bool(self.stack and self.stack[-1][2]) or tag in ('script','style','template','noscript') or 'hidden' in attrs or attrs.get('aria-hidden') == 'true' or bool(re.search(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)', attrs.get('style',''), re.I))
        primary = any({'entry','detail'} <= c for _,c,_ in self.stack) and any('detail_panel' in c for _,c,_ in self.stack)
        operate = primary and any('operate' in c for _,c,_ in self.stack)
        if (operate and tag == 'input' and attrs.get('id') == 'addbasket'
                and self.expected_id and attrs.get('data-index') == self.expected_id
                and attrs.get('data-shoptype') == 'webshop' and 'disabled' not in attrs):
            self.webshop_cart = True
        if tag == 'tr':
            self.row = []
        elif tag in ('td','th'):
            self.cell = []
        if tag not in self.VOID:
            self.stack.append((tag,classes,ignored))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag,attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_data(self, text):
        if self.stack and self.stack[-1][2]:
            return
        if self.cell is not None:
            self.cell.append(text)
        if (any({'entry','detail'} <= c for _,c,_ in self.stack)
                and any('detail_panel' in c for _,c,_ in self.stack)
                and any('operate' in c for _,c,_ in self.stack)):
            self.operate.append(text)

    def handle_endtag(self, tag):
        if tag in ('td','th') and self.cell is not None:
            self.row.append(re.sub(r'\s+',' ',' '.join(self.cell)).strip())
            self.cell = None
        elif tag == 'tr' and len(self.row) >= 2:
            label = self.row[0].strip().lower()
            if label in ('price','価格','item information','商品情報'):
                self.fields.setdefault(label,' '.join(self.row[1:]))
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def result(self):
        price_text = self.fields.get('price',self.fields.get('価格',''))
        match = re.search(r'(?:[¥￥]\s*([0-9,]+)|([0-9,]+)\s*(?:yen\b|円|JPY\b))',price_text,re.I)
        stock_text = self.fields.get('item information',self.fields.get('商品情報',''))
        operate = re.sub(r'\s+',' ',' '.join(self.operate)).strip()
        sold = r'sold\s*out|out\s*of\s*stock|売り切れ|品切れ'
        stock, reason = 'unknown', ''
        if re.search(sold,operate,re.I) or re.match(r'\s*(?:'+sold+')',stock_text,re.I):
            stock = 'out_of_stock'
        elif re.match(r'\s*(?:in\s*stock\b|在庫あり)',stock_text,re.I):
            stock = 'in_stock'
        elif re.search(r'store\s*front|店頭|在庫確認',stock_text+' '+operate,re.I):
            reason = 'store_front_confirmation'
        elif self.webshop_cart and re.search(r'add\s*to\s*cart|カートに入れる',operate,re.I):
            stock = 'in_stock'
        return {'price':(match[1] or match[2]) if match else None,'stock':stock,'reason':reason}


class ProductSignals(HTMLParser):
    VOID = {'meta', 'link', 'img', 'input', 'br', 'hr', 'source', 'area', 'base', 'wbr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.regions, self.visible, self.meta, self.notices = [], [], [], {}, []

    def handle_starttag(self, tag, attrs):
        a = {key: value or '' for key, value in attrs}
        if tag == 'meta':
            self.meta.setdefault(a.get('property', a.get('name', '')).lower(), a.get('content', ''))
        classes = a.get('class', '')
        identity = ' '.join([classes, a.get('id', ''), a.get('data-testid', '')])
        inherited = bool(self.stack and self.stack[-1]['ignore'])
        ignore = inherited or 'hidden' in a or a.get('aria-hidden') == 'true' or tag in ('script', 'style', 'nav', 'footer', 'aside', 'template', 'noscript') or bool(
            re.search(r'(?:^|[ _-])(?:related|recommendations?|upsells?|cross-sells?|description)(?:[ _-]|$)', identity, re.I))
        signal = bool(re.search(r'(?:^|[ _-])(?:stock|availability|sold-out|checkout-button|purchase-button|buy-button)(?:[ _-]|$)', identity, re.I))
        purchase = (tag in ('button', 'input') and (a.get('name') == 'add-to-cart' or
            bool(re.search(r'(?:single_add_to_cart_button|add-to-cart)', identity)))) or bool(
            re.search(r'(?:checkout-button|purchase-button)', a.get('data-testid', '')))
        disabled = 'disabled' in a or a.get('aria-disabled') == 'true'
        if disabled:
            for parent in self.stack:
                if parent['purchase']:
                    parent['disabled'] = True
        notice = tag in ('h1', 'title') or a.get('role') == 'alert' or bool(re.search(r'not[-_]?found|error[-_]?message',identity,re.I))
        node = {'tag': tag, 'ignore': ignore, 'signal': signal, 'purchase': purchase, 'notice': notice,
                'disabled': disabled, 'text': [], 'classes': classes}
        if not ignore and signal and re.search(r'out[-_ ]of[-_ ]stock|sold[-_ ]out', classes, re.I):
            self.regions.append(('out_of_stock', 'visible sold-out indicator'))
        if tag not in self.VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_data(self, text):
        if self.stack and self.stack[-1]['ignore']:
            return
        self.visible.append(text)
        for node in self.stack:
            if not node['ignore'] and (node['signal'] or node['purchase'] or node['notice'] or node['tag'] == 'button'):
                node['text'].append(text)

    def handle_endtag(self, tag):
        index = next((i for i in range(len(self.stack)-1, -1, -1) if self.stack[i]['tag'] == tag), None)
        if index is None:
            return
        closed, self.stack = self.stack[index:], self.stack[:index]
        for node in closed:
            if node['ignore']:
                continue
            text = re.sub(r'\s+', ' ', ' '.join(node['text'])).strip()
            if node['notice'] and text:
                self.notices.append(text)
            if node['tag'] == 'button' and re.fullmatch(r'sold\s*out|売り切れました|売り切れ|在庫なし',text,re.I):
                self.regions.append(('out_of_stock', 'visible sold-out button'))
            if not (node['signal'] or node['purchase']):
                continue
            if re.search(r'sold\s*out|out\s*of\s*stock|売り切れ|売切|品切れ|在庫なし|在庫切れ|販売終了', text, re.I):
                self.regions.append(('out_of_stock', 'visible sold-out control'))
            elif re.search(r'pre[ -]?order|予約販売|予約受付|受注生産', text, re.I):
                self.regions.append(('preorder', 'visible preorder control'))
            elif not node['disabled'] and (re.search(r'\bin\s*stock\b|在庫あり', text, re.I) or
                    node['purchase'] and re.search(r'add\s*to\s*cart|カートに入れる|購入手続きへ|購入する|入札する', text, re.I)):
                self.regions.append(('in_stock', 'enabled purchase control'))

    def stock(self, host):
        visible = re.sub(r'\s+', ' ', ' '.join(self.visible))
        if host == 'auctions.yahoo.co.jp' and re.search(r'このオークションは終了しています|このオークションは取り消されました', visible):
            return 'out_of_stock', 'auction ended on product page'
        if (host == 'ebay.com' or host.endswith('.ebay.com')) and re.search(r'this listing (?:sold|has ended|was ended)|this item is no longer available', visible, re.I):
            return 'out_of_stock', 'listing ended on product page'
        for status in ('out_of_stock', 'preorder', 'in_stock'):
            found = next((e for s, e in self.regions if s == status), None)
            if found:
                return status, found
        return None, ''

    def missing(self):
        return any(re.search(
            r'^(?:404(?:\s*[-|:]\s*|\s+)(?:not found|page not found)|404|(?:page|product|item) not found'
            r'|(?:this (?:item|listing) has been (?:removed|deleted))'
            r'|(?:お探しの)?(?:商品|ページ)が見つかりません(?:でした)?|この商品は削除されました'
            r'|この商品は存在しません)(?:\s*[。.!]?\s*(?:[|｜–—].*)?)$', notice, re.I)
            for notice in self.notices)
