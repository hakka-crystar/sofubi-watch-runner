#!/usr/bin/env python3
"""Global Sofubi Watch v2. Python 3.11+, optional public-page browser renderer.

Public catalog pages + Product JSON-LD, RSS, optional Brave web discovery.
Read-only marketplace access. No login/captcha bypass or purchase actions.
"""
from __future__ import annotations

import argparse
import base64
from collections import defaultdict, deque
import datetime as dt
import hashlib
import hmac
import html
from html.parser import HTMLParser
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import time
import threading
import unicodedata
import urllib.error
import urllib.parse as up
import urllib.request as ur
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, replace, field
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from product_signals import ProductSignals, MandarakeDetailFields
from native_marketplaces import (MANDARAKE_HOST, MANDARAKE_LIST, mandarake_item_url,
                                 NativePage, parse_native, safe_image_url, native_result_state, paypay_no_exact_results)
from godzilla_subject import classify_godzilla
from product_images import extract_images, merge_images
from ebay_api import collect_ebay
from xianyu_api import collect_xianyu
from upstream import http_error, failure_metadata, failure_hint, UpstreamError
from source_pool import SourcePool, checked_results

AGENT = 'SofubiWatch/2.0 (personal daily public-catalog monitor)'
UTC = dt.timezone.utc
MANDARAKE_HOME_REDIRECT = 'Mandarake redirected to the storefront home; source skipped'
LISTING_REDIRECT = 'Product link redirected away from the original listing'
LISTING_REMOVED = 'Product link redirected to a different product or the storefront'
MANDARAKE_LIST_STOCK = 'Mandarake search result stock control'


def plain(value):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', str(value or '')))).strip()


def amount(value):
    text = str(value if value is not None else '').strip()
    if re.fullmatch(r'\d{1,3}(,\d{3})+(\.\d+)?', text):
        text = text.replace(',', '')
    if not re.fullmatch(r'\d+(\.\d+)?', text):
        return None
    try:
        number = Decimal(text)
        return str(number) if number.is_finite() and number >= 0 else None
    except InvalidOperation:
        return None


def canonical(url):
    parts = up.urlsplit(html.unescape(url))
    if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password:
        raise ValueError('Only public HTTPS URLs without credentials are supported')
    query = [(k, v) for k, v in up.parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith(('utm_', '_pos', '_sid', '_psid', '_psq', '_ss', '_trksid'))]
    # eBay regional URLs refer to the same global listing id.
    if re.search(r'(^|\.)ebay\.', parts.hostname):
        match = re.search(r'/itm/(?:[^/]+/)?(\d{9,15})(?:/|$)', parts.path)
        if match:
            return 'https://www.ebay.com/itm/' + match[1]
    mandarake = mandarake_item_url(url) if parts.hostname == MANDARAKE_HOST else None
    if mandarake:
        return mandarake
    if parts.hostname in ('suruga-ya.jp', 'www.suruga-ya.jp'):
        parts = parts._replace(netloc='www.suruga-ya.jp')
    return up.urlunsplit(('https', parts.netloc.lower(), parts.path, up.urlencode(query), ''))


@lru_cache(maxsize=512)
def public_addresses(host):
    if os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy'):
        # Some HTTPS-proxy environments intentionally have no local destination DNS.
        # Check the public hostname via fixed Google DoH before using that proxy.
        addresses = []
        for kind in ('A', 'AAAA'):
            query = up.urlencode({'name': host, 'type': kind, 'edns_client_subnet': '0.0.0.0/0'})
            with ur.urlopen('https://dns.google/resolve?' + query, timeout=10) as response:
                result = json.load(response)
            if result.get('Status') != 0:
                raise RuntimeError('Public DNS validation failed')
            addresses.extend(a['data'] for a in result.get('Answer', []) if a.get('type') in (1, 28))
    else:
        try:
            addresses = [a[4][0] for a in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
        except socket.gaierror:
            raise RuntimeError('DNS resolution failed') from None
    if not addresses or any(not ipaddress.ip_address(a).is_global for a in addresses):
        raise ValueError('Private/reserved network destinations are not allowed')
    return addresses


def public_url(url):
    canonical(url)
    parts = up.urlsplit(url)
    if parts.port not in (None, 443):
        raise ValueError('Only HTTPS port 443 is supported')
    public_addresses(parts.hostname)


class NoRedirect(ur.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def robots_allows(text, url, agent='SofubiWatch'):
    """Longest-match robots rules, including wildcard and terminal $ support."""
    groups, names, rules = [], [], []
    for line in text.splitlines() + ['User-agent: __end__']:
        line = line.split('#', 1)[0].strip()
        if ':' not in line:
            continue
        key, value = [x.strip() for x in line.split(':', 1)]
        if key.lower() == 'user-agent':
            if rules:
                groups.append((names, rules)); names, rules = [], []
            names.append(value.lower())
        elif key.lower() in ('allow', 'disallow') and names:
            if value:
                rules.append((key.lower() == 'allow', value))
    matched_groups = []
    for names, group_rules in groups:
        scores = [0 if n == '*' else len(n) for n in names if n == '*' or n in agent.lower()]
        if scores:
            matched_groups.append((max(scores), group_rules))
    if not matched_groups:
        return True
    best_group = max(x[0] for x in matched_groups)
    p = up.urlsplit(url)
    path = up.unquote(p.path + ('?' + p.query if p.query else ''))
    matches = []
    for score, group_rules in matched_groups:
        if score != best_group:
            continue
        for allow, pattern in group_rules:
            end = pattern.endswith('$')
            core = pattern[:-1] if end else pattern
            expression = '^' + re.escape(up.unquote(core)).replace(r'\*', '.*') + ('$' if end else '')
            if re.search(expression, path):
                matches.append((len(core.replace('*', '')), allow))
    return max(matches, default=(0, True))[1]


def listing_identity(url):
    parts = up.urlsplit(canonical(url))
    host = parts.hostname.removeprefix('www.')
    key = up.parse_qs(parts.query).get('itemCode' if host == MANDARAKE_HOST else 'pid', [])
    return host, up.unquote(parts.path).rstrip('/'), tuple(key)


class HTTP:
    def __init__(self, timeout=12, delay=0.8, max_runtime=None, browser=False, parallel=False):
        self.timeout, self.delay = timeout, delay
        # Legacy max_runtime is intentionally ignored: requests time out individually, runs do not.
        self.deadline = float('inf')
        self.opener = ur.build_opener(NoRedirect())
        self.cache, self.robots, self.last_request, self.source_failures = {}, {}, {}, {}
        self.allowed_hosts = None
        self.missing_pages = {}
        self.crawl_delays = {}
        self.retry_counts = defaultdict(int)
        self.browser_enabled, self.browser_reader = browser, None
        self.robots_errors = {}
        self.robots_error_until = {}
        self.retry_not_before = {}
        self.metrics = defaultdict(int)
        self.pace_lock = threading.Lock()
        self.source_pool = SourcePool(self.worker_copy) if parallel else None

    def worker_copy(self):
        reader = HTTP(self.timeout, self.delay, browser=self.browser_enabled, parallel=False)
        # Observations live only for this run. Each origin has one source lane;
        # request pacing also covers cross-origin redirects and the main thread.
        for key in ('cache', 'robots', 'robots_errors', 'robots_error_until', 'retry_not_before',
                    'last_request', 'source_failures',
                    'missing_pages', 'crawl_delays', 'retry_counts', 'metrics', 'pace_lock'):
            setattr(reader, key, getattr(self, key))
        reader.allowed_hosts = self.allowed_hosts
        return reader

    def pace(self, url):
        origin = up.urlsplit(url).netloc
        with self.pace_lock:
            now = time.monotonic()
            start = max(now, self.retry_not_before.get(origin, 0), self.last_request.get(origin, 0) +
                        max(self.delay, self.crawl_delays.get(origin, 0)))
            self.last_request[origin] = start
        if start > now:
            time.sleep(start - now)

    def close(self):
        if self.source_pool:
            self.source_pool.close()
        if self.browser_reader:
            self.browser_reader.close()

    def raw(self, url, headers=None, body=None, redirects=4, product_identity=None):
        # Request recovery is bounded; this never limits the number of products or run duration.
        for attempt in range(3):
            try:
                return self._raw_once(url, headers, body, redirects, product_identity)
            except UpstreamError as exc:
                if attempt == 2 or exc.kind not in ('temporary','rate_limit'):
                    if exc.kind == 'rate_limit':
                        # Preserve the final Retry-After for a later queued page.
                        origin = up.urlsplit(url).netloc
                        self.retry_not_before[origin] = time.monotonic() + (
                            exc.retry_after if exc.retry_after is not None else 60)
                    raise
                delay = (exc.retry_after if exc.retry_after is not None else
                         30 * (attempt + 1) if exc.kind == 'rate_limit' else 2 ** (attempt + 1))
            except RuntimeError as exc:
                if attempt == 2 or str(exc) != 'Network request failed or timed out':
                    raise
                delay = 2 ** (attempt + 1)
            while delay > 0:
                pause = min(delay,30)
                time.sleep(pause)
                delay -= pause
            self.retry_counts[up.urlsplit(url).hostname or 'unknown'] += 1

    def _raw_once(self, url, headers=None, body=None, redirects=4, product_identity=None):
        # Location headers and public links may contain literal Japanese characters.
        url = up.quote(url, safe=":/?#[]@!$&'()*+,;=%")
        if self.allowed_hosts is not None and up.urlsplit(url).hostname not in self.allowed_hosts:
            raise ValueError('Destination outside the photo maintenance allowlist')
        public_url(url)
        origin = up.urlsplit(url).netloc
        if origin in self.source_failures:
            raise RuntimeError(self.source_failures[origin])
        self.pace(url)
        self.metrics['http_requests'] += 1
        req = ur.Request(url, data=body, headers={'User-Agent': AGENT, **(headers or {})})
        try:
            remaining = self.timeout
            with self.opener.open(req, timeout=remaining) as response:
                data = response.read()
                return data, response.headers
        except ur.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and redirects and body is None:
                next_url = up.urljoin(url, exc.headers.get('Location', ''))
                target = up.urlsplit(next_url)
                if (origin == MANDARAKE_HOST and up.urlsplit(url).path != '/robots.txt'
                        and target.hostname == 'www.mandarake.co.jp' and target.path in ('', '/')):
                    self.source_failures[origin] = MANDARAKE_HOME_REDIRECT
                    raise RuntimeError(MANDARAKE_HOME_REDIRECT) from None
                # Never forward API credentials across redirects.
                if headers and any(k.lower() in ('authorization', 'x-subscription-token', 'x-rapidapi-key') for k in headers):
                    raise ValueError('Authenticated API redirect refused') from None
                if product_identity is not None and listing_identity(next_url) != product_identity:
                    same_store = target.hostname and target.hostname.removeprefix('www.') == product_identity[0]
                    if same_store and (shopping_link(next_url) or target.path in ('', '/') or
                                       re.search(r'^/(?:search|collections|category)(?:/|$)', target.path, re.I)):
                        raise RuntimeError(LISTING_REMOVED) from None
                    raise RuntimeError(LISTING_REDIRECT) from None
                # Re-check target site's robots before following a page redirect.
                if up.urlsplit(url).path != '/robots.txt':
                    self.check_robots(next_url)
                return self.raw(next_url, headers, redirects=redirects - 1, product_identity=product_identity)
            error_body = exc.read()
            if (exc.code == 404 and up.urlsplit(url).hostname == 'paypayfleamarket.yahoo.co.jp'
                    and up.urlsplit(url).path.startswith('/search/')
                    and paypay_no_exact_results(error_body.decode('utf-8','replace'))):
                raise UpstreamError(404,kind='empty_search') from None
            raise http_error(exc.code, exc.headers or {}, error_body, up.urlsplit(url).hostname or '') from None
        except (ur.URLError, TimeoutError, OSError):
            raise RuntimeError('Network request failed or timed out') from None

    def check_robots(self, url):
        parts = up.urlsplit(url)
        origin = parts.scheme + '://' + parts.netloc
        if origin in self.robots_errors:
            if time.monotonic() < self.robots_error_until[origin]:
                self.metrics['robots_failure_reused'] += 1
                raise RuntimeError(self.robots_errors[origin])
            del self.robots_errors[origin]
            del self.robots_error_until[origin]
        if origin not in self.robots:
            try:
                self.robots[origin] = self.raw(origin + '/robots.txt')[0].decode('utf-8', 'replace')
            except RuntimeError as exc:
                if str(exc) == MANDARAKE_HOME_REDIRECT:
                    raise
                if str(exc) in ('HTTP 404', 'HTTP 410'):
                    self.robots[origin] = ''
                else:
                    # Unavailable robots is a source failure, not implicit permission.
                    self.robots_errors[origin] = 'robots.txt unavailable; source skipped'
                    self.robots_error_until[origin] = time.monotonic() + 60
                    raise RuntimeError('robots.txt unavailable; source skipped') from None
        from urllib.robotparser import RobotFileParser
        rules = RobotFileParser()
        rules.parse(self.robots[origin].splitlines())
        delay = rules.crawl_delay('SofubiWatch')
        if delay is not None:
            self.crawl_delays[parts.netloc] = delay
        if not robots_allows(self.robots[origin], url):
            raise RuntimeError('robots.txt disallows this URL; source skipped')

    def page(self, url):
        url = canonical(url)
        if url in self.missing_pages:
            raise RuntimeError(self.missing_pages[url])
        origin = up.urlsplit(url).netloc
        if origin in self.source_failures:
            raise RuntimeError(self.source_failures[origin])
        if url in self.cache:
            self.metrics['page_cache_hits'] += 1
        if url not in self.cache:
            self.check_robots(url)
            if self.browser_enabled:
                from browser_pages import BrowserPages, supported
                if supported(url):
                    if self.browser_reader is None:
                        self.browser_reader = BrowserPages()
                    self.pace(url)
                    self.metrics['browser_reads'] += 1
                    try:
                        self.cache[url] = self.browser_reader.read(url, self.deadline, self.timeout)
                    except RuntimeError as exc:
                        if str(exc).startswith(('HTTP 401', 'HTTP 403',
                                                'Source requires human verification')):
                            self.source_failures[origin] = str(exc)
                        raise
                    return self.cache[url]
            try:
                if shopping_link(url):
                    data, headers = self.raw(url, product_identity=listing_identity(url))
                else:
                    data, headers = self.raw(url)
            except RuntimeError as exc:
                if str(exc) in ('HTTP 401', 'HTTP 403'):
                    self.source_failures[origin] = str(exc)
                if str(exc) in ('HTTP 404', 'HTTP 410') and getattr(exc,'kind','') != 'empty_search':
                    self.missing_pages[url] = str(exc)
                raise
            charset = headers.get_content_charset() or 'utf-8'
            self.cache[url] = data.decode(charset, 'replace')
        return self.cache[url]

    def refresh_page(self, url):
        """Retry an incomplete public response without reusing that response's cache."""
        self.cache.pop(canonical(url), None)
        return self.page(url)

    def api(self, url, headers=None, body=None):
        return json.loads(self.raw(url, headers, body)[0])


class Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.jsonld = [], []
        self.anchor, self.script = None, None
        self.title, self.in_title = '', False

    def handle_starttag(self, tag, attrs):
        a = {key: value or '' for key, value in attrs}
        if tag == 'a':
            self.anchor = [a.get('href', ''), []]
        if tag == 'img' and self.anchor:
            self.anchor[1].append(a.get('alt', ''))
        if tag == 'script' and a.get('type', '').lower() == 'application/ld+json':
            self.script = []
        if tag == 'title':
            self.in_title = True

    def handle_data(self, data):
        if self.anchor is not None:
            self.anchor[1].append(data)
        if self.script is not None:
            self.script.append(data)
        if self.in_title:
            self.title += data

    def handle_endtag(self, tag):
        if tag == 'a' and self.anchor is not None:
            self.links.append((self.anchor[0], plain(' '.join(self.anchor[1]))))
            self.anchor = None
        if tag == 'script' and self.script is not None:
            try:
                self.jsonld.append(json.loads(''.join(self.script)))
            except (ValueError, TypeError):
                pass
            self.script = None
        if tag == 'title':
            self.in_title = False


def nodes(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from nodes(item)
    elif isinstance(value, list):
        for item in value:
            yield from nodes(item)


@dataclass
class Item:
    title: str
    url: str
    source: str
    price: str | None = None
    currency: str | None = None
    stock: str = 'unknown'
    brand: str = ''
    description: str = ''
    image: str = ''
    checked_at: str = ''
    stock_evidence: str = ''
    price_type: str = 'asking'
    listing_checked_at: str = ''
    images: list[str] = field(default_factory=list)
    image_checked_at: str = ''
    link_invalid: bool = False
    review_attempted_at: str = ''
    verification_method: str = ''


def structured_product(source, url, content):
    page = Page(); page.feed(content)
    products = [n for root in page.jsonld for n in nodes(root)
                if 'Product' in ([n.get('@type')] if isinstance(n.get('@type'), str) else (n.get('@type') or []))]
    if not products:
        return Item(plain(page.title), canonical(url), source)
    # Ignore related-product JSON-LD where a page advertises several products.
    wanted = canonical(url)
    product = next((p for p in products if isinstance(p.get('url'), str) and p['url'].startswith(('https://', '/'))
                    and canonical(up.urljoin(url, p['url'])).rstrip('/') == wanted.rstrip('/')), None)
    if product is None:
        if len(products) != 1:
            return Item(plain(page.title), wanted, source)
        product = products[0]
    offers = product.get('offers', [])
    offers = offers if isinstance(offers, list) else [offers]
    flattened = []
    for offer in offers:
        if not isinstance(offer, dict):
            continue
        nested = offer.get('offers')
        flattened.extend(nested if isinstance(nested, list) else [nested] if isinstance(nested, dict) else [offer])
    def status(offer):
        return str(offer.get('availability', '')).rsplit('/', 1)[-1].rsplit('#', 1)[-1].lower()
    available = [o for o in flattened if status(o) in ('instock', 'limitedavailability')]
    if available:
        stock, choices = 'in_stock', available
    elif flattened and all(status(o) in ('outofstock', 'soldout', 'discontinued') for o in flattened):
        stock, choices = 'out_of_stock', flattened
    elif flattened and all(status(o) in ('preorder', 'presale', 'backorder') for o in flattened):
        stock, choices = 'preorder', flattened
    else:
        stock, choices = 'unknown', flattened
    if stock == 'in_stock' and re.search(r'pre[ -]?order|予約商品|予約販売|受注生産', plain(product.get('name')), re.I):
        stock = 'preorder'
    priced = [(amount(o.get('price')), o) for o in choices]
    priced = [(p, o) for p, o in priced if p is not None]
    currencies = {str(o.get('priceCurrency', '')).upper() for _, o in priced}
    price, currency = None, None
    if priced and len(currencies) == 1:
        price, offer = min(priced, key=lambda pair: Decimal(pair[0]))
        candidate_currency = str(offer.get('priceCurrency', '')).upper()
        currency = candidate_currency if re.fullmatch('[A-Z]{3}', candidate_currency) else None
    brand = product.get('brand', '')
    if isinstance(brand, dict):
        brand = brand.get('name', '')
    image = product.get('image', '')
    image = safe_image_url(url, *(image if isinstance(image, list) else [image]))
    return Item(plain(product.get('name')), wanted, source, price, currency, stock,
                plain(brand), plain(product.get('description')), str(image), dt.datetime.now(UTC).isoformat())


def product_page(source, url, content):
    item = structured_product(source, url, content)
    signals = ProductSignals(); signals.feed(content)
    host = (up.urlsplit(url).hostname or '').lower()
    stock, evidence = signals.stock(host)
    if host == MANDARAKE_HOST:
        primary = MandarakeDetailFields(up.parse_qs(up.urlsplit(url).query).get('itemCode',[''])[0]); primary.feed(content)
        fields = primary.result()
        # Price and stock are populated after page load. Store-front availability
        # still requires a shop check; a related sold-out copy is not this listing.
        stock, evidence = fields['stock'] if fields['stock'] != 'unknown' else None, 'Mandarake primary item information'
        if fields.get('reason') == 'store_front_confirmation':
            evidence = 'Mandarake store-front stock requires shop confirmation'
        item = replace(item, stock=fields['stock'], stock_evidence=evidence if stock or fields.get('reason') else '',
                       price=amount(fields['price']), currency='JPY' if fields['price'] else None)
    if host == 'paypayfleamarket.yahoo.co.jp':
        # Read the primary listing only. Recommendations carry their own OPEN/SOLD states.
        page = NativePage(); page.feed(content)
        try:
            record = page.initial['props']['initialState']['itemsState']['items']['item']
            identity = up.urlsplit(url).path.rstrip('/').rsplit('/', 1)[-1]
            if record.get('id') != identity:
                raise ValueError('Listing identity mismatch')
            status = {'OPEN':'in_stock', 'SOLD':'out_of_stock'}.get(record.get('status'), 'unknown')
            photos = merge_images(url, record.get('images'), item.images, item.image)
            item = replace(item, stock=status, images=photos, image=photos[0] if photos else '',
                           title=plain(record.get('title')) or item.title,
                           description=plain(record.get('description')) or item.description,
                           price=amount(record.get('price')), currency='JPY',
                           stock_evidence='Yahoo!フリマ primary listing status: '+str(record.get('status', 'unknown')))
        except (KeyError, TypeError, ValueError, AttributeError):
            item = replace(item, stock='unknown', stock_evidence='')
    # A visible ended/sold-out state overrides stale schema.org availability.
    if signals.missing():
        item = replace(item, stock='out_of_stock', link_invalid=True,
                       stock_evidence='Product page explicitly says it was removed or not found')
    elif stock == 'out_of_stock' or stock == 'preorder' or item.stock == 'unknown' and stock:
        item = replace(item, stock=stock, stock_evidence=evidence)
    elif item.stock != 'unknown' and host != MANDARAKE_HOST:
        item = replace(item, stock_evidence='product structured availability')
    image = safe_image_url(url, item.image, signals.meta.get('og:image:secure_url'),
                           signals.meta.get('og:image:url'), signals.meta.get('og:image'),
                           signals.meta.get('twitter:image'), signals.meta.get('twitter:image:src'))
    title = item.title or plain(signals.meta.get('og:title'))
    price, currency = item.price, item.currency
    if price is None:
        price = amount(signals.meta.get('product:price:amount') or signals.meta.get('og:price:amount'))
        code = signals.meta.get('product:price:currency', signals.meta.get('og:price:currency', '')).upper()
        currency = code if re.fullmatch('[A-Z]{3}', code) else None
    now = dt.datetime.now(UTC).isoformat()
    images = extract_images(url, content, title, merge_images(url, item.images, image))
    return replace(item, title=title, image=images[0] if images else image, images=images,
                   image_checked_at=now if images else '', price=price, currency=currency,
                   checked_at=now, price_type=('auction_ended' if item.stock == 'out_of_stock' else 'auction_current')
                   if host == 'auctions.yahoo.co.jp' else 'asking')


def shopify_product(source, url, content, data):
    """Known Shopify stores only. Ajax .js prices are scaled by 100, including JPY."""
    currency_match = re.search(r'Shopify\.currency\s*=\s*(\{[^;]+\})', content)
    currency = None
    if currency_match:
        try:
            active = json.loads(currency_match[1]).get('active', '')
            currency = active if re.fullmatch('[A-Z]{3}', active) else None
        except ValueError:
            pass
    variants = data.get('variants', [])
    available = [v for v in variants if v.get('available') is True]
    prices = [amount(v.get('price')) for v in (available or variants)]
    prices = [Decimal(p) / 100 for p in prices if p is not None]
    price = str(min(prices)) if prices else None
    stock = 'in_stock' if available else 'out_of_stock' if variants else 'unknown'
    description = plain(data.get('description', ''))
    if re.search(r'pre[ -]?order|予約商品|予約販売|受注生産', plain(data.get('title', '')) + ' ' + description, re.I):
        stock = 'preorder'
    now = dt.datetime.now(UTC).isoformat()
    photos = merge_images(url, data.get('featured_image'), data.get('images'),
                          extract_images(url, content, plain(data.get('title'))))
    return Item(plain(data.get('title')), canonical(url), source, price, currency, stock,
                plain(data.get('vendor')), description, photos[0] if photos else '', now,
                images=photos, image_checked_at=now if photos else '')


def check_product(client, source, url, shopify=False):
    try:
        content = client.page(url)
    except RuntimeError as exc:
        if str(exc) not in ('HTTP 404', 'HTTP 410', LISTING_REMOVED):
            raise
        return Item('', url, source, stock='out_of_stock', link_invalid=True,
                    checked_at=dt.datetime.now(UTC).isoformat(), stock_evidence=str(exc))
    item = product_page(source, url, content)
    if shopify and item.stock == 'unknown' and '/products/' in up.urlsplit(url).path:
        parts = up.urlsplit(url)
        json_url = up.urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip('/') + '.js', '', ''))
        # This is a documented public Ajax product endpoint; robots still applies.
        try:
            data = json.loads(client.page(json_url))
            item = shopify_product(source, url, content, data)
        except (RuntimeError, ValueError):
            pass  # Failure of the optional JSON endpoint says nothing about the product URL.
    return item


def regex_match(pattern, text):
    return bool(pattern and re.search(pattern, unicodedata.normalize('NFKC',text), re.I))


def relevant(item, config):
    title = item.title
    own = title + ' ' + item.brand + ' ' + item.description
    if regex_match(config['exclude_regex'], own) or regex_match(config.get('owned_regex', ''), own):
        return False
    if classify_godzilla(title) not in ('godzilla','godzilla_set'):
        return False
    removed = config.get('removed_brand_regex')
    if removed:
        normalized = unicodedata.normalize('NFKC', title)
        excluded = re.search(removed, normalized, re.I)
        positions = [match.start() for brand in config['brands']
                     if (match := re.search(brand['regex'], normalized, re.I))]
        if regex_match(r'^(?:'+removed+r')$', item.brand.strip()) or (
                excluded and excluded.start() <= min(positions, default=len(normalized))):
            return False
    if not any(regex_match(b['regex'], own) for b in config['brands']):
        return False
    # Structured metadata belongs to this product, not the entire store page.
    return not config.get('require_sofubi_term', True) or regex_match(config['sofubi_regex'], own)


def rank(item, config):
    title = item.title + ' ' + item.description
    return sum(regex_match(p, title) for p in config['priority_regexes'])


def generated_queries(config):
    output = []
    for brand in config['brands']:
        output.extend(['ゴジラ ソフビ ' + brand['ja'], 'Godzilla sofubi ' + brand['en']])
    return list(dict.fromkeys(output + config.get('extra_queries', [])))


MARKETPLACES = (
    {'id': 'yahoo', 'name': '日拍 / Yahoo! Auctions', 'domains': ['auctions.yahoo.co.jp']},
    {'id': 'paypay', 'name': 'Yahoo!フリマ', 'domains': ['paypayfleamarket.yahoo.co.jp']},
    {'id': 'mercari', 'name': 'Mercari', 'domains': ['jp.mercari.com']},
    {'id': 'surugaya', 'name': '骏河屋 / Suruga-ya', 'domains': ['suruga-ya.jp']},
    {'id': 'mandarake', 'name': 'Mandarake', 'domains': ['order.mandarake.co.jp']},
    {'id': 'ebay', 'name': 'eBay', 'domains': ['ebay.com']},
)


def marketplace_for(url):
    host = (up.urlsplit(url).hostname or '').lower()
    return next((p for p in MARKETPLACES if any(host == d or host.endswith('.' + d)
                for d in p['domains'])), None)


def shopping_link(url):
    """Require a listing URL, never a search page, buyback quote or article."""
    parts = up.urlsplit(url)
    path = up.unquote(parts.path)
    platform = marketplace_for(url)
    if platform:
        rules = {'yahoo': r'^/jp/auction/[a-zA-Z0-9]+/?$',
                 'paypay': r'^/item/[a-zA-Z][0-9]{8,14}/?$',
                 'mercari': r'^/(?:item/m\d+|shops/product/[^/]+)/?$',
                 'surugaya': r'^/product/detail/[^/]+/?$',
                 'mandarake': r'^/order/detailPage/item/?$',
                 'ebay': r'^/itm/\d{9,15}/?$'}
        valid = bool(re.search(rules[platform['id']], path))
        return valid and (platform['id'] != 'mandarake' or bool(mandarake_item_url(url)))
    host = (parts.hostname or '').lower()
    if any(host == d or host.endswith('.' + d) for d in
           ('fandom.com', 'wikipedia.org', 'imdb.com', 'youtube.com', 'medicomtoy.tv',
            'instagram.com', 'facebook.com', 'x.com')):
        return False
    if re.search(r'/(?:blog|blogs|news|search|category|categories|collections|kaitori|closedsearch)(?:/|$)', path, re.I):
        return False
    return bool(re.search(r'/(?:products?|product-page|items?|goods|shopdetail|listings?)/[^/]+', path, re.I)
                or up.parse_qs(parts.query).get('pid'))


def search_plan(config):
    if not config['web_search'].get('marketplace_priority'):
        return [{'query': q, 'platform': None} for q in generated_queries(config)]
    plan = []
    # Breadth first: each platform gets a query before its next keyword variation.
    for focus in ('', 'burning', 'millennium', 'brand'):
        for platform in MARKETPLACES:
            english = platform['id'] == 'ebay'
            terms = {'': '', 'burning': 'Burning' if english else 'デスゴジ',
                     'millennium': 'Millennium' if english else 'ミレゴジ',
                     'brand': 'Marmit' if english else 'マーミット'}
            # Brand listings often omit "sofubi" entirely, as the reported eBay miss illustrates.
            base = ('Godzilla' if english else 'ゴジラ') if focus == 'brand' else ('Godzilla sofubi' if english else 'ゴジラ ソフビ')
            query = base + ' ' + terms[focus]
            plan.append({'query': query.strip(), 'platform': platform})
    # Separate brand queries supplement platform discovery without ANDing brands together.
    plan.extend({'query': b.get('indexed_query', 'Godzilla ' + b['en']), 'platform': None}
                for b in config['brands'])
    return plan


def fair_candidates(discovered, config, history=None):
    buckets = {p['id']: [] for p in MARKETPLACES}
    buckets['other'] = []
    for url, title in discovered.items():
        platform = marketplace_for(url)
        buckets[platform['id'] if platform else 'other'].append((url, title))
    for bucket in buckets.values():
        bucket.sort(key=lambda pair: (
            -any(regex_match(b['regex'], pair[1]) for b in config['brands']),
            (history or {}).get(pair[0], {}).get('checked_at', ''),
            -sum(regex_match(p, pair[1]) for p in config['priority_regexes'])))
    output = []
    while any(buckets.values()):
        for bucket in buckets.values():
            if bucket:
                output.append(bucket.pop(0))
    return output


def catalog_links(content, url, patterns):
    page = Page(); page.feed(content)
    output = {}
    for href, title in page.links:
        try:
            link = canonical(up.urljoin(url, href))
            if up.urlsplit(link).netloc != up.urlsplit(url).netloc:
                continue
            if not any(re.search(p, up.urlsplit(link).path) for p in patterns):
                continue
            if link not in output or len(title) > len(output[link]):
                output[link] = title
        except ValueError:
            continue
    return output


def collect_catalog(client, source):
    found, warnings = {}, []
    queue, seen = list(source['pages']), set()
    roots={url:url for url in queue}; marks=defaultdict(set)
    while queue:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        content = client.page(url)
        links = catalog_links(content, url, source.get('product_path_regexes', ['/products/', '/product-page/']))
        if not links:
            warnings.append(source['name'] + ': no product links recognised; check template/search results')
        found.update(links)
        root=roots.get(url,url); fingerprint=tuple(sorted(links))
        if links and fingerprint in marks[root]:
            warnings.append(source['name']+': repeated catalog page; coverage incomplete')
            continue
        marks[root].add(fingerprint)
        page = Page(); page.feed(content)
        current = up.urlsplit(url); filters = dict(up.parse_qsl(current.query))
        number = filters.pop('page', '1')
        for href, title in page.links:
            try:
                target = canonical(up.urljoin(url, href)); parts = up.urlsplit(target)
                params = dict(up.parse_qsl(parts.query)); following = params.pop('page', '')
                if (parts.netloc == current.netloc and parts.path == current.path and params == filters
                        and number.isdigit() and following.isdigit() and int(following) == int(number)+1
                        and target not in seen):
                    roots[target]=root
                    queue.append(target)
            except ValueError:
                continue
    # Prefer direct Godzilla links ahead of unrelated kaiju in a brand collection.
    candidates = sorted(found, key=lambda u: classify_godzilla(found[u]) not in ('godzilla','godzilla_set'))
    items = []
    for url in candidates:
        try:
            item = check_product(client, source['name'], url, source.get('shopify_fallback', False))
            items.append(item)
        except Exception as exc:
            warnings.append(source['name'] + ': product check failed (' + type(exc).__name__ + ')')
    return items, warnings


def collect_rss(client, source):
    root = ET.fromstring(client.page(source['url']))
    items, warnings = [], []
    entries = root.findall('./channel/item')
    for entry in entries:
        link = entry.findtext('link') or ''
        try:
            items.append(check_product(client, source['name'], link, source.get('shopify_fallback', False)))
        except Exception as exc:
            warnings.append(source['name'] + ': feed item check failed (' + type(exc).__name__ + ')')
    return items, warnings


def reserve_search(conn, provider):
    """Usage accounting only; never imposes a quota or claims account billing data."""
    if conn is None:
        return None
    month = dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime('%Y-%m')
    conn.execute('CREATE TABLE IF NOT EXISTS search_usage(provider TEXT, month TEXT, attempts INTEGER NOT NULL, PRIMARY KEY(provider,month))')
    row = conn.execute('SELECT attempts FROM search_usage WHERE provider=? AND month=?', (provider, month)).fetchone()
    count = row[0] if row else 0
    conn.execute('INSERT INTO search_usage VALUES(?,?,1) ON CONFLICT(provider,month) DO UPDATE SET attempts=attempts+1', (provider, month))
    conn.commit()
    return count + 1


def collect_native_marketplaces(client, config, platforms=None):
    """Read actual search result pages, respecting robots and the same HTTP limits."""
    settings = config.get('native_search', {})
    if not settings.get('enabled'):
        return [], [], []
    coverage = {key: {'source': name+' · 站内搜索', 'kind':'native_search', 'platform':key, 'status':'not_checked',
                     'pages_attempted':0,'pages_read':0,'discovered_links':0,'products_checked':0}
                for key,name in [('yahoo','日拍'),('paypay','Yahoo!フリマ'),('mercari','Mercari'),('mandarake','Mandarake')]}
    queues = {key:[] for key in coverage}
    if platforms is not None:
        coverage = {key: value for key, value in coverage.items() if key in platforms}
        queues = {key: [] for key in coverage}
    for brand in config['brands']:
        keyword = up.quote('ゴジラ '+brand['ja'])
        if 'yahoo' in queues:
            queues['yahoo'].append('https://auctions.yahoo.co.jp/search/search/'+keyword+'/0/')
        if 'paypay' in queues:
            queues['paypay'].append('https://paypayfleamarket.yahoo.co.jp/search/'+keyword+'?page=1')
        if 'mercari' in queues:
            queues['mercari'].append('https://jp.mercari.com/search?keyword='+keyword)
        params = up.urlencode({'keyword':brand.get('mandarake_keyword', 'ゴジラ '+brand['ja']), 'soldOut':1, 'lang':'en'})
        if 'mandarake' in queues:
            queues['mandarake'].append(f'https://{MANDARAKE_HOST}{MANDARAKE_LIST}?{params}')
    seen = {key:set() for key in queues}
    found, warnings, blocked = {}, [], set()
    roots = {key:{url:url for url in queue} for key,queue in queues.items()}
    fingerprints = defaultdict(set)
    recovery = {key: set() for key in queues}
    while any(queues.values()):
        progress = False
        for platform, queue in queues.items():
            c = coverage[platform]
            if not queue or platform in blocked:
                continue
            url = queue.pop(0)
            if url in seen[platform]:
                continue
            progress = True; seen[platform].add(url); c['pages_attempted'] += 1
            try:
                content = client.page(url)
                if url in recovery[platform]:
                    c['pages_failed'] -= 1
                    c['pages_recovered'] = c.get('pages_recovered', 0) + 1
                records, next_url, total = parse_native(platform,content,url)
                root = roots[platform].get(url,url)
                def incomplete():
                    fingerprint = tuple(sorted(record['url'] for record in records))
                    return (native_result_state(platform,content,records,total,url) == 'unrecognized'
                            or bool(records) and fingerprint in fingerprints[(platform,root)])
                if incomplete() and hasattr(client,'refresh_page'):
                    # A transient template/hydration response is retried once as
                    # an individual request; it is never treated as a last page.
                    c['page_retries'] = c.get('page_retries',0)+1
                    content = client.refresh_page(url)
                    records, next_url, total = parse_native(platform,content,url)
                c['pages_read'] += 1
                if total is not None:
                    c['largest_query_total'] = max(c.get('largest_query_total',0),total)
                for record in records:
                    link = canonical(record['url'])
                    target = marketplace_for(link)
                    if not shopping_link(link) or not target or target['id'] != platform:
                        continue
                    image = ''
                    if record.get('image'):
                        # Preserve photo query bytes: canonical() changes ?timestamp to ?timestamp=.
                        image = safe_image_url(url,record['image'])
                    stock = record.get('stock','unknown')
                    now = dt.datetime.now(UTC).isoformat()
                    item = Item(plain(record['title']),link,target['name'],
                                amount(record.get('price')),'JPY',stock,image=image,
                                price_type='catalogue',listing_checked_at=now,
                                checked_at=now if stock != 'unknown' else '',
                                stock_evidence=MANDARAKE_LIST_STOCK if stock != 'unknown' else '')
                    if relevant(item,config):
                        found.setdefault(link,item)
                root = roots[platform].get(url,url)
                fingerprint = tuple(sorted(record['url'] for record in records))
                repeated = bool(records) and fingerprint in fingerprints[(platform,root)]
                fingerprints[(platform,root)].add(fingerprint)
                if repeated:
                    c['pages_failed'] = c.get('pages_failed',0)+1
                    warnings.append(c['source']+'：重复返回同一页，覆盖不完整')
                    next_url = None
                if next_url and next_url not in seen[platform]:
                    next_parts = up.urlsplit(next_url)
                    if next_parts.hostname == up.urlsplit(url).hostname:
                        next_url = canonical(next_url)
                        roots[platform][next_url] = root
                        queue.append(next_url)
                result_state = native_result_state(platform,content,records,total,url)
                if result_state == 'empty':
                    c['empty_pages'] = c.get('empty_pages',0) + 1
                elif result_state == 'rewritten':
                    c['rewritten_pages'] = c.get('rewritten_pages',0) + 1
                    warnings.append(c['source']+'：来源将精确查询改为相似推荐，未将推荐商品当作精确匹配：'+url)
                elif result_state == 'exhausted':
                    c['exhausted_pages'] = c.get('exhausted_pages',0) + 1
                elif result_state == 'unrecognized':
                    c['pages_failed'] = c.get('pages_failed',0) + 1
                    c['unrecognized_pages'] = c.get('unrecognized_pages',0) + 1
                    warnings.append(c['source']+'：无法识别结果模板，覆盖未完成：'+url)
            except Exception as exc:
                if isinstance(exc,UpstreamError) and exc.kind == 'empty_search':
                    c['pages_read'] += 1
                    c['empty_pages'] = c.get('empty_pages',0) + 1
                    continue
                safe = str(exc) if str(exc) == MANDARAKE_HOME_REDIRECT or str(exc).startswith(('HTTP ','robots.txt ','Run time budget ','Network request failed')) else type(exc).__name__
                c['pages_failed'] = c.get('pages_failed', 0) + 1
                # A transient failure is retried after the other queued queries,
                # not cached as a permanent source denial. Keep an exhausted page
                # in the remaining work count; never pretend it was a last page.
                transient = isinstance(exc, UpstreamError) and exc.kind in ('temporary', 'rate_limit')
                if transient and url not in recovery[platform]:
                    recovery[platform].add(url)
                    seen[platform].discard(url)
                    queue.append(url)
                    c['transient_page_retries'] = c.get('transient_page_retries', 0) + 1
                    continue
                warnings.append(c['source']+'：'+safe+'：'+url)
                if transient:
                    queue.insert(0, url)
                    c['access_error'] = safe
                    blocked.add(platform)
                if safe == MANDARAKE_HOME_REDIRECT or safe.startswith(('robots.txt ','HTTP 403','HTTP 429','Run time budget ')):
                    c['access_error'] = 'storefront_redirect' if safe == MANDARAKE_HOME_REDIRECT else safe
                    blocked.add(platform)
            c['discovered_links'] = sum(marketplace_for(u)['id']==platform for u in found)
        if not progress:
            break
    for platform,c in coverage.items():
        c['status'] = ('failed' if not c['pages_read'] else 'partial' if c.get('pages_failed') or c.get('rewritten_pages') or queues[platform] else 'searched' if c['discovered_links'] else 'no_products')
        c['page_limit'] = None
        c['pages_remaining'] = len(queues[platform])
        if c['pages_remaining']:
            warnings.append(c['source']+'：仍有查询或下一页未读取，本轮覆盖不完整')
    return list(found.values()),list(coverage.values()),warnings


def mandarake_watch_seeds(config, native, history):
    """Keep exact, manually observed product leads when Mandarake cannot be read."""
    current = {item.url for item in native}
    previous = {row.get('url'): row for row in history}
    for record in config.get('native_search', {}).get('mandarake_watch', []):
        url = mandarake_item_url(record['url'])
        if not url or url in current:
            continue
        old = previous.get(url, {})
        item = Item(plain(record['title']), url, 'Mandarake',
                    amount(old.get('price')) or amount(record.get('price')), 'JPY',
                    image=safe_image_url(url, old.get('image'), record.get('image')),
                    price_type='last_seen', listing_checked_at=old.get('listing_checked_at') or record['observed_at'])
        if relevant(item, config):
            yield item


def collect_search(client, config, usage_conn=None, initial_items=None, api_items=None):
    initial = {i.url:i for i in initial_items or []}
    official = {i.url:i for i in api_items or []}
    initial.update(official)
    settings = config['web_search']
    state = {'provider': None, 'status': 'disabled', 'queries_planned': 0, 'queries_attempted': 0,
             'queries_succeeded': 0, 'discovered_links': 0, 'products_checked': 0,
             'verified_products': 0, 'reported_credits': 0, 'monthly_attempts': None}
    plan = search_plan(config)
    platforms = {p['id']: {'source': p['name'], 'kind': 'indexed_search', 'status': 'not_checked',
                 'queries_planned': sum(t['platform'] == p for t in plan),
                 'queries_attempted': 0, 'queries_succeeded': 0, 'discovered_links': 0,
                 'detail_attempts': 0, 'products_checked': 0, 'verified_products': 0,
                 'available_products': 0, 'unverified_links': 0}
                 for p in MARKETPLACES} if settings.get('marketplace_priority') else {}
    state['platforms'] = list(platforms.values())
    client.search_state = state
    state['native_discovered_links'] = len(initial)
    if not settings.get('enabled'):
        return list(initial.values()), ['全网关键词搜索已在配置中关闭']
    # Prefer the free-tier provider when its key is present. Never fall back to
    # another paid provider after a key/quota failure.
    provider = settings.get('provider', 'auto')
    if provider == 'auto':
        provider = 'tavily' if os.environ.get('TAVILY_API_KEY', '').strip() else 'brave'
    if provider not in ('tavily', 'brave'):
        state['status'] = 'failed'
        return list(initial.values()), ['不支持的全网搜索服务配置']
    state['provider'] = provider
    key_name = 'TAVILY_API_KEY' if provider == 'tavily' else 'BRAVE_SEARCH_API_KEY'
    token = os.environ.get(key_name, '').strip()
    if not token:
        state['status'] = 'not_connected'
        return list(initial.values()), ['全网搜索未接通：请在 GitHub Actions Secrets 配置 TAVILY_API_KEY']
    discovered, warnings = {}, []
    state['queries_planned'] = len(plan)
    state['status'] = 'searched'
    for task in plan:
        query, platform = task['query'], task['platform']
        detail = platforms.get(platform['id']) if platform else None
        if provider == 'tavily':
            used = reserve_search(usage_conn, provider)
            state['monthly_attempts'] = used
        state['queries_attempted'] += 1
        if detail is not None:
            detail['queries_attempted'] += 1
        params = {'q': query, 'count': 20}
        if '哥斯拉' in query or '哥吉拉' in query:
            params['country'], params['search_lang'] = 'HK', 'zh-hans'
        elif re.search('[\u3040-\u30ff]', query):
            params['country'], params['search_lang'] = 'JP', 'jp'
        else:
            params['country'], params['search_lang'] = 'US', 'en'
        try:
            if provider == 'tavily':
                payload = {'query': query, 'search_depth': 'basic', 'auto_parameters': False,
                           'topic': 'general', 'max_results': 20,
                           'include_answer': False, 'include_raw_content': False,
                           'include_images': False, 'include_usage': True,
                           'language': {'zh-hans': 'zh-cn', 'jp': 'ja', 'en': 'en'}[params['search_lang']],
                           'filter_by_language': False}
                if platform:
                    payload['include_domains'] = platform['domains']
                    payload['include_domains_mode'] = 'restrict'
                elif settings.get('shopping_only'):
                    payload['exclude_domains'] = ['fandom.com', 'wikipedia.org', 'imdb.com',
                                                  'medicomtoy.tv', 'youtube.com', 'instagram.com']
                data = client.api('https://api.tavily.com/search',
                                  {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'},
                                  json.dumps(payload, ensure_ascii=False).encode())
                if not isinstance(data.get('results'), list):
                    raise ValueError('Search response has no results array')
                results = data['results']
                credits = data.get('usage', {}).get('credits')
                if isinstance(credits, (int, float)) and credits >= 0:
                    state['reported_credits'] += credits
            else:
                if platform:
                    params['q'] = query + ' site:' + platform['domains'][0]
                results, offset, seen_pages = [], 0, set()
                while True:
                    params['offset'] = offset
                    try:
                        data = client.api('https://api.search.brave.com/res/v1/web/search?' + up.urlencode(params),
                                          {'X-Subscription-Token': token, 'Accept': 'application/json'})
                        if not isinstance(data.get('web'), dict):
                            raise ValueError('Search response has no web results')
                        rows = data['web'].get('results', [])
                        if not isinstance(rows,list):
                            raise ValueError('Invalid Brave results')
                    except Exception as exc:
                        if not results or str(exc) in ('HTTP 401','HTTP 403','HTTP 429'):
                            raise
                        state['status'] = 'partial'
                        warnings.append('Brave 后续分页读取失败，覆盖不完整：'+query)
                        break
                    results.extend(rows)
                    fingerprint = tuple(str(row.get('url')) for row in rows if isinstance(row,dict))
                    if not data.get('query',{}).get('more_results_available'):
                        break
                    if fingerprint in seen_pages or offset >= 9:
                        state['status'] = 'partial'
                        warnings.append('Brave 服务端结果窗口或重复页阻止继续翻页：'+query)
                        break
                    seen_pages.add(fingerprint)
                    offset += 1
            state['queries_succeeded'] += 1
            if detail is not None:
                detail['queries_succeeded'] += 1
            for result in results:
                try:
                    url = canonical(result.get('url', ''))
                    title = plain(result.get('title', ''))
                except (ValueError, AttributeError):
                    continue
                # Search snippets are discovery leads, never evidence of stock or price.
                if is_xianyu_url(url) or platform and marketplace_for(url) != platform:
                    continue
                if settings.get('shopping_only') and not shopping_link(url):
                    continue
                if classify_godzilla(title) in ('godzilla','godzilla_set') and not regex_match(config['exclude_regex'], title):
                    discovered.setdefault(url, title)
        except Exception as exc:
            # Do not expose the provider's response body, auth headers or API key.
            safe_code = str(exc) if re.fullmatch(r'HTTP \d{3}', str(exc)) else type(exc).__name__
            warnings.append(provider + ' 查询失败（' + safe_code + '）：' + query)
            state['failure'] = failure_metadata(exc)
            state['status'] = 'partial'
            if safe_code in ('HTTP 401', 'HTTP 403', 'HTTP 429', 'HTTP 432', 'HTTP 433'):
                warnings.append('全网补充搜索已停止：'+failure_hint(exc)+'；站内搜索与已发现商品核验仍独立执行')
                break
    if state['queries_succeeded'] == 0:
        state['status'] = 'failed'
    state['discovered_links'] = len(discovered)
    indexed_now = set(discovered)
    for url in discovered:
        platform = marketplace_for(url)
        if platform and platform['id'] in platforms:
            platforms[platform['id']]['discovered_links'] += 1
    items = []
    for url,item in initial.items():
        discovered.setdefault(url,item.title)
    history = {row['url']: json.loads(row['data']) for row in usage_conn.execute('SELECT url,data FROM inventory')} if usage_conn else {}
    # Revisit observed listings even when search rankings change; stale price/stock is never refreshed by a snippet.
    if platforms:
        for url, old in history.items():
            if (old.get('stock') != 'out_of_stock' and not is_xianyu_url(url) and shopping_link(url)
                    and relevant(Item(old['title'], url, old['source'], brand=old.get('brand', '')), config)):
                discovered.setdefault(url, old['title'])
        for p in MARKETPLACES:
            platforms[p['id']]['candidate_links'] = sum(marketplace_for(url) == p for url in discovered)
    candidates = fair_candidates(discovered, config, history) if platforms else list(discovered.items())
    recent = indexed_now | {url for url, item in initial.items() if item.listing_checked_at}
    candidates.sort(key=lambda pair: pair[0] not in recent)
    index_time = dt.datetime.now(UTC).isoformat()
    # A fresh official response is authoritative; blocked HTML must not erase it.
    candidates = [(url,title) for url,title in candidates if url not in official]
    # Every discovered candidate is checked. Legacy per-detail and candidate-count
    # settings cannot silently omit products from the full recheck.
    def read_candidate(reader, candidate):
        url, _ = candidate
        platform = marketplace_for(url)
        source = platform['name'] if platform else provider.title() + ' / ' + up.urlsplit(url).netloc
        return check_product(reader, source, url)
    for (url, title), observation, error in checked_results(client, candidates, read_candidate):
        platform = marketplace_for(url)
        detail = platforms.get(platform['id']) if platform else None
        source = platform['name'] if platform else provider.title() + ' / ' + up.urlsplit(url).netloc
        if detail is not None:
            detail['detail_attempts'] += 1
        try:
            if error is not None:
                raise error
            item = observation
            state['products_checked'] += 1
            if detail is not None:
                detail['products_checked'] += 1
            if item.link_invalid or not item.title or item.stock == 'unknown' and not regex_match(config['godzilla_regex'], item.title):
                item = replace(item, title=title)
            if item.stock != 'unknown':
                state['verified_products'] += 1
                if detail is not None:
                    detail['verified_products'] += 1
                    detail['available_products'] += item.stock == 'in_stock'
            elif detail is not None and item.stock_evidence == 'Mandarake store-front stock requires shop confirmation':
                detail['store_front_confirmation'] = detail.get('store_front_confirmation',0) + 1
        except Exception as exc:
            # Keep an explicitly unverified lead, do not bypass a blocked page.
            safe = str(exc) if str(exc) == MANDARAKE_HOME_REDIRECT or re.fullmatch(r'HTTP \d{3}', str(exc)) or str(exc).startswith(('robots.txt ', 'Run time budget ')) else type(exc).__name__
            warnings.append(source + ': detail not verified (' + safe + ')')
            item = Item(title, url, source)
        seed = initial.get(url)
        if seed:
            photos = merge_images(url, item.images, item.image, seed.images, seed.image)
            item = replace(item,image=photos[0] if photos else '', images=photos,
                           price=item.price or seed.price,currency=item.currency or seed.currency,
                           price_type=item.price_type if item.price else seed.price_type,
                           listing_checked_at=seed.listing_checked_at)
            if item.stock == 'unknown' and seed.stock != 'unknown':
                item = replace(item, stock=seed.stock, checked_at=seed.checked_at, stock_evidence=seed.stock_evidence)
            elif item.stock == 'unknown':
                item = replace(item, checked_at=seed.checked_at or history.get(url, {}).get('checked_at', ''))
        if url in indexed_now and not item.listing_checked_at:
            item = replace(item, listing_checked_at=index_time)
        items.append(item)
    items.extend(official.values())
    state['detail_checks_deferred'] = 0
    state['retained_candidates'] = len(items)
    for detail in platforms.values():
        detail['unverified_links'] = max(0, detail.get('candidate_links', detail['discovered_links']) - detail['verified_products'])
        if not detail['queries_attempted']:
            detail['status'] = 'not_checked'
        elif not detail['queries_succeeded']:
            detail['status'] = 'search_failed'
        elif not detail['discovered_links']:
            detail['status'] = 'no_indexed_products'
        elif detail['verified_products'] == 0:
            detail['status'] = 'details_unverified'
        else:
            detail['status'] = 'partial'
    if provider == 'tavily':
        state['estimated_credits'] = state['queries_attempted']
        state['provider_results_per_query'] = 20
        state['provider_pagination_supported'] = False
        state['monthly_limit'] = None
        state['quota_policy'] = 'provider_only'
    return items, warnings



IMAGE_HOSTS = {'auctions.yahoo.co.jp', 'jp.mercari.com', 'suruga-ya.jp', 'www.suruga-ya.jp',
               'order.mandarake.co.jp', 'ebay.com', 'www.ebay.com',
               'tokutoytown.com', 'www.tokutoytown.com', 'monsterpatroltoys.com',
               'www.monsterpatroltoys.com', 'sunflower-jshop.com', 'www.sunflower-jshop.com'}


def enrich_photos(client, items, max_checks=None):
    """An exhaustive photo-only pass. Photo discovery never renews price/stock evidence."""
    result = {'attempted':0, 'with_photos':0, 'failed':0, 'expanded':0}
    # Visit every eligible gallery across sources. eBay has a dedicated API.
    queues = {}
    for index,item in sorted(enumerate(items),key=lambda pair:pair[1].image_checked_at or ''):
        host=up.urlsplit(item.url).hostname
        photos=merge_images(item.url,item.images,item.image)
        # A native thumbnail is not a completed gallery read; retain known photos on failure.
        photo_ids={re.sub(r'/thumb/item/(?:webp|jpeg)/','/item/detail/orig/photos/',p.split('?')[0]) for p in photos}
        if (not photos or len(photo_ids)<2) and host in IMAGE_HOSTS and host not in ('ebay.com','www.ebay.com'):
            queues.setdefault(host,[]).append((index,item))
    ordered=[]
    while any(queues.values()):
        for queue in queues.values():
            if queue:ordered.append(queue.pop(0))
    for index,item in ordered:
        result['attempted']+=1
        try:
            old_photos=merge_images(item.url,item.images,item.image)
            photos=extract_images(item.url,client.page(item.url),item.title,existing=old_photos)
            items[index]=replace(item,images=photos,image=photos[0] if photos else '',
                                 image_checked_at=dt.datetime.now(UTC).isoformat())
            result['with_photos']+=bool(photos)
            result['expanded']+=len(photos)>len(old_photos)
        except Exception:
            result['failed']+=1
            items[index]=replace(item,image_checked_at=dt.datetime.now(UTC).isoformat())
    return result


def price_info(item, fx, config):
    p = amount(item.price)
    if p is None or not item.currency:
        return {'item_cny': None, 'estimated_cny': None, 'budget': 'unknown', 'fx_date': fx.get('date')}
    if item.currency == 'CNY':
        converted = Decimal(p)
    elif item.currency in fx.get('rates', {}) and Decimal(str(fx['rates'][item.currency])) > 0:
        converted = Decimal(p) / Decimal(str(fx['rates'][item.currency]))
    else:
        return {'item_cny': None, 'estimated_cny': None, 'budget': 'unknown', 'fx_date': fx.get('date')}
    estimate = converted + Decimal(str(config['fee_reserve_cny']))
    return {'item_cny': round(float(converted), 2), 'estimated_cny': round(float(estimate), 2),
            'budget': 'within_estimate' if estimate <= Decimal(str(config['budget_cny'])) else 'above_estimate',
            'fx_date': fx.get('date')}


def db_open(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript('''
      CREATE TABLE IF NOT EXISTS inventory(url TEXT PRIMARY KEY, data TEXT NOT NULL, seen_at TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS pending(url TEXT PRIMARY KEY, reason TEXT NOT NULL, data TEXT NOT NULL);
    ''')
    # Preserve the observation baseline when moving a known domain alias to its
    # official host. Otherwise the same listing would appear as a false new find.
    with conn:
        for old in list(conn.execute("SELECT url,data,seen_at FROM inventory WHERE url LIKE 'https://suruga-ya.jp/%'")):
            url = canonical(old['url'])
            current = conn.execute('SELECT data,seen_at FROM inventory WHERE url=?',(url,)).fetchone()
            chosen = current if current and current['seen_at'] >= old['seen_at'] else old
            data = {**json.loads(chosen['data']),'url':url}
            conn.execute('INSERT OR REPLACE INTO inventory VALUES(?,?,?)',(url,json.dumps(data,ensure_ascii=False),chosen['seen_at']))
            pending = conn.execute('SELECT reason,data FROM pending WHERE url=?',(old['url'],)).fetchone()
            if pending:
                event = {**json.loads(pending['data']),'url':url}
                conn.execute('INSERT OR IGNORE INTO pending VALUES(?,?,?)',(url,pending['reason'],json.dumps(event,ensure_ascii=False)))
                conn.execute('DELETE FROM pending WHERE url=?',(old['url'],))
            conn.execute('DELETE FROM inventory WHERE url=?',(old['url'],))
    return conn


def observe(conn, item, info, config, baseline=False):
    previous_row = conn.execute('SELECT data FROM inventory WHERE url=?', (item.url,)).fetchone()
    previous = json.loads(previous_row['data']) if previous_row else None
    if previous and not item.review_attempted_at:
        item = replace(item, review_attempted_at=previous.get('review_attempted_at',''))
    if previous and previous.get('stock') == 'out_of_stock' and item.stock == 'unknown':
        # An unreadable page cannot turn a previously confirmed sold listing back into an active lead.
        item = replace(item, stock='out_of_stock', stock_evidence=previous.get('stock_evidence', ''),
                       checked_at=previous.get('checked_at', ''), link_invalid=previous.get('link_invalid',False))
    if previous and item.stock == 'unknown' and not item.checked_at:
        # Keep the last product photo, but never carry a previous "in stock" claim through a failed read.
        item = replace(item, image=item.image or previous.get('image', ''),
                       price=item.price or previous.get('price'), currency=item.currency or previous.get('currency'),
                       price_type='last_seen' if not item.price and previous.get('price') else item.price_type,
                       checked_at=previous.get('checked_at', ''))
    photos = merge_images(item.url, item.images, item.image,
                          previous.get('images', []) if previous else [], previous.get('image', '') if previous else '')
    item = replace(item, images=photos, image=photos[0] if photos else '',
                   image_checked_at=item.image_checked_at or (previous.get('image_checked_at', '') if previous else ''))
    previous_stock = previous.get('last_confirmed_stock', previous.get('stock')) if previous else None
    last_confirmed_stock = item.stock if item.stock != 'unknown' else previous_stock
    data = {**asdict(item), **info, 'last_confirmed_stock': last_confirmed_stock, 'priority': rank(item, config),
            'sofubi_term_found': regex_match(config['sofubi_regex'], item.title + ' ' + item.description)}
    reason = None
    if item.stock == 'in_stock' and info['budget'] != 'above_estimate':
        if previous is None:
            reason = '首次发现（不等于刚刚上架）'
        elif previous_stock != 'in_stock':
            reason = '重新确认有货'
        elif item.price and previous.get('price') and item.currency and item.currency == previous.get('currency'):
            old, new = Decimal(previous['price']), Decimal(item.price)
            # Web changes track either direction, including changes below the old alert threshold.
            # A last-seen price after a failed read is not a valid comparison baseline.
            if previous.get('price_type') != 'last_seen' and new < old:
                reason = '价格下降'
            elif previous.get('price_type') != 'last_seen' and new > old:
                reason = '价格上涨'
        if reason is None and previous and previous.get('budget') == 'above_estimate' and info['budget'] == 'within_estimate':
            reason = '进入预算估算范围'
    elif item.stock == 'unknown' and config.get('include_unverified', True) and previous is None:
        reason = '待核验线索（库存／价格未知）'
    conn.execute('INSERT OR REPLACE INTO inventory VALUES(?,?,?)',
                 (item.url, json.dumps(data, ensure_ascii=False), dt.datetime.now(UTC).isoformat()))
    if item.stock == 'out_of_stock':
        conn.execute('DELETE FROM pending WHERE url=?', (item.url,))
    if baseline:
        return
    if item.stock in ('out_of_stock', 'preorder') or info['budget'] == 'above_estimate':
        conn.execute('DELETE FROM pending WHERE url=?', (item.url,))
    elif reason:
        conn.execute('INSERT OR REPLACE INTO pending VALUES(?,?,?)',
                     (item.url, reason, json.dumps(data, ensure_ascii=False)))
    else:
        # Pending messages reflect current observations after an earlier delivery failure.
        conn.execute('UPDATE pending SET data=? WHERE url=?', (json.dumps(data, ensure_ascii=False), item.url))
    return reason


def review_inventory(client, config, history, items, started_at, *, include_xianyu):
    """Review current discoveries and known stock, then rotate through older leads."""
    previous = {r['url']: r for r in history}
    candidates = {r['url']: Item(**{k:r[k] for k in Item.__dataclass_fields__ if k in r})
                  for r in history if r.get('stock') != 'out_of_stock'}
    candidates.update(items)
    state = dict(generated_at=started_at, candidates=0, pages_read=0, available=0, sold_out=0,
                 invalid=0, unverified=0, deferred=0, attempted=0, blocked_sources={},
                 recovery_attempts=0, recovered_sources=[])
    queues = defaultdict(deque)
    now = dt.datetime.now(UTC).isoformat()

    def count(item):
        if item.link_invalid:
            state['invalid'] += 1
        elif item.stock == 'out_of_stock':
            state['sold_out'] += 1
        elif item.stock == 'in_stock':
            state['available'] += 1
        else:
            state['unverified'] += 1

    ordered = sorted(candidates.values(), key=lambda i: (
        not (i.listing_checked_at >= started_at or previous.get(i.url, {}).get('stock') == 'in_stock'),
        previous.get(i.url, {}).get('review_attempted_at') or previous.get(i.url, {}).get('checked_at',''),
        i.url))
    for item in ordered:
        was = previous.get(item.url, {})
        is_xianyu = is_xianyu_url(item.url) or item.source == '闲鱼'
        if (is_xianyu and not include_xianyu) or not relevant(item, config) and item.url not in previous:
            continue
        if (was.get('stock') == 'out_of_stock' and item.stock != 'in_stock'
                and item.listing_checked_at < started_at):
            continue  # Retry a terminal record when a current search actually rediscovers it.
        state['candidates'] += 1
        listing_only = item.stock == 'in_stock' and item.stock_evidence == MANDARAKE_LIST_STOCK
        if listing_only:
            # A result card is a lead. Withhold availability until its product page is read.
            item = replace(item, stock='unknown', stock_evidence='',
                           checked_at=was_checked_at(item, previous, started_at))
            items[item.url] = item
        if item.checked_at >= started_at and item.stock != 'unknown':
            count(item)
            items[item.url] = replace(item, review_attempted_at=now)
        elif item.verification_method == 'ebay_api':
            # A failed official API check is not retried against a blocked HTML storefront.
            if item.review_attempted_at >= started_at:
                count(item)
            else:
                state['deferred'] += 1
            items[item.url] = item
        elif is_xianyu or not hasattr(client,'page') or not shopping_link(item.url):
            # Xianyu is verified by its dedicated API pass, never by generic HTML scraping.
            state['deferred'] += 1
        else:
            queues[up.urlsplit(item.url).hostname.removeprefix('www.')].append(item)

    active = deque(queues)
    recovering = {}
    shopify_sources = {s['name'] for s in config['sources'] if s.get('shopify_fallback')}
    while active:
        host = active.popleft()
        queue = queues[host]
        seed = queue.popleft()
        state['attempted'] += 1
        try:
            checked = check_product(client, seed.source, seed.url, seed.source in shopify_sources)
            if recovering.get(host) == 'pending':
                recovering[host] = 'recovered'
                state['recovered_sources'].append(host)
            state['pages_read'] += int(not checked.link_invalid or not checked.stock_evidence.startswith('HTTP '))
            count(checked)
            if checked.stock == 'unknown':
                # Retain this lead, but don't present a previously positive stock check as current.
                merged = replace(seed, stock='unknown', stock_evidence='',
                                 checked_at=was_checked_at(seed, previous, started_at))
            else:
                merged = replace(checked, title=checked.title if relevant(checked,config) else seed.title,
                                 brand=checked.brand or seed.brand, description=checked.description or seed.description,
                                 price=checked.price or seed.price, currency=checked.currency if checked.price else seed.currency,
                                 price_type=checked.price_type if checked.price else seed.price_type,
                                 listing_checked_at=seed.listing_checked_at,
                                 image=checked.image or seed.image,
                                 images=merge_images(seed.url, checked.images, checked.image, seed.images, seed.image))
        except (RuntimeError, ValueError, OSError, TypeError, AttributeError, RecursionError) as exc:
            # One malformed remote page must not prevent the whole batch from publishing.
            merged = replace(seed, stock='unknown', stock_evidence='',
                             checked_at=was_checked_at(seed, previous, started_at))
            if (str(exc) == 'HTTP 429' and failure_metadata(exc)['kind'] == 'rate_limit'
                    and host not in recovering):
                # Retry this exact product after the other active hosts. HTTP.raw
                # preserves the final Retry-After before this recovery request.
                # Do not count a recovered attempt as an unverified product.
                recovering[host] = 'pending'
                state['recovery_attempts'] += 1
                items[seed.url] = replace(merged, review_attempted_at=now)
                queue.appendleft(seed)
                active.append(host)
                continue
            state['unverified'] += 1
            if str(exc) == MANDARAKE_HOME_REDIRECT or str(exc).startswith(
                    ('robots.txt unavailable', 'HTTP 401', 'HTTP 403', 'HTTP 429')):
                state['blocked_sources'][host] = {'deferred':len(queue), 'reason':str(exc)}
                state['deferred'] += len(queue)
                queue.clear()
        items[seed.url] = replace(merged, review_attempted_at=now)
        if queue:
            active.append(host)
    state['remaining_in_queue'] = sum(len(q) for q in queues.values())
    state['deferred'] += state['remaining_in_queue']
    return state


def was_checked_at(seed, previous, started_at):
    return seed.checked_at if seed.checked_at < started_at else previous.get(seed.url, {}).get('checked_at','')


def feishu_payload(title, rows, secret='', timestamp=None):
    body = {'msg_type': 'post', 'content': {'post': {'zh_cn': {'title': title, 'content': rows}}}}
    if secret:
        body['timestamp'] = str(timestamp or int(time.time()))
        key = (body['timestamp'] + '\n' + secret).encode()
        body['sign'] = base64.b64encode(hmac.new(key, b'', hashlib.sha256).digest()).decode()
    return body


def report_rows(events, warnings, config):
    rows = [[{'tag': 'text', 'text': '新发现≠刚上架。估算=货价折合+预留费用，非运费／税费报价；寄中国和审美／品相仍待核验。'}]]
    for event in events:
        item = json.loads(event['data'])
        raw_price = (str(item['price']) + ' ' + str(item['currency'] or '币种未知')) if item['price'] else '价格待核验'
        estimate = ('；估算约¥' + str(item['estimated_cny']) + '（汇率日' + str(item.get('fx_date')) + '）') if item.get('estimated_cny') is not None else ''
        rows.append([{'tag': 'text', 'text': '【' + event['reason'] + '】' + item['title'][:160]}])
        stock = {'in_stock': '网页标注有货', 'unknown': '库存待核验', 'out_of_stock': '缺货', 'preorder': '预售'}.get(item['stock'], '待核验')
        if not item.get('sofubi_term_found'):
            stock += '／材质描述待核验'
        rows.append([{'tag': 'text', 'text': item['source'] + '｜' + stock + '｜' + raw_price + estimate}])
        rows.append([{'tag': 'a', 'text': '打开商品核对', 'href': item['url']}])
    if not events:
        rows.append([{'tag': 'text', 'text': '本轮没有新增候选；不是全市场无上新的证明。'}])
    if warnings:
        summary = '；'.join(warnings[:6])[:900]
        rows.append([{'tag': 'text', 'text': '覆盖状态／异常：' + summary}])
    return rows


def send_feishu(client, title, rows):
    hook = os.environ.get('FEISHU_WEBHOOK', '')
    if not re.fullmatch(r'https://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]+', hook):
        raise ValueError('Set a valid FEISHU_WEBHOOK in your local environment')
    body = feishu_payload(title, rows, os.environ.get('FEISHU_SECRET', ''))
    raw = json.dumps(body, ensure_ascii=False).encode()
    if len(raw) >= 19000:
        raise ValueError('Feishu message size cap reached; reduce max_notifications')
    # POST redirects are not followed; the hook and secret are never logged.
    response = json.loads(client.raw(hook, {'Content-Type': 'application/json'}, raw)[0])
    if response.get('code', response.get('StatusCode')) != 0:
        raise RuntimeError('Feishu business error ' + str(response.get('code', response.get('StatusCode'))))


def load_env(path):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            if re.fullmatch('[A-Z_][A-Z0-9_]*', key.strip()):
                os.environ.setdefault(key.strip(), value.strip().strip('"\''))


def is_xianyu_url(url):
    host = up.urlsplit(url).hostname or ''
    return host == 'goofish.com' or host.endswith('.goofish.com') or host == '2.taobao.com'


def run(config, client, conn, dry_run=False, baseline=False, only=None, *, web_report=False,
        include_xianyu=True):
    run_clock = time.monotonic()
    started_at = dt.datetime.now(UTC).isoformat()
    warnings, all_items, coverage = [], {}, []
    history, stock_recheck = [], None
    discovered = []
    pool = getattr(client, 'source_pool', None)
    catalog_jobs = {}
    if pool:
        for source in config['sources']:
            if source.get('enabled', True) and (not only or source['name'] == only):
                collect = {'catalog': collect_catalog, 'rss': collect_rss}.get(source['kind'])
                if collect:
                    host = up.urlsplit((source.get('pages') or [source.get('url', '')])[0]).hostname
                    catalog_jobs[source['name']] = pool.submit(host, collect, source)
    if not only:
        history = [json.loads(row['data']) for row in conn.execute('SELECT data FROM inventory')]
        ebay_job = pool.submit('api.ebay.com', collect_ebay, config, history) if pool else None
        native_jobs = []
        if pool and config.get('native_search', {}).get('enabled'):
            for platform, host in [('mercari', 'jp.mercari.com'), ('mandarake', MANDARAKE_HOST),
                                   ('yahoo', 'auctions.yahoo.co.jp'),
                                   ('paypay', 'paypayfleamarket.yahoo.co.jp')]:
                native_jobs.append(pool.submit(host, collect_native_marketplaces,
                                               config, platforms=[platform]))
        # SQLite counters stay on the owning thread while other sources run.
        xianyu_results = (collect_xianyu(client, config, conn, history)
                          if include_xianyu and pool else None)
        official, official_coverage, official_notes = (ebay_job.result() if ebay_job else
                                                       collect_ebay(client, config, history))
        coverage.append(official_coverage); warnings.extend(official_notes)
        if include_xianyu:
            xianyu, xianyu_coverage, xianyu_notes = (xianyu_results if xianyu_results is not None
                                                     else collect_xianyu(client, config, conn, history))
            official.extend(xianyu)
            coverage.append(xianyu_coverage); warnings.extend(xianyu_notes)
        if native_jobs:
            native, native_coverage, native_notes = [], [], []
            for job in native_jobs:
                items, states, notes = job.result()
                native.extend(items); native_coverage.extend(states); native_notes.extend(notes)
            order = {'yahoo': 0, 'paypay': 1, 'mercari': 2, 'mandarake': 3}
            native_coverage.sort(key=lambda state: order[state['platform']])
        else:
            native, native_coverage, native_notes = collect_native_marketplaces(client,config)
        if native_coverage:
            watched = list(mandarake_watch_seeds(config, native, history))
            native.extend(watched)
            for row in native_coverage:
                if row['platform'] == 'mandarake':
                    row['saved_watch_items'] = len(watched)
        coverage.extend(native_coverage); warnings.extend(native_notes)
        discovered, notes = collect_search(client, config, usage_conn=conn, initial_items=native, api_items=official)
        warnings.extend(notes)
        coverage.extend(getattr(client, 'search_state', {}).get('platforms', []))
        for c in native_coverage:
            indexed = next((r for r in getattr(client, 'search_state', {}).get('platforms', [])
                            if r['source'] == next(p['name'] for p in MARKETPLACES if p['id'] == c['platform'])), {})
            c['products_checked'] = indexed.get('products_checked', 0)
    for source in config['sources']:
        if not source.get('enabled', True) or only and source['name'] != only:
            continue
        try:
            if source['kind'] == 'catalog':
                items, notes = (catalog_jobs[source['name']].result() if source['name'] in catalog_jobs
                                else collect_catalog(client, source))
            elif source['kind'] == 'rss':
                items, notes = (catalog_jobs[source['name']].result() if source['name'] in catalog_jobs
                                else collect_rss(client, source))
            else:
                raise ValueError('Unknown source kind')
            coverage.append({'source': source['name'], 'status': 'partial' if notes else 'checked', 'products_checked': len(items)})
            warnings.extend(notes)
            for item in items:
                all_items[item.url] = item
        except Exception as exc:
            coverage.append({'source': source['name'], 'status': 'failed', 'error_type': type(exc).__name__})
            warnings.append(source['name'] + ': source failed (' + str(exc)[:120] + ')')
    if not only:
        for item in discovered:
            if item.url not in all_items or all_items[item.url].stock == 'unknown':
                all_items[item.url] = item
    if not include_xianyu:
        all_items = {url: item for url, item in all_items.items()
                     if not is_xianyu_url(url) and item.source != '闲鱼'}
    if not only:
        stock_recheck = review_inventory(client, config, history, all_items, started_at,
                                         include_xianyu=include_xianyu)
        if stock_recheck['invalid'] or stock_recheck['deferred'] or stock_recheck['unverified']:
            warnings.append(f"商品复核：{stock_recheck['invalid']} 条链接已失效，"
                            f"{stock_recheck['unverified']} 件库存待核验，"
                            f"{stock_recheck['deferred']} 件未完成复核。")
        for host, block in stock_recheck['blocked_sources'].items():
            warnings.append(f"{host}：来源停止响应（{block['reason']}），未复核 {block['deferred']} 件。")
        if stock_recheck['remaining_in_queue']:
            warnings.append(f"复核任务未完成，剩余 {stock_recheck['remaining_in_queue']} 件未检查。")
    # Use already observed photos before deciding which rows need network enrichment.
    # Reusing a photo must not renew the listing's price or stock evidence.
    for row in conn.execute('SELECT url,data FROM inventory'):
        if row['url'] in all_items:
            item=all_items[row['url']]; old=json.loads(row['data'])
            photos=merge_images(item.url,item.images,item.image,old.get('images',[]),old.get('image',''))
            all_items[item.url]=replace(item,images=photos,image=photos[0] if photos else '',
                                       image_checked_at=item.image_checked_at or old.get('image_checked_at',''))
    image_state = {'attempted':0,'with_photos':0,'failed':0}
    if isinstance(client, HTTP) and config.get('image_enrichment', {}).get('enabled', False):
        previous_hosts=client.allowed_hosts
        client.allowed_hosts=IMAGE_HOSTS
        try:
            photo_items=[i for i in all_items.values() if i.stock != 'out_of_stock' and relevant(i,config)]
            image_state=enrich_photos(client,photo_items)
            all_items.update({i.url:i for i in photo_items})
        finally:
            client.allowed_hosts=previous_hosts
    try:
        fx = client.api(config['fx_url'])
        if fx.get('base') != 'CNY':
            raise ValueError('Unexpected FX base')
        if (dt.date.today() - dt.date.fromisoformat(fx['date'])).days > 7:
            raise ValueError('FX data older than seven days')
    except Exception:
        fx = {'rates': {}}
        warnings.append('FX unavailable or stale: no currency conversion; prices require manual review')
    relevant_items = [item for item in all_items.values() if relevant(item, config)]
    relevant_urls = {item.url for item in relevant_items}
    # Refresh previously tracked stock even if metadata later loses a keyword.
    tracked = {row['url'] for row in conn.execute('SELECT url FROM inventory')}
    changed_urls = set()
    for item in all_items.values():
        if item.url in relevant_urls:
            if observe(conn, item, price_info(item, fx, config), config, baseline):
                changed_urls.add(item.url)
        elif item.url in tracked:
            observe(conn, item, price_info(item, fx, config), config, baseline=True)
            conn.execute('DELETE FROM pending WHERE url=?', (item.url,))
    conn.commit()
    pending = list(conn.execute('SELECT * FROM pending'))
    # Current observations outrank stale items after a source outage.
    now_urls = set(all_items)
    verified = [r for r in pending if r['url'] in now_urls and json.loads(r['data'])['stock'] == 'in_stock']
    unverified = [r for r in pending if r['url'] in now_urls and json.loads(r['data'])['stock'] == 'unknown']
    order = lambda r: -json.loads(r['data']).get('priority', 0)
    eligible = sorted(verified, key=order) + sorted(unverified, key=order)
    notification_items = eligible[:config['max_notifications']]
    if web_report:
        selected = [r for r in verified if r['url'] in changed_urls
                    and json.loads(r['data']).get('checked_at', '') >= started_at]
    else:
        selected = notification_items
    if len(pending) > len(eligible):
        warnings.append('Some pending items are deferred or could not be rechecked this run')
    rows = report_rows(notification_items, warnings, config)
    title = 'Sofubi 全球发现 ' + dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).strftime('%Y-%m-%d')
    output = {'title': title, 'mode': 'dry_run' if dry_run else 'baseline' if baseline else 'send',
              'started_at': started_at, 'coverage': coverage, 'warnings': warnings,
              'execution_policy': {'priority':'accuracy_and_completeness', 'internal_query_limit':None,
                                   'internal_page_limit':None, 'internal_quota':None, 'runtime_limit_seconds':None},
              'web_search': getattr(client, 'search_state', {'status': 'skipped', 'provider': None}),
              'image_enrichment': image_state,
              'candidate_products': len(all_items),
              'checked_products': sum(bool(i.checked_at and i.checked_at >= started_at) for i in all_items.values()),
              'matching_products': len(relevant_items),
              'request_retries': dict(getattr(client,'retry_counts',{})),
              'performance': {'elapsed_seconds': round(time.monotonic() - run_clock, 3),
                              'source_parallelism': 4 if pool else 1,
                              'source_tasks': pool.summary() if pool else {},
                              'request_metrics': dict(getattr(client, 'metrics', {})),
                              'strategy': 'parallel_hosts_serial_per_host' if pool else 'serial_baseline'},
              'events': [{'reason': r['reason'], **json.loads(r['data'])} for r in selected],
              'message': feishu_payload(title, rows)}
    if stock_recheck is not None:
        output['stock_recheck'] = stock_recheck
    if not dry_run and not baseline:
        send_feishu(client, title, rows)
        conn.executemany('DELETE FROM pending WHERE url=?', [(r['url'],) for r in notification_items])
        conn.commit()
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='config.json')
    parser.add_argument('--db', default='state.sqlite3')
    parser.add_argument('--out', default='latest.json')
    parser.add_argument('--dry-run', action='store_true', help='Read public sources; never send or update persistent state')
    parser.add_argument('--baseline', action='store_true', help='Record existing stock without sending')
    parser.add_argument('--source', help='Run one named catalog/feed source for diagnostics')
    args = parser.parse_args()
    config_path = Path(args.config).resolve()
    config = json.loads(config_path.read_text())
    load_env(config_path.parent / '.env')
    if not args.dry_run and not args.baseline and not os.environ.get('FEISHU_WEBHOOK'):
        parser.error('Configure FEISHU_WEBHOOK first, or use --dry-run / --baseline')
    # Prevent overlapping scheduled jobs. An existing lock is never silently stolen.
    lock_path = Path(str(Path(args.db).resolve()) + '.lock')
    lock_fd = None
    if not args.dry_run:
        try:
            lock_fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(lock_fd, str(os.getpid()).encode())
        except FileExistsError:
            parser.error('Another run may be active; inspect the .lock file before retrying')
    try:
        if args.dry_run:
            conn = db_open(':memory:')
            if Path(args.db).exists():
                original = sqlite3.connect('file:' + str(Path(args.db).resolve()) + '?mode=ro', uri=True)
                original.backup(conn); original.close()
        else:
            conn = db_open(args.db)
        client = HTTP(config.get('timeout_seconds', 12))
        try:
            result = run(config, client, conn, args.dry_run, args.baseline, args.source)
        finally:
            client.close()
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2))
        conn.close()
        print(json.dumps({k: result[k] for k in ['mode', 'checked_products', 'matching_products', 'coverage']}, ensure_ascii=False))
        print('Report saved:', args.out, '| events:', len(result['events']), '| source warnings:', len(result['warnings']))
    finally:
        if lock_fd is not None:
            os.close(lock_fd); lock_path.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
