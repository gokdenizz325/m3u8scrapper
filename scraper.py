import re, time, os
from pathlib import Path
from playwright.sync_api import sync_playwright

MAX_LINKS_PER_SITE = 15
WAIT_AFTER_PLAY = 8

CONFIG = Path("config/sites.txt")
OUT_DIR = Path("output")
OUT_DIR.mkdir(exist_ok=True)

POPUP_SELECTORS = [
    "button[aria-label='Close']", "button[aria-label='close']",
    ".popup-close", ".close-popup", "button.close", ".modal .close",
    "text=Kapat", "text=Close", "text=Reklamı Kapat", "text=Geç",
]
PLAY_SELECTORS = [
    ".vjs-big-play-button", ".jwplayer .jw-display-icon-container",
    "button[aria-label='Play']", "button[aria-label='Oynat']",
    ".play-button", "text=İzle", "text=Oynat", "text=Play", "video",
]
BLACKLIST = ["login","giris","kayit","register","iletisim","contact",
             "about","gizlilik","privacy","dmca","#"]

M3U8_RE = re.compile(r'https?://[^\s"\'<>\\]+\.m3u8[^\s"\'<>\\]*', re.I)

def safe_click(page, selectors):
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible():
                loc.click(timeout=1000)
                time.sleep(1)
                return True
        except Exception:
            pass
    return False

def close_popups(page):
    for _ in range(3):
        if not safe_click(page, POPUP_SELECTORS):
            break

def try_play(page):
    close_popups(page)
    safe_click(page, PLAY_SELECTORS)
    try:  # video elementi varsa JS ile oynatmayı dene
        page.evaluate("document.querySelector('video')?.play().catch(()=>{})")
    except Exception: pass

def collect_from_source(page, found, label):
    try:
        for m in M3U8_RE.findall(page.content()):
            found[m] = label
    except Exception: pass

def get_links(page):
    try:
        links = page.evaluate("""() => Array.from(document.querySelectorAll('a[href]'))
            .map(a => ({href: a.href, text: (a.innerText||a.title||'').trim().slice(0,60)}))
            .filter(x => x.href.startsWith('http'))""")
    except Exception:
        return []
    out, seen = [], set()
    for l in links:
        h = l["href"]
        if h in seen or any(b in h.lower() for b in BLACKLIST): continue
        seen.add(h); out.append(l)
    return out

def visit(browser, url, found, label="", collect_links=False):
    links = []
    ctx = browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36")
    page = ctx.new_page()
    def on_request(req):
        if ".m3u8" in req.url.lower():
            found[req.url] = label or url
    page.on("request", on_request)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(4); close_popups(page); try_play(page); time.sleep(WAIT_AFTER_PLAY)
        close_popups(page); collect_from_source(page, found, label or url)
        if collect_links: links = get_links(page)
    except Exception as e:
        print(f"HATA {url}: {e}")
    finally:
        ctx.close()
    return links

def scan_site(browser, home):
    found = {}
    links = visit(browser, home, found, collect_links=True)
    print(f"{home} -> dogrudan {len(found)} m3u8, {len(links)} kanal linki")
    for l in links[:MAX_LINKS_PER_SITE]:
        if l["href"] == home or l["href"] in found.values(): continue
        visit(browser, l["href"], found, label=l["text"] or l["href"])
    return found

def send_telegram(m3u_path, text):
    token = os.getenv("TELEGRAM_BOT_TOKEN"); chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat: return
    import requests
    api = f"https://api.telegram.org/bot{token}"
    for i in range(0, min(len(text), 10000), 3500):
        requests.post(f"{api}/sendMessage", json={
            "chat_id": chat, "text": text[i:i+3500],
            "disable_web_page_preview": True}, timeout=30)
    with open(m3u_path, "rb") as f:
        requests.post(f"{api}/sendDocument",
            files={"document": f}, data={"chat_id": chat, "caption": "Guncel m3u8 listesi"}, timeout=30)

def main():
    sites = [l.strip() for l in CONFIG.read_text(encoding="utf-8").splitlines()
             if l.strip() and not l.startswith("#")]
    all_found = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox","--disable-dev-shm-usage"])
        for s in sites:
            all_found.update(scan_site(browser, s))
        browser.close()

    lines = ["#EXTM3U"]
    for url, name in all_found.items():
        safe_name = name.replace('"', '').strip() or "Kanal"
        lines += [f'#EXTINF:-1 tvg-name="{safe_name}",{safe_name}', url]
    m3u = OUT_DIR / "playlist.m3u"
    m3u.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (OUT_DIR / "links.txt").write_text("\n".join(all_found.keys()), encoding="utf-8")
    print(f"Toplam {len(all_found)} m3u8 bulundu")

    text = "Guncel M3U8 Listesi\n\n" + "\n".join(
        f"{n}\n{u}" for u, n in all_found.items()) if all_found else "M3U8 bulunamadi."
    send_telegram(m3u, text)

if __name__ == "__main__":
    main()
