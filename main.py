#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
M3U8 Scrapper & Tracker
sites.json'daki siteleri tarar, m3u8 kaynaklarını docs/streams.json'a yazar.
GitHub Actions uyumlu, Playwright 1.44+ ve Ubuntu 24.04 uyumlu.
"""

import base64
import json
import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlparse, urlunparse, parse_qsl, urlencode

import requests

try:
    from playwright.sync_api import sync_playwright
    HAS_PW = True
except ImportError:
    HAS_PW = False

# ---------- Konfigürasyon ----------
ROOT = os.path.dirname(os.path.abspath(__file__))
SITES_PATH = os.path.join(ROOT, "sites.json")
OUT_PATH = os.path.join(ROOT, "docs", "streams.json")

MAX_PAGES = 40
MAX_PER_SITE = 400
MAX_KEEP = 5000
PAGE_BUDGET = 150       # site başına saniye
PROBE_WORKERS = 10      # canlılık kontrolü paralelliği

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# Token takibi yapılmayacak query parametreleri
TOKEN_KEYS = {"token", "t", "sig", "signature", "expires", "expire", "exp",
              "e", "hash", "h", "key", "auth", "ts", "time", "_", "v",
              "st", "hdnts", "wmsauthsign"}

# Regex Patternler
M3U8_ABS = re.compile(r"""https?://[^\s"'`<>\\]+?\.m3u8[^\s"'`<>\\]*""", re.I)
M3U8_REL = re.compile(r"""["']([^"'\s<>\\]+?\.m3u8[^"'\s<>\\]*)["']""", re.I)
IFRAME_RE = re.compile(r"""<iframe[^>]+?src\s*=\s*["']([^"']+)["']""", re.I)
B64_RE = re.compile(r"""["']([A-Za-z0-9+/]{48,}={0,2})["']""")

# Oynat butonu olabilecek yaygın seçiciler
DEFAULT_PLAY = [
    "video", ".vjs-big-play-button", ".jw-icon-display", ".flowplayer",
    ".play-btn", ".play-button", ".player-play", "[class*='play']",
    "[aria-label*='lay']", "[title*='lay']", "button",
]

# Webdriver algılamasını önlemek için
AUTOPLAY_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.open = (u) => { window.location.href = u || window.location.href; return window; };
"""

# ---------- Ortak Yardımcılar ----------

def make_session():
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "tr,en;q=0.9",
    })
    return s

def fetch_text(session, url, referer=None, timeout=20):
    try:
        h = {"Referer": referer} if referer else {}
        r = session.get(url, timeout=timeout, headers=h, allow_redirects=True)
        if r.status_code >= 400:
            return None
        if r.encoding is None:
            r.encoding = r.apparent_encoding or "utf-8"
        return r.text[:4_000_000]
    except Exception as e:
        print(f"  ! fetch hatası {url}: {e}")
        return None

def probe(session, url, referer=None):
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
    t = text.replace("\\/", "/").replace("\\u0026", "&").replace("&amp;", "&")
    found = set(M3U8_ABS.findall(t)) | set(M3U8_REL.findall(t))
    out = set()
    for u in found:
        u = u.strip().rstrip(",;'\"")
        if u.startswith("//"):
            u = "https:" + u
        full = urljoin(base, u)
        if urlparse(full).scheme in ("http", "https"):
            # Sadece m3u8 içeren URL'leri ekle (uzantı şartı kaldırıldı, çünkü bazen .m3u8?token= şeklinde gelir)
            if ".m3u8" in full.lower():
                out.add(full)
    return out

def base64_hits(text, base):
    out = set()
    for blob in B64_RE.findall(text or ""):
        if "aHR0c" not in blob[:16]: # 'http' in base64
            continue
        try:
            dec = base64.b64decode(blob + "=" * (-len(blob) % 4)).decode("utf-8", "ignore")
        except Exception:
            continue
        out |= candidates_from_text(dec, base)
    return out

def stream_key(url):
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
    depth_limit = int(site.get("depth", 2))
    queue = [(start, 0)]
    seen, hits = set(), {}

    while queue and len(seen) < MAX_PAGES and len(hits) < MAX_PER_SITE:
        page, depth = queue.pop(0)
        if page in seen:
            continue
        seen.add(page)
        try:
            html = fetch_text(session, page, referer=start)
        except Exception as exc:
            print(f"  ! {page} -> {exc}")
            continue
        if not html:
            continue

        harvest_html(html, page, hits)

        if depth < depth_limit:
            for src in IFRAME_RE.findall(html):
                nxt = urljoin(page, src.strip())
                if urlparse(nxt).scheme in ("http", "https") and nxt not in seen:
                    queue.append((nxt, depth + 1))
        time.sleep(0.4)

    print(f"  {name} [http]: {len(seen)} sayfa, {len(hits)} m3u8")
    return name, list(hits.values())

# ---------- Mod 2: Gerçek Tarayıcı + Ağ Dinleme ----------

class NetSniff:
    """Bir sayfadaki m3u8 isteklerini ve API cevaplarını yakalar."""

    def __init__(self, page, hits):
        self.page, self.hits, self.responses = page, hits, []
        page.on("request", self._on_request)
        page.on("response", self._on_response)

    def _add(self, url, src):
        if not url or url.startswith("blob:"):
            return
        for u in candidates_from_text(url, src or self.page.url):
            self.hits.setdefault(stream_key(u), (u, src or self.page.url))

    def _on_request(self, req):
        try:
            if ".m3u8" in req.url.lower():
                try:
                    src = req.frame.url
                except Exception:
                    src = self.page.url
                self._add(req.url, src)
        except Exception:
            pass

    def _on_response(self, resp):
        try:
            # Sadece xhr, fetch ve document isteklerini dinle
            if resp.request.resource_type not in ("xhr", "fetch", "document"):
                return
            
            # GÜRÜLTÜ FİLTRESİ: İzleme (Analytics) isteklerini yok say
            url_lower = resp.url.lower()
            noise_keywords = [
                "google-analytics.com", "googletagmanager.com", "facebook.net",
                "twitter.com/i/config", "doubleclick.net", "scorecardresearch.com",
                "hotjar.com", "clarity.ms"
            ]
            if any(noise in url_lower for noise in noise_keywords):
                return

            # Sadece JSON, JS, M3U8 veya Text içeren response'ları dinle
            ct = (resp.headers or {}).get("content-type", "").lower()
            if not any(k in ct for k in ("json", "javascript", "mpegurl", "text/plain", "octet-stream")):
                return

            # Çok büyük response'ları dinleme (performans için)
            if len(self.responses) < 250:
                self.responses.append(resp)
        except Exception:
            pass

    def drain(self):
        while self.responses:
            resp = self.responses.pop(0)
            try:
                ct = (resp.headers or {}).get("content-type", "").lower()
                
                # 1. Durum: Response doğrudan bir M3U8 dosyasıysa
                if "mpegurl" in ct or resp.url.lower().endswith(".m3u8"):
                    self.hits.setdefault(stream_key(resp.url), (resp.url, self.page.url))
                    continue

                # 2. Durum: Response bir JSON/JS ise, içindeki m3u8 linklerini ara
                if any(k in ct for k in ("json", "javascript", "text/plain")):
                    body = resp.text()
                    if body and len(body) < 600_000:
                        # A. Regex ile .m3u8 araması
                        for u in candidates_from_text(body, resp.url):
                            if ".m3u8" in u.lower():
                                self.hits.setdefault(stream_key(u), (u, self.page.url))
                        
                        # B. JSON yapılarında "source", "file", "url" anahtarlarını ara
                        # Bu, gizli API'lerden gelen linkleri yakalar
                        try:
                            data = json.loads(body)
                            # Eğer liste ise
                            if isinstance(data, list):
                                for item in data:
                                    if isinstance(item, dict):
                                        for key in ["source", "file", "url", "stream", "hls"]:
                                            if key in item and isinstance(item[key], str) and ".m3u8" in item[key].lower():
                                                self.hits.setdefault(stream_key(item[key]), (item[key], self.page.url))
                            # Eğer dict ise
                            elif isinstance(data, dict):
                                for key in ["source", "file", "url", "stream", "hls"]:
                                    if key in data and isinstance(data[key], str) and ".m3u8" in data[key].lower():
                                        self.hits.setdefault(stream_key(data[key]), (data[key], self.page.url))
                        except Exception:
                            pass # JSON parse hatası olursa yoksay
            except Exception:
                continue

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

    # Linux/CI uyumlu argümanlar
    browser_args = [
        "--no-sandbox",
        "--disable-blink-features=AutomationControlled",
        "--autoplay-policy=no-user-gesture-required",
        "--mute-audio",
        "--disable-dev-shm-usage"
    ]
    
    browser = pw.chromium.launch(headless=True, args=browser_args)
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
        print(f"  {name} [browser] açılıyor: {start}")
        
        # Sayfayı yükle
        page.goto(start, wait_until="domcontentloaded", timeout=45000)
        
        # Cloudflare veya benzeri anti-bot korumalarını bekle
        try:
            page.wait_for_function(
                "() => !document.body.innerText.includes('Just a moment') && "
                "!document.body.innerText.includes('Checking your browser')",
                timeout=15000
            )
        except Exception:
            pass # 15 saniye geçtiyse devam et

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
        print(f"    tıklandı: {n}, şu ana kadar: {len(hits)} m3u8")

        # Kanal listesi varsa detay sayfalarına gir
        sel, maxv = site.get("link_selector"), int(site.get("max_videos", 0))
        if sel and maxv:
            for href in hrefs_of(page, sel, maxv):
                if time.time() > deadline:
                    print("    süre bütçesi doldu")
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
                    print(f"    detay: {href} -> {len(hits)} m3u8")
                except Exception as exc:
                    print(f"    ! {href} -> {exc}")
                finally:
                    p2.close()
    finally:
        ctx.close()
        browser.close()

    print(f"  {name} [browser]: toplam {len(hits)} m3u8")
    return name, list(hits.values())

def collect(session, pw, site):
    mode = str(site.get("mode") or "browser").lower()
    if mode in ("browser", "both") and pw is not None:
        try:
            name, results = scan_site_browser(pw, site)
            if results or mode != "both":
                return name, results
        except Exception as exc:
            print(f"  browser hatası ({site.get('url')}): {exc}")
    return scan_site_http(session, site)

# ---------- Kayıt + Bildirim ----------

def check_all(records, session):
    def job(r):
        r["alive"] = probe(session, r["url"], referer=r.get("page"))
        return r
    if records:
        with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as ex:
            list(ex.map(job, records))

def notify(new_records):
    token = os.environ.get("TG_TOKEN", "").strip()
    chat = os.environ.get("TG_CHAT", "").strip()
    if not (token and chat and new_records):
        return
    lines = [f"Yeni yayin: {len(new_records)} adet"]
    for r in new_records[:15]:
        lines.append(f"- {r['site']}: {r['url']}")
        if len("\n".join(lines)) > 3500:
            break
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat, "text": "\n".join(lines),
                            "disable_web_page_preview": "true"}, timeout=20)
    except Exception as exc:
        print("telegram hatasi:", exc)

def main():
    # sites.json kontrolü
    if not os.path.exists(SITES_PATH):
        print("HATA: sites.json bulunamadı!")
        return

    try:
        with open(SITES_PATH, encoding="utf-8") as f:
            sites = json.load(f).get("sites", [])
    except Exception as e:
        print(f"HATA: sites.json okunamadı: {e}")
        return

    prev = {}
    if os.path.exists(OUT_PATH):
        try:
            with open(OUT_PATH, encoding="utf-8") as f:
                prev = {s["key"]: s for s in json.load(f).get("streams", [])}
        except Exception as exc:
            print("eski veri okunamadi:", exc)

    session = make_session()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    found, new_records = {}, []

    def merge(name, results, site):
        for url, page in results:
            key = stream_key(url)
            rec = found.get(key)
            if rec is None:
                old = prev.get(key, {})
                rec = {
                    "key": key, "site": name, "name": site.get("label", ""),
                    "url": url, "page": page,
                    "first_seen": old.get("first_seen", now),
                    "last_seen": now, "alive": False,
                    "hits": old.get("hits", 0) + 1,
                }
                found[key] = rec
                if not old:
                    new_records.append(rec)
            else:
                rec["url"] = url
                rec["last_seen"] = now

    if HAS_PW:
        with sync_playwright() as pw:
            for site in sites:
                name, results = collect(session, pw, site)
                merge(name, results, site)
    else:
        print("playwright yok, sadece http modu")
        for site in sites:
            name, results = collect(session, None, site)
            merge(name, results, site)

    print(f"canlilik kontrolu: {len(found)} link")
    check_all(list(found.values()), session)

    for key, old in prev.items():
        found.setdefault(key, old)

    streams = sorted(found.values(), key=lambda r: r.get("first_seen", ""), reverse=True)[:MAX_KEEP]
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump({"updated_at": now, "count": len(streams), "streams": streams},
                  f, ensure_ascii=False, indent=1)

    notify(new_records)
    print(f"bitti. toplam {len(streams)} kayit, {len(new_records)} yeni.")

if __name__ == "__main__":
    main()
