"""Extract photos tied to the current public product, never recommendation thumbnails."""
from html.parser import HTMLParser
import html
import json
import re
import urllib.parse as up
from native_marketplaces import safe_image_url



def image_values(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for child in value:
            yield from image_values(child)
    elif isinstance(value, dict):
        for key in ('contentUrl', 'url', 'src', 'imageUrl', 'image_url', 'original', 'thumbnailUrl'):
            if key in value:
                yield from image_values(value[key])


def merge_images(url, *groups):
    result = []
    for group in groups:
        for value in image_values(group):
            normalized = safe_image_url(url, value)
            if normalized and normalized not in result:
                result.append(normalized)
    return result


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def same_product(value, url):
    if not isinstance(value, str):
        return False
    a, b = up.urlsplit(up.urljoin(url, value)), up.urlsplit(url)
    return (a.hostname, a.path.rstrip('/'), up.parse_qs(a.query)) == (b.hostname, b.path.rstrip('/'), up.parse_qs(b.query))


class PhotoPage(HTMLParser):
    VOID = {'img','meta','link','source','br','hr','input','area','base','wbr'}
    def __init__(self, url, title):
        super().__init__(convert_charrefs=True)
        self.url, self.title = url, re.sub(r'\s+', ' ', title).strip()
        self.stack, self.meta, self.photos, self.json = [], [], [], []
        self.script = None

    def handle_starttag(self, tag, attrs):
        a = {key: value or '' for key, value in attrs}
        identity = ' '.join(str(a.get(k) or '') for k in ('class','id','data-testid','itemprop'))
        inherited = self.stack[-1] if self.stack else {'ignore':False, 'gallery':False}
        ignore = inherited['ignore'] or tag in ('nav','header','footer','aside') or bool(re.search(
            r'(?:^|[ _-])(?:related|recommendations?|upsells?|cross-sells?|recently-viewed)(?:[ _-]|$)',identity,re.I))
        if tag == 'a' and a.get('href'):
            path=up.urlsplit(up.urljoin(self.url,a['href'])).path
            if re.search(r'/(?:products?|item|auction)/',path) and not same_product(a['href'],self.url):
                ignore=True
        gallery = inherited['gallery'] or bool(re.search(
            r'product[-_ ]*(?:single[-_]*)?(?:image|photo|media|gallery)|woocommerce-product-gallery|main-pro-img|item-image|item-photo|image-gallery',identity,re.I))
        if tag == 'meta':
            key=(a.get('property') or a.get('name') or '').lower()
            if key in ('og:image:secure_url','og:image','og:image:url','twitter:image','twitter:image:src'):
                self.meta.append((key,a.get('content','')))
        if tag in ('img','source') and not ignore:
            alt=re.sub(r'\s+',' ',a.get('alt','')).strip()
            title_match = len(self.title)>=8 and (alt==self.title or alt.startswith(self.title+'_') or alt.startswith(self.title+' '))
            explicit = 'image' in a.get('itemprop','').split() or any(k in a for k in ('data-gallery-main','data-lightbox-img'))
            if gallery or title_match or explicit:
                for key in ('data-zoom-image','zoom-photo-url','data-large_image','data-original','data-src','data-lazy-src','src','main-photo-url'):
                    self.photos.append(a.get(key,''))
                for key in ('srcset','data-srcset'):
                    self.photos.extend(part.strip().split()[0] for part in reversed(a.get(key,'').split(',')) if part.strip())
        if tag=='script' and a.get('type','').lower() in ('application/ld+json','application/json'):
            self.script=[]
        if tag not in self.VOID:
            self.stack.append({'tag':tag,'ignore':ignore,'gallery':gallery})

    def handle_data(self,text):
        if self.script is not None:
            self.script.append(text)

    def handle_endtag(self,tag):
        if tag=='script' and self.script is not None:
            try:self.json.append(json.loads(''.join(self.script)))
            except (ValueError,TypeError):pass
            self.script=None
        for index in range(len(self.stack)-1,-1,-1):
            if self.stack[index]['tag']==tag:
                self.stack=self.stack[:index]
                break

    def handle_startendtag(self,tag,attrs):
        self.handle_starttag(tag,attrs)
        if tag not in self.VOID:self.handle_endtag(tag)


def extract_images(url, content, title='', existing=()):
    page=PhotoPage(url,title);page.feed(content)
    records=[node for root in page.json for node in walk(root)]
    products=[n for n in records if 'Product' in ([n.get('@type')] if isinstance(n.get('@type'),str) else n.get('@type') or [])]
    chosen=[n for n in products if same_product(n.get('url'),url)]
    if not chosen and len(products)==1 and not products[0].get('url'):
        chosen=products
    structured=[n.get('image') for n in chosen]
    parts=up.urlsplit(url);identity=parts.path.rstrip('/').rsplit('/',1)[-1]
    # Hydrated product data must carry this exact item id, URL, or Shopify handle.
    for node in records:
        matches=same_product(node.get('url'),url)
        matches=matches or any(str(node.get(k,''))==identity for k in ('itemId','item_id','auctionId','productId'))
        if parts.path.startswith('/item/m'):
            matches=matches or str(node.get('id',''))==identity
        if '/products/' in parts.path:
            matches=matches or node.get('handle')==identity
        if matches:
            structured.extend(node.get(k) for k in ('image','images','photos','imageUrls','image_urls','featured_image'))
    # Only Mercari CDN photos containing the current item id are accepted from hydration text.
    matching=[]
    if parts.hostname=='jp.mercari.com' and re.fullmatch(r'm\d+',identity):
        unescaped=html.unescape(content.replace('\\/','/'))
        for value in re.findall(r'https://static\.mercdn\.net/[^"\\<>\s]+',unescaped):
            if re.search(r'/'+re.escape(identity)+r'_\d+\.',value):matching.append(value)
    meta=[v for k,v in page.meta if k=='og:image:secure_url']+[v for k,v in page.meta if k!='og:image:secure_url']
    return merge_images(url,structured,meta,page.photos,matching,existing)
