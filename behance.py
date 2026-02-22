import json
import time
import requests
from pathlib import Path
from camoufox.sync_api import Camoufox

URL = "https://www.behance.net/search/projects?sort=published_date"
BASE_FILE = Path("base.json")
DELAY = 60

PROXY_SERVER = "socks5h://na.proxys5.net:6200"
PROXY_USERNAME = "13230530-zone-custom-region-US-sessid-34KGToEf-sessTime-15"
PROXY_PASSWORD = "OgtKfNbe"

# ===== TELEGRAM =====
BOT_TOKEN = "8331030185:AAH1bbbUeQA4ZylTrlOUzv7YUxzNoJraEIM"
CHAT_ID = "1652070027"
TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"


def send_to_telegram(project):
    text = (
        f"🆕 *Новый проект на Behance*\n\n"
        f"🎨 *{project['title']}*\n"
        f"👤 {project['author']}\n\n"
        f"🔗 {project['link']}"
    )

    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
        "disable_web_page_preview": False
    }

    try:
        requests.post(TG_API, json=payload, timeout=10)
    except Exception as e:
        print("❌ Telegram error:", e)


def load_base():
    if BASE_FILE.exists():
        return set(json.loads(BASE_FILE.read_text(encoding="utf-8")))
    return set()


def save_base(ids_set):
    BASE_FILE.write_text(
        json.dumps(list(ids_set), indent=2, ensure_ascii=False),
        encoding="utf-8"
    )


while True:
    print("\n🔄 Парс...")

    known_ids = load_base()
    new_ids = set()

    try:
        with Camoufox(
            os="windows",
            locale="en-US",
            headless=True,
            proxy={
                "server": PROXY_SERVER,
                "username": PROXY_USERNAME,
                "password": PROXY_PASSWORD,
                }
        ) as browser:

            page = browser.new_page()
            page.goto(URL, timeout=60000)
            time.sleep(5)

            for _ in range(8):
                page.mouse.wheel(0, 3000)
                time.sleep(2)

            cards = page.query_selector_all('div[role="article"]')

            for card in cards:
                link_el = card.query_selector('a.ProjectCoverNeue-coverLink-U39')
                title_el = card.query_selector('a[aria-label="title"]')
                author_el = card.query_selector('.Owners-owner-EEG')
                img_el = card.query_selector('img')

                if not link_el:
                    continue

                link = link_el.get_attribute("href")
                if not link or "/gallery/" not in link:
                    continue

                project_id = link.split("/gallery/")[1].split("/")[0]

                if project_id in known_ids:
                    continue

                project = {
                    "id": project_id,
                    "title": title_el.inner_text() if title_el else "Без названия",
                    "author": author_el.inner_text() if author_el else "Неизвестно",
                    "link": "https://www.behance.net" + link,
                    "image": img_el.get_attribute("src") if img_el else ""
                }

                print("🆕 NEW:", project)

                send_to_telegram(project)

                new_ids.add(project_id)

    except Exception as e:
        print("❌ Ошибка:", e)

    if new_ids:
        save_base(known_ids | new_ids)
        print(f"✅ Добавлено новых объявлений: {len(new_ids)}")
    else:
        print("⛔ Новых объявлений нет")

    print(f"⏳ Ожидание {DELAY} секунд...\n")
    time.sleep(DELAY)
