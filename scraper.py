#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
m3u8scrapper - Geliştirilmiş Versiyon
sites.json icindeki sayfalari tarar, m3u8 kaynaklarini bulur,
docs/streams.json icine biriktirir.
"""

import base64
import json
import os
import re
import time
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import requests

# Playwright opsiyonel
try:
    from playwright.sync_api import sync_playwright
    HAS_PW = True
except ImportError:
    HAS_PW = False

# ---------- Yapılandırma ----------
ROOT = os.path.dirname(os.path.abspath(__file__))
SITES_PATH = os.path.join(ROOT, "sites.json")
OUT_PATH = os.path.join(ROOT, "docs", "streams.json")

MAX_PAGES = 40
MAX_DEPTH = 2
MAX_PER_SITE = 400
MAX_KEEP = 5000
PAGE_BUDGET = 150       # site basina saniye butcesi
REQUEST_TIMEOUT = 20

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Token anahtarları: Bu parametreler URL değişse de yayının aynı olduğunu varsayar
TOKEN_KEYS = {"token", "t", "sig", "signature", "expires", "expire", "exp",
              "e", "hash", "h", "key", "auth", "ts", "time", "_", "v",
              "st", "hdnts", "wmsauthsign"}

# Regex'ler
M3U8_ABS = re.compile(r"""https?://[^\s"'`<>\\]+?\.m3u8[^\s"'`<>\\]*""", re.I)
M3U8_REL = re.compile(r"""["']([^"'\s<>\\]+?\.m3u8[^"'\s<>\\]*)["']""", re.I)
IFRAME_RE = re.compile(r"""<iframe[^>]+?src\s*=\s*["']([^"']+)["']""", re.I)
B64_RE = re.compile(r"""["']([A-Za-z0-9+/]{48,}={0,2})["']""")

# Oynat butonu selector'ları
DEFAULT_PLAY = [
    "video", ".vjs-big-play-button", ".jw-icon-display", ".flowplayer",
    ".play-btn", ".play-button", ".player-play", "[class*='play']",
    "[aria-label*='lay']", "[title*='lay']", "button",
]

AUTOPLAY_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.open = (u) => { window.location.href = u || window.location.href; return window; };
"""

# Logging ayarı
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


# ---------- Yardımcı Fonksiyonlar ----------

def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "tr,en;q=0.9",
    })
    return s

def fetch_text(session, url, referer=None, timeout=REQUEST_TIMEOUT, retries=2):
    """Hata yönetimi eklenmiş fetch fonksiyonu."""
    last_exception = None
    for attempt in range(retries):
        try:
            h = {"Referer": referer} if referer else {}
            r = session.get(url, timeout=timeout, headers=h, allow_redirects=True)
            if r.status_code >= 400:
                logger.warning(f"HTTP {r.status_code} for {url}")
                return None
            if r.encoding is None:
                r.encoding = r.apparent_encoding or "utf-8"
            return r.text[:4_000_000]
        except Exception as exc:
            last_exception = exc
            if attempt < retries - 1:
                time.sleep(1)
    logger.error(f"Failed to fetch {url}: {last_exception}")
    return None

def probe(session, url, referer=None):
    """M3U8 dosyasının canlı olup olmadığını kontrol eder."""
    try:
        h = {"Referer": referer} if referer else {}
        r = session.get(url, timeout=15, headers=h, stream=True)
        head = r.raw.read(4096, decode_content=True) or b""
        r.close()
        return r.status_code < 400 and b"#EXTM3U" in head
    except Exception:
        return False

def candidates_from_text(text, base):
    if not text:
        return set()
    # Escape karakterlerini temizle
    t = text.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
    found = set(M3U8_ABS.findall(t)) | set(M3U8_REL.findall(t))
    out = set()
    for u in found:
        u = u.strip().rstrip(",;'\"")
        if u.startswith("//"):
            u = "https:" + u
        full = urljoin(base, u)
        if urlparse(full).scheme in ("http", "https"):
            out.add(full)
    return out

def base64_hits(text, base):
    out = set()
    for blob in B64_RE.findall(text or ""):
        # Base64 URL'ler genellikle aHR0c (http) ile başlar
        if "aHR0c" not in blob[:16]:
            continue
        try:
            dec = base64.b64decode(blob + "=" * (-len(blob) % 4)).decode("utf-8", "ignore")
        except Exception:
            continue
        out |= candidates_from_text(dec, base)
    return out

def stream_key(url):
    """Token'ları filtreleyerek benzersiz bir anahtar oluşturur."""
    p = urlparse(url)
    params = sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                    if k.lower() not in TOKEN_KEYS)
    return urlunparse((p.scheme, p.netloc.lower(), p.path, "", urlencode(params), ""))

def harvest_html(html, base, hits):
    urls = candidates_from_text(html, base)
    if not urls:
        urls = base64_hits(html, base)
    for u in urls:
        hits.setdefault(stream_key(u), (u, base))


# ---------- Mod 1: Statik HTTP ----------

def scan_site_http(session, site):
    name = site.get("name") or urlparse(site["url"]).netloc
    start = site["url"]
    depth_limit = int(site.get("depth", MAX_DEPTH))
    queue = [(start, 0)]
    seen, hits = set(), {}

    while queue and len(seen) < MAX_PAGES and len(hits) < MAX_PER_SITE:
        page, depth = queue.pop(0)
        if page in seen:
            continue
        seen.add(page)
        
        html = fetch_text(session, page, referer=start)
        if not html:
            continue

        harvest_html(html, page, hits)

        if depth < depth_limit:
            for src in IFRAME_RE.findall(html):
                nxt = urljoin(page, src.strip())
                if urlparse(nxt).scheme in ("http", "https") and nxt not in seen:
                    queue.append((nxt, depth + 1))
        time.sleep(0.4) # Rate limiting

    logger.info(f"  {name} [http]: {len(seen)} sayfa, {len(hits)} m3u8")
    return name, list(hits.values())


# ---------- Mod 2: Tarayıcı (Playwright) ----------

class NetSniff:
    """Bir sayfadaki m3u8 isteklerini ve api cevaplarini yakalar."""

    def __init__(self, page, hits):
        self.page = page
        self.hits = hits
        self.responses = []
        self._on_request = self._handle_request
        self._on_response = self._handle_response
        page.on("request", self._on_request)
        page.on("response", self._on_response)

    def _add(self, url, src):
        if not url or url.startswith("blob:"):
            return
        # URL içindeki m3u8'leri yakala
        for u in candidates_from_text(url, src or self.page.url):
            self.hits.setdefault(stream_key(u), (u, src or self.page.url))

    def _handle_request(self, req):
        try:
            if ".m3u8" in req.url.lower():
                try:
                    src = req.frame.url
                except Exception:
                    src = self.page.url
                self._add(req.url, src)
        except Exception:
            pass

    def _handle_response(self, resp):
        try:
            # Sadece ilgili kaynak tiplerini yakala
            if resp.request.resource_type in ("xhr", "fetch", "document") and len(self.responses) < 250:
                self.responses.append(resp)
        except Exception:
            pass

    def drain(self):
        # Biriken response'ları işle
        while self.responses:
            resp = self.responses.pop(0)
            try:
                ct = (resp.headers or {}).get("content-type", "").lower()
                # Sadece metin/json içeriklerini incele
                if not any(k in ct for k in ("json", "javascript", "mpegurl", "text/plain", "octet-stream")):
                    continue
                
                # Çok büyük gövdeleri okuma (performans için)
                if resp.body_size and resp.body_size > 600_000:
                    continue
                    
                body = resp.text()
                if body and ".m3u8" in body.lower():
                    self._add(None, resp.url)
                    for u in candidates_from_text(body, resp.url):
                        self.hits.setdefault(stream_key(u), (u, self.page.url))
            except Exception:
                continue

    def detach(self):
        """Olay dinleyicilerini kaldır (hafıza kaçağını önle)."""
        try:
            self.page.remove_listener("request", self._on_request)
            self.page.remove_listener("response", self._on_response)
        except Exception:
            pass


def try_click(page, selectors, limit=4):
    clicked = 0
    for sel in selectors or DEFAULT_PLAY:
        try:
            els = page.query_selector_all(sel)
        except Exception:
            continue
        for el in els[:limit]:
            try:
                if not el.is_visible():
                    continue
                el.click(timeout=1200, force=True)
                clicked += 1
                page.wait_for_timeout(700)
            except Exception:
                continue
    return clicked

def harvest_dom(page, hits):
    try:
        srcs = page.evaluate("""() => {
            const out = [];
            document.querySelectorAll('video, source, iframe').forEach(el => {
                if (el.currentSrc) out.push(el.currentSrc);
                if (el.src) out.push(el.src);
                if (el.dataset && el.dataset.src) out.push(el.dataset.src);
            });
            try { document.querySelectorAll('*').forEach(el => {
                const h = el.getAttribute && el.getAttribute('data-hls');
                if (h) out.push(h);
            }); } catch (e) {}
            return out;
        }""")
        for s in srcs or []:
            for u in candidates_from_text(str(s), page.url):
                hits.setdefault(stream_key(u), (u, page.url))
    except Exception:
        pass

def hrefs_of(page, selector, limit):
    out = []
    try:
        for el in page.query_selector_all(selector)[:limit]:
            try:
                href = el.get_attribute("href")
            except Exception:
                href = None
            if not href:
                continue
            full = urljoin(page.url, href)
            if urlparse(full).scheme in ("http", "https") and full not in out:
                out.append(full)
    except Exception:
        pass
    return out


def scan_site_browser(pw, site):
    name = site.get("name") or urlparse(site["url"]).netloc
    start = site["url"]
    hits = {}
    deadline = time.time() + float(site.get("budget", PAGE_BUDGET))
    wait_ms = int(float(site.get("wait", 5)) * 1000)
    plays = site.get("play") or DEFAULT_PLAY

    browser = pw.chromium.launch(headless=True, args=[
        "--no-sandbox",
        "--disable-blink-features=AutomationControlled",
        "--autoplay-policy=no-user-gesture-required",
        "--mute-audio",
    ])
    ctx = browser.new_context(
        user_agent=UA, locale="tr-TR", ignore_https_errors=True,
        viewport={"width": 1366, "height": 800},
    )
    ctx.add_init_script(AUTOPLAY_JS)
    ctx.set_default_timeout(8000)
    
    # Resim/font yükleme engeli
    ctx.route("**/*", lambda route: route.abort()
              if route.request.resource_type in ("image", "font")
              else route.continue_())

    try:
        page = ctx.new_page()
        sn = NetSniff(page, hits)
        logger.info(f"  {name} [browser] aciliyor: {start}")
        page.goto(start, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)
        sn.drain()
        
        try:
            harvest_html(page.content(), page.url, hits)
        except Exception:
            pass

        n = try_click(page, plays)
        page.wait_for_timeout(wait_ms)
        sn.drain()
        harvest_dom(page, hits)
        logger.info(f"    tiklandi: {n}, simdiye kadar: {len(hits)} m3u8")

        # Kanal listesi varsa detay sayfalarina gir
        sel, maxv = site.get("link_selector"), int(site.get("max_videos", 0))
        if sel and maxv:
            for href in hrefs_of(page, sel, maxv):
                if time.time() > deadline:
                    logger.info("    sure butcesi doldu")
                    break
                p2 = ctx.new_page()
                sn2 = NetSniff(p2, hits)
                try:
                    p2.goto(href, wait_until="domcontentloaded", timeout=30000)
                    p2.wait_for_timeout(1500)
                    sn2.drain()
                    try_click(p2, plays)
                    p2.wait_for_timeout(wait_ms)
                    sn2.drain()
                    harvest_dom(p2, hits)
                    logger.info(f"    detay: {href} -> {len(hits)} m3u8")
                except Exception as exc:
                    logger.error(f"    ! {href} -> {exc}")
                finally:
                    sn2.detach() # Önemli: Listener'ları kaldır
                    p2.close()
                    
       
