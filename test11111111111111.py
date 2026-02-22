# coupang_kr_parser_ready.py
# ✅ Camoufox Sync API (под твою версию) + отдельный поток (без конфликтов asyncio)
# ✅ Авто-fallback: geoip=True -> если "Failed to get IP address" => geoip=False
# ✅ base.json (анти-дубликаты) + Telegram (HTML) + скролл + запасные селекторы

import json
import re
import time
import threading
import queue
import requests
from pathlib import Path
from urllib.parse import quote_plus, urljoin

from camoufox.sync_api import Camoufox


# =========================
# CONFIG
# =========================
QUERY = "iphone case"  # поменяй запрос
BASE_FILE = Path("base.json")
DELAY = 60  # секунд между циклами

SEARCH_URL = "https://www.coupang.com/np/search?q={q}"

# ===== PROXY (KR) =====
PROXY_SERVER = "socks5h://as.proxys5.net:6200"
PROXY_USERNAME = "13230530-zone-custom-region-KR-sessid-zfK1zqSW-sessTime-15"
PROXY_PASSWORD = "OgtKfNbe"

# ===== TELEGRAM =====
BOT_TOKEN = "8365088759:AAFDBwRKv48na45XuCst4Z6rISVYRpFdNhw"
CHAT_ID = "1652070027"

TG_SEND_MESSAGE = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
TG_SEND_PHOTO = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"

# ===== SCROLL =====
SCROLL_TIMES = 10
SCROLL_PAUSE = 1.4


# =========================
# TELEGRAM
# =========================
session = requests.Session()
session.headers.update({"User-Agent": "Mozilla/5.0"})


def escape_html(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def tg_send_product(p: dict):
    title = (p.get("title") or "Без названия").strip()
    price = (p.get("price") or "N/A").strip()
    rating = (p.get("rating") or "N/A").strip()
    reviews = (p.get("reviews") or "N/A").strip()
    link = (p.get("link") or "").strip()
    image = (p.get("image") or "").strip()

    text = (
        f"🆕 <b>Новый товар на Coupang</b>\n\n"
        f"📦 <b>{escape_html(title)}</b>\n"
        f"💰 {escape_html(price)}\n"
        f"⭐ {escape_html(rating)}  ({escape_html(reviews)})\n\n"
        f"🔗 {escape_html(link)}"
    )

    try:
        if image:
            payload = {"chat_id": CHAT_ID, "photo": image, "caption": text, "parse_mode": "HTML"}
            r = session.post(TG_SEND_PHOTO, data=payload, timeout=20)
        else:
            payload = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": False}
            r = session.post(TG_SEND_MESSAGE, json=payload, timeout=20)

        if r.status_code != 200:
            print("⚠️ Telegram non-200:", r.status_code, r.text[:300])

    except Exception as e:
        print("❌ Telegram error:", e)


# =========================
# BASE FILE
# =========================
def load_base() -> set:
    if not BASE_FILE.exists():
        return set()
    try:
        raw = BASE_FILE.read_text(encoding="utf-8").strip()
        if not raw:
            return set()
        return set(map(str, json.loads(raw)))
    except Exception:
        print("⚠️ base.json битый — начну с пустой базы")
        return set()


def save_base(ids_set: set):
    BASE_FILE.write_text(
        json.dumps(sorted(list(ids_set)), ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


def normalize_price(text: str) -> str:
    t = (text or "").strip()
    t = re.sub(r"\s+", " ", t)
    return t


# =========================
# COUPANG PARSER (SYNC)
# =========================
def _parse_coupang_sync(query: str, geoip_flag: bool) -> list:
    url = SEARCH_URL.format(q=quote_plus(query))

    with Camoufox(
        os="windows",
        locale="ko-KR",
        headless=True,
        geoip=geoip_flag,
        proxy={
            "server": PROXY_SERVER,
            "username": PROXY_USERNAME,
            "password": PROXY_PASSWORD,
        },
    ) as browser:
        page = browser.new_page()
        page.goto(url, timeout=60_000)
        time.sleep(3)

        for _ in range(SCROLL_TIMES):
            page.mouse.wheel(0, 3800)
            time.sleep(SCROLL_PAUSE)

        cards = page.query_selector_all("li.search-product")
        if not cards:
            cards = page.query_selector_all("li[class*='search-product']")

        products = []

        for c in cards:
            try:
                # пропуск рекламы
                if c.get_attribute("data-ad") is not None:
                    continue

                product_id = (c.get_attribute("data-product-id") or "").strip()

                link_el = c.query_selector("a.search-product-link") or c.query_selector("a[href*='/vp/products/']")
                href = link_el.get_attribute("href") if link_el else ""
                if not href:
                    continue

                link = href if href.startswith("http") else urljoin("https://www.coupang.com", href)

                if not product_id:
                    m = re.search(r"/vp/products/(\d+)", link)
                    product_id = m.group(1) if m else link

                title_el = c.query_selector("div.name") or c.query_selector("[class*='name']")
                title = title_el.inner_text().strip() if title_el else "Без названия"

                price_el = c.query_selector("strong.price-value") or c.query_selector("[class*='price'] strong")
                price = normalize_price(price_el.inner_text()) if price_el else "N/A"

                rating_el = c.query_selector("em.rating") or c.query_selector("[class*='rating'] em")
                rating = rating_el.inner_text().strip() if rating_el else "N/A"

                reviews_el = c.query_selector("span.rating-total-count") or c.query_selector("[class*='rating-total']")
                reviews = reviews_el.inner_text().strip() if reviews_el else "N/A"

                img_el = c.query_selector("img.search-product-wrap-img") or c.query_selector("img")
                img = ""
                if img_el:
                    img = img_el.get_attribute("src") or img_el.get_attribute("data-img-src") or ""

                products.append({
                    "id": str(product_id),
                    "title": title,
                    "price": price,
                    "rating": rating,
                    "reviews": reviews,
                    "link": link,
                    "image": img,
                })

            except Exception:
                continue

        return products


def parse_coupang_once_with_fallback(query: str) -> list:
    # 1) пробуем geoip=True
    try:
        return _parse_coupang_sync(query, geoip_flag=True)
    except Exception as e:
        msg = str(e)
        if "Failed to get IP address" in msg:
            print("⚠️ geoip=True не смог определить IP через прокси → запускаю geoip=False")
            # 2) fallback geoip=False
            return _parse_coupang_sync(query, geoip_flag=False)
        raise


# =========================
# THREAD WORKER
# =========================
def worker_parse_once(q: str, out_q: queue.Queue):
    try:
        items = parse_coupang_once_with_fallback(q)
        out_q.put(("ok", items))
    except Exception as e:
        out_q.put(("err", str(e)))


# =========================
# MAIN LOOP (SAFE)
# =========================
def main():
    # тест Telegram
    try:
        r = session.post(TG_SEND_MESSAGE, json={"chat_id": CHAT_ID, "text": "✅ Coupang parser started"}, timeout=15)
        if r.status_code != 200:
            print("⚠️ Telegram test non-200:", r.status_code, r.text[:300])
    except Exception as e:
        print("❌ Telegram test error:", e)

    while True:
        print("\n🔄 Парс Coupang...")

        known = load_base()
        new_ids = set()

        qout = queue.Queue()
        t = threading.Thread(target=worker_parse_once, args=(QUERY, qout), daemon=True)
        t.start()

        status, payload = qout.get()  # ждём результат из потока

        if status == "err":
            print("❌ Ошибка:", payload)
        else:
            items = payload
            print(f"🔎 Найдено карточек: {len(items)}")

            for p in items:
                pid = p["id"]
                if pid in known:
                    continue

                print("🆕 NEW:", pid, p["title"])
                tg_send_product(p)
                new_ids.add(pid)

        if new_ids:
            save_base(known | new_ids)
            print(f"✅ Новых товаров: {len(new_ids)}")
        else:
            print("⛔ Новых товаров нет")

        print(f"⏳ Ожидание {DELAY} секунд...\n")
        time.sleep(DELAY)


if __name__ == "__main__":
    main()
