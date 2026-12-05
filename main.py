#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
M3U8 Sentinel: Otomatik M3U8 Kaynak Takipçisi
- Playwright ile JS-rendered sayfaları tarar.
- Network trafiğini dinler (F12 > Network mantığı).
- Değişen token'ları filtreler, sabit stream key üretir.
- Sonucu docs/streams.json ve docs/index.html olarak yayınlar.
"""

import base64
import json
import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import requests

try:
    from playwright.sync_api import sync_playwright
    HAS_PW = True
except ImportError:
    HAS_PW = False

# ---------- KONFİGÜRASYON ----------
ROOT = os.path.dirname(os.path.abspath(__file__))
SITES_PATH = os.path.join(ROOT, "sites.json")
OUT_DIR = os.path.join(ROOT, "docs")
OUT_JSON = os.path.join(OUT_DIR, "streams.json")
OUT_HTML = os.path.join(OUT_DIR, "index.html")

# Sınırlamalar
MAX_PER_SITE = 200
MAX_KEEP = 5000
PAGE_BUDGET = 120  # Site başına saniye

# Tarayıcı Kimliği (Anti-bot için)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# URL'de değişen token parametreleri (Bu parametreler key'den çıkarılır)
TOKEN_KEYS = {"token", "t", "sig", "signature", "expires", "expire", "exp",
              "e", "hash", "h", "key", "auth", "ts", "time", "_", "v",
              "st", "hdnts", "wmsauthsign", "wmsauthsign", "policy", "ckey", "ccode"}

# Regex'ler
M3U8_ABS = re.compile(r"""https?://[^\s"'`<>\\]+?\.m3u8[^\s"'`<>\\]*""", re.I)
M3U8_REL = re.compile(r"""["']([^"'\s<>\\]+?\.m3u8[^"'\s<>\\]*)["']""", re.I)
B64_RE = re.compile(r"""["']([A-Za-z0-9+/]{48,}={0,2})["']""")

# Playwright otomatik oynatma ve anti-detektif scripti
AUTOPLAY_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
// Video otomatik başlatma
document.addEventListener('DOMContentLoaded', () => {
    const videos = document.querySelectorAll('video');
    videos.forEach(v => {
        v.muted = true;
        v.play().catch(e => console.log('Play fail', e));
    });
});
"""

# ---------- YARDIMCILAR ----------

def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "tr,en;q=0.9",
    })
    return s

def clean_url(url):
    """URL'den gereksiz karakterleri temizle."""
    return url.strip().rstrip(",;'\"").replace("\\/", "/")

def extract_m3u8s(text, base_url):
    """Metinden M3U8 linklerini çıkarır."""
    found = set()
    if not text: return found
    
    # 1. Direkt HTTP(s) linkleri
    found.update(M3U8_ABS.findall(text))
    
    # 2. Tek/Çift tırnak içindeki göreceli linkler
    found.update(M3U8_REL.findall(text))
    
    # 3. Base64 gizlenmiş linkler (Bazı siteler bunu kullanır)
    for blob in B64_RE.findall(text):
        if "aHR0c" not in blob[:16]: # 'http' başlangıcı kontrolü
            continue
        try:
            dec = base64.b64decode(blob + "=" * (-len(blob) % 4)).decode("utf-8", "ignore")
            found.update(extract_m3u8s(dec, base_url))
        except:
            pass
            
    # 4. Göreceli linkleri mutlak hale getir
    final = set()
    for u in found:
        u = clean_url(u)
        if u.startswith("//"):
            u = "https:" + u
        full = urljoin(base_url, u)
        if urlparse(full).scheme in ("http", "https"):
            final.add(full)
    return final

def get_stream_key(url):
    """
    Sabit bir stream key üretir.
    Token, zaman damgası gibi değişen parametreleri atarak
    aynı kanalın 'yeni' olduğunu düşünmememizi sağlar.
    """
    p = urlparse(url)
    params = parse_qsl(p.query, keep_blank_values=True)
    stable_params = [(k, v) for k, v in params if k.lower() not in TOKEN_KEYS]
    stable_params.sort()
    return urlunparse((p.scheme, p.netloc.lower(), p.path, "", urlencode(stable_params), ""))

def probe_stream(session, url, referer=None):
    """M3U8 linkinin şu an canlı olup olmadığını kontrol eder."""
    try:
        headers = {"User-Agent": UA}
        if referer:
            headers["Referer"] = referer
        r = session.get(url, timeout=10, headers=headers, stream=True)
        if r.status_code >= 400:
            return False
        # İlk 2KB oku, #EXTM3U etiketi var mı bak
        head = r.raw.read(2048, decode_content=True) or b""
        r.close()
        return b"#EXTM3U" in head
    except Exception:
        return False

# ---------- TARAICI MOTORU (PLAYWRIGHT) ----------

class StreamSniffer:
    def __init__(self, page, hits):
        self.page = page
        self.hits = hits
        self.responses = []
        page.on("response", self._on_response)
        page.on("request", self._on_request)

    def _add_candidate(self, url, source_page):
        if not url or url.startswith("blob:"):
            return
        for u in extract_m3u8s(url, source_page):
            key = get_stream_key(u)
            if key not in self.hits:
                self.hits[key] = {"url": u, "page": source_page, "key": key}

    def _on_request(self, req):
        # Tarayıcının istediği m3u8 dosyalarını yakala
        if ".m3u8" in req.url.lower():
            try:
                src = req.frame.url
            except:
                src = self.page.url
            self._add_candidate(req.url, src)

    def _on_response(self, resp):
        # API veya JS içinde gömülü m3u8 linklerini yakala
        try:
            if resp.request.resource_type in ("xhr", "fetch", "document"):
                body = resp.text()
                if ".m3u8" in body:
                    self._add_candidate(body, resp.url)
        except:
            pass

    def scan_page(self, url, timeout_ms=10000):
        try:
            self.page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            # Sayfa yüklenene kadar bekle
            self.page.wait_for_timeout(2000)
            
            # Video varsa oynatmaya çalış (JS tetikleyici için)
            self.page.evaluate("""() => {
                document.querySelectorAll('video').forEach(v => {
                    v.muted = true;
                    v.play().catch(()=>{});
                });
            }""")
            
            # Oynat butonuna tıkla (genel selector'lar)
            selectors = ["button", "[class*='play']", ".vjs-big-play-button", ".jw-icon-display"]
            for sel in selectors:
                try:
                    els = self.page.query_selector_all(sel)
                    for el in els[:3]: # İlk 3 öğeyi dene
                        if el.is_visible():
                            el.click(timeout=1000, force=True)
                            self.page.wait_for_timeout(1000)
                except:
                    continue
            
            # DOM'dan video src'lerini çek
            self.page.evaluate("""(hits) => {
                document.querySelectorAll('video, source').forEach(el => {
                    if (el.currentSrc) hits.push(el.currentSrc);
                    if (el.src) hits.push(el.src);
                });
            }""".replace("hits", "window.__hits = []")) # Basitleştirilmiş versiyon:
            
            # Daha güvenli DOM taraması
            srcs = self.page.evaluate("""() => {
                const out = [];
                document.querySelectorAll('video, source').forEach(el => {
                    if (el.currentSrc) out.push(el.currentSrc);
                    if (el.src) out.push(el.src);
                });
                return out;
            }""")
            for s in srcs:
                self._add_candidate(s, self.page.url)
                
        except Exception as e:
            print(f"  [HATA] {url}: {e}")

def scan_site_browser(pw, site):
    """Tek bir siteyi Playwright ile tarar."""
    name = site.get("name") or urlparse(site["url"]).netloc
    start_url = site["url"]
    hits = {}
    
    print(f">> [BROWSER] {name} taranıyor...")
    browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-blink-features=AutomationControlled"])
    context = browser.new_context(user_agent=UA, viewport={"width": 1366, "height": 800})
    context.add_init_script(AUTOPLAY_JS)
    page = context.new_page()
    
    sniffer = StreamSniffer(page, hits)
    
    # Ana sayfa
    sniffer.scan_page(start_url)
    
    # Sayfadaki iframe'leri veya linkleri takip et (Opsiyonel)
    # Eğer site listesi veriyorsa, ilk N linke gir
    max_links = site.get("max_links", 5)
    if max_links > 0:
        try:
            links = page.evaluate("""() => {
                return Array.from(document.querySelectorAll('a[href]')).map(a => a.href).filter(h => h.startsWith('http'));
            }""")
            unique_links = list(set(links))[:max_links]
            for link in unique_links:
                if time.time() > (time.time() + PAGE_BUDGET): break
                sniffer.scan_page(link, timeout_ms=8000)
        except:
            pass
            
    context.close()
    browser.close()
    print(f"   {name}: {len(hits)} yeni kaynak bulundu.")
    return list(hits.values())

# ---------- STATİK HTTP MOTORU ----------

def scan_site_http(session, site):
    """Statik HTML taraması (Yedek plan)."""
    name = site.get("name") or urlparse(site["url"]).netloc
    start_url = site["url"]
    hits = {}
    print(f">> [HTTP] {name} taranıyor...")
    
    try:
        r = session.get(start_url, timeout=15)
        if r.status_code == 200:
            candidates = extract_m3u8s(r.text, start_url)
            for u in candidates:
                hits[get_stream_key(u)] = {"url": u, "page": start_url, "key": get_stream_key(u)}
    except Exception as e:
        print(f"   HTTP Hatası: {e}")
        
    return list(hits.values())

# ---------- ANA AKIŞ ----------

def load_sites():
    if not os.path.exists(SITES_PATH):
        print("sites.json bulunamadı!")
        return []
    with open(SITES_PATH, "r", encoding="utf-8") as f:
        return json.load(f).get("sites", [])

def load_previous():
    if not os.path.exists(OUT_JSON):
        return {}
    try:
        with open(OUT_JSON, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {s["key"]: s for s in data.get("streams", [])}
    except:
        return {}

def save_streams(streams):
    os.makedirs(OUT_DIR, exist_ok=True)
    data = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(streams),
        "streams": streams
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f">> {len(streams)} kayıt docs/streams.json'a yazıldı.")

def generate_dashboard(streams):
    """Telefonda açılacak basit HTML dashboard oluştur."""
    html_template = """
<!DOCTYPE html>
<html lang="tr">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>M3U8 Sentinel</title>
    <style>
        body { font-family: sans-serif; background: #121212; color: #eee; padding: 20px; }
        h1 { font-size: 1.5rem; color: #4fc3f7; }
        .info { background: #222; padding: 10px; border-radius: 8px; margin-bottom: 20px; font-size: 0.9rem; }
        .stream { background: #1e1e1e; border: 1px solid #333; border-radius: 8px; padding: 15px; margin-bottom: 10px; display: flex; flex-direction: column; }
        .stream-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 10px; }
        .site-name { font-weight: bold; color: #4fc3f7; }
        .status { font-size: 0.8rem; padding: 2px 8px; border-radius: 12px; }
        .alive { background: #2e7d32; color: white; }
        .dead { background: #c62828; color: white; }
        .url-box { background: #000; padding: 10px; font-family: monospace; font-size: 0.8rem; word-break: break-all; border-radius: 4px; margin-bottom: 10px; }
        .btn-copy { background: #4fc3f7; color: black; border: none; padding: 8px 12px; border-radius: 4px; cursor: pointer; font-weight: bold; }
        .btn-copy:active { background: #0288d1; }
        .meta { font-size: 0.75rem; color: #888; margin-top: 5px; }
    </style>
</head>
<body>
    <h1>M3U8 Sentinel</h1>
    <div class="info">
        Son Güncelleme: {{updated_at}} | Toplam Aktif Kaynak: {{count}}
    </div>
    <div id="list">
        {{stream_items}}
    </div>
    <script>
        function copyText(elementId) {
            const text = document.getElementById(elementId).innerText;
            navigator.clipboard.writeText(text).then(() => {
                alert('Kopyalandı: ' + text);
            });
