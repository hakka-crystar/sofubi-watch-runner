"""Render public marketplace pages with a standard, anonymous Chromium session.

No login, purchase actions, fingerprint changes, proxy rotation or private API calls.
The caller checks robots before this reader is used.
"""
import re
import time
import urllib.parse as up


def supported(url):
    parts = up.urlsplit(url)
    if parts.scheme != 'https' or parts.username or parts.password or parts.port not in (None, 443):
        return False
    if parts.hostname == 'jp.mercari.com':
        return parts.path == '/search' or bool(re.fullmatch(r'/(?:item/m\d+|shops/product/[^/]+)/?', parts.path))
    return parts.hostname == 'order.mandarake.co.jp' and parts.path in (
        '/order/listPage/list', '/order/detailPage/item')


class BrowserPages:
    def __init__(self):
        self.driver = self.browser = self.context = self.tab = None
        self.mandarake_ready = False
        self.blocked = {}
        self.search_tabs = {}

    def _start(self):
        if self.tab is None:
            from playwright.sync_api import sync_playwright
            self.driver = sync_playwright().start()
            self.browser = self.driver.chromium.launch(headless=True)
            self.context = self.browser.new_context()
            # Product URLs and galleries are read from DOM/JSON. Downloading the
            # actual photo/font/video bytes adds traffic but no stock evidence.
            self.context.route('**/*', lambda route: route.abort()
                               if route.request.resource_type in ('image', 'font', 'media')
                               else route.continue_())
            self.tab = self.context.new_page()

    def read(self, url, deadline, timeout):
        if not supported(url):
            raise ValueError('Unsupported browser-rendered source URL')
        self._start()
        from playwright.sync_api import TimeoutError as BrowserTimeout
        end = time.monotonic() + max(timeout, 20)
        def milliseconds():
            remaining = int((end - time.monotonic()) * 1000)
            if remaining <= 0:
                raise RuntimeError('Browser source request timed out')
            return remaining
        host = up.urlsplit(url).hostname
        parts = up.urlsplit(url)
        tab = self.tab
        if host == 'jp.mercari.com' and parts.path == '/search':
            # Keep each keyword's public navigation state. Direct requests to a
            # page_token URL can return page one; the rendered Next link runs the
            # site's normal client-side pagination instead.
            filters = tuple(sorted((k,v) for k,v in up.parse_qsl(parts.query) if k not in ('page_token','page')))
            if filters not in self.search_tabs:
                self.search_tabs[filters] = self.context.new_page()
            tab = self.search_tabs[filters]
        if host in self.blocked:
            raise RuntimeError(self.blocked[host])
        try:
            if host == 'order.mandarake.co.jp' and not self.mandarake_ready:
                # Enter via the site's public language selector as a normal visitor.
                tab.goto('https://www.mandarake.co.jp/', wait_until='domcontentloaded', timeout=milliseconds())
                tab.locator('a[href="https://order.mandarake.co.jp/order/?lang=en"]').first.click(timeout=milliseconds())
                self.mandarake_ready = up.urlsplit(tab.url).hostname == host
            def identity(value):
                p = up.urlsplit(value)
                return p.scheme,p.netloc,p.path,sorted(up.parse_qsl(p.query))
            next_link = None
            if host == 'jp.mercari.com' and parts.path == '/search' and 'page_token' in up.parse_qs(parts.query):
                for anchor in tab.locator('a[href]').evaluate_all(
                        '(nodes)=>nodes.map((n,index)=>({index,href:n.href,text:n.textContent}))'):
                    if identity(anchor['href']) == identity(url) and re.fullmatch(r'\s*(次へ|次のページ|Next)\s*',anchor['text'] or ''):
                        next_link = anchor['index']
                        break
            if next_link is not None:
                tab.locator('a[href]').nth(next_link).click(timeout=milliseconds())
                tab.wait_for_url(lambda value:identity(value)==identity(url),timeout=milliseconds())
                response = None
                # Allow the public client-side route to replace its old cards.
                tab.wait_for_timeout(1000)
            else:
                response = tab.goto(url, wait_until='domcontentloaded', timeout=milliseconds())
            if response and response.status >= 400:
                if response.status in (401, 403, 429):
                    self.blocked[host] = 'HTTP ' + str(response.status)
                raise RuntimeError('HTTP ' + str(response.status))
            if up.urlsplit(tab.url).hostname != host or up.urlsplit(tab.url).path != up.urlsplit(url).path:
                raise RuntimeError('Marketplace navigation left the requested listing or search page')
            if host == 'jp.mercari.com':
                if up.urlsplit(url).path == '/search':
                    selector = 'a[href^="/item/m"],a[href^="/shops/product/"]'
                else:
                    selector = 'button[data-testid="checkout-button"],button[data-testid="purchase-button"],script[type="application/ld+json"]'
            else:
                selector = '[data-itemidx]' if '/listPage/' in url else '.entry.detail .detail_panel #stock_state, .entry.detail .detail_panel .operate .soldout'
            try:
                locator = tab.locator(selector)
                if host == 'order.mandarake.co.jp':
                    locator.filter(visible=True).first.wait_for(state='visible', timeout=milliseconds())
                else:
                    locator.first.wait_for(state='attached', timeout=milliseconds())
            except BrowserTimeout:
                pass
            if host == 'jp.mercari.com':
                # Dismiss the public country-selection overlay without logging in
                # or changing the browsing country; it otherwise locks scrolling.
                for label in ('閉じる', 'Close'):
                    close = tab.get_by_role('button', name=label, exact=True)
                    if close.count() == 1 and close.is_visible():
                        close.click(timeout=max(1000, int((end-time.monotonic())*1000)))
            # Mercari virtualizes its result cards. Preserve each observed card while
            # scrolling this page; pagination is still handled by the search queue.
            cards = {}
            if host == 'jp.mercari.com' and up.urlsplit(url).path == '/search':
                previous, settled = None, 0
                while True:
                    for entry in tab.locator(selector).evaluate_all(
                            '(nodes)=>nodes.map(n=>({href:n.getAttribute("href"),html:n.outerHTML}))'):
                        cards[entry['href']] = entry['html']
                    # Scrolling can stop before asynchronous cards arrive. Require
                    # a settled bottom and a stable set of observed identities.
                    position = tab.evaluate('({y:window.scrollY,h:document.documentElement.scrollHeight,v:window.innerHeight})')
                    signature = (position['y'], position['h'], tuple(sorted(cards)))
                    if signature != previous:
                        end = time.monotonic() + max(timeout, 20)
                    bottom = position['y'] + position['v'] >= position['h'] - 2
                    loading = tab.locator('[aria-busy="true"], [role="progressbar"]').filter(visible=True).count()
                    settled = settled+1 if signature == previous and bottom and not loading else 0
                    if settled >= 3:
                        break
                    previous = signature
                    milliseconds()  # Per-page timeout; never silently publish a partial page.
                    tab.mouse.wheel(0, 800)
                    tab.wait_for_timeout(400)
            content = tab.content()
            # Explicit challenges are an unavailable source, never a zero-product result.
            visible = tab.locator('body').inner_text(timeout=max(1000, int(max(timeout,20)*1000)))
            if re.search(r'verify you are human|checking your browser|unusual traffic|automated requests', visible, re.I):
                self.blocked[host] = 'Source requires human verification; source skipped'
                raise RuntimeError('Source requires human verification; source skipped')
            if cards:
                content += ''.join(cards.values())
            return content
        except BrowserTimeout:
            raise RuntimeError('Browser source request timed out') from None

    def close(self):
        if self.browser:
            self.browser.close()
        if self.driver:
            self.driver.stop()
        self.driver = self.browser = self.context = self.tab = None
        self.search_tabs = {}
