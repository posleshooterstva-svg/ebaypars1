# bot.py
import os
import re
import time
import random
import asyncio
import logging
import aiohttp
import pandas as pd
from random import choice, randint
from unidecode import unidecode
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton

# Optional: BeautifulSoup for more robust scraping (pip install beautifulsoup4)
try:
    from bs4 import BeautifulSoup
except Exception:
    BeautifulSoup = None

# ========== НАСТРОЙКИ ==========
# ВАЖНО: Вставь реальные токены вместо заглушек ниже перед запуском.
BOT_TOKEN = "8275105521:AAEE65uYILsUBS3f1QCZIQmomklRv63eQkY"
ACCESS_TOKEN = "KWcQfWlhNHs2Mmh4Izo8I3kwYi0oZXIgbTAnNis2MjwtIGFpI3t3f2secH91aWZxYn5gZG18OA=="

# допуск по user id
ALLOWED_USERS = {1652070027}

API_URL = "https://jpgo.digital/api/createAd"

SERVICE = "ETSY"
VERSION = "2.0"
COUNTRY = "United States"

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/122.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9"
}

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("jpgo_bot")

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
stop_flags = {}  # user_id -> bool

# ===== Random US names and addresses =====
US_NAMES = [
    "John Walker", "Emily Brown", "Robert Davis", "Sarah Miller",
    "Daniel Wilson", "Olivia Taylor", "Michael Johnson", "Emma Anderson",
    "David Martinez", "Sophia Thomas", "James White", "Ava Harris"
]

US_ADDRESSES = [
    "100 Main St, New York, NY 10001",
    "240 Sunset Blvd, Los Angeles, CA 90026",
    "55 Lakeview Rd, Chicago, IL 60601",
    "19 Lincoln Ave, Boston, MA 02108",
    "884 Pine Street, Seattle, WA 98101",
    "421 Ocean Dr, Miami, FL 33139",
    "700 Market St, San Francisco, CA 94103",
    "12 Broadway, Nashville, TN 37203",
    "303 Peachtree St, Atlanta, GA 30303",
    "450 S State St, Salt Lake City, UT 84111"
]

# ========== УТИЛИТЫ ==========

def parse_amount(price_text: str):
    """
    Попытка извлечь числовую сумму из строки price_label.
    Возвращает int или float. Если не получилось — возвращает случайное целое 10..500.
    """
    if price_text is None:
        return randint(10, 500)
    s = str(price_text).strip()
    if s == "":
        return randint(10, 500)
    s = s.replace(",", ".")
    m = re.search(r"(\d+(?:[.]\d+)?)", s)
    if not m:
        return randint(10, 500)
    try:
        val = float(m.group(1))
        if val == 0:
            return randint(10, 500)
        return int(val) if val.is_integer() else float(val)
    except Exception:
        return randint(10, 500)


async def send_to_api(payload: dict, timeout: int = 20) -> dict:
    """
    Отправляет payload в API. В тело добавляется access_token.
    Возвращает dict (распарсенный JSON или словарь с raw текстом/ошибкой).
    """
    data = dict(payload)
    data["access_token"] = ACCESS_TOKEN

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(API_URL, json=data, timeout=timeout) as resp:
                text = await resp.text()
                try:
                    return await resp.json()
                except Exception:
                    return {"status": resp.status, "raw": text}
    except asyncio.TimeoutError:
        return {"error": True, "reason": "timeout"}
    except Exception as e:
        logger.exception("send_to_api exception: %s", e)
        return {"error": True, "reason": str(e)}


async def fetch_html(session: aiohttp.ClientSession, url: str, timeout: int = 20) -> str | None:
    try:
        async with session.get(url, headers=DEFAULT_HEADERS, timeout=timeout) as resp:
            return await resp.text(errors="ignore")
    except Exception as e:
        logger.debug("fetch_html failed for %s: %s", url, e)
        return None


async def scrape_etsy(url: str, timeout: int = 20) -> dict:
    """
    Минимальный парсер: пытается получить og:title, og:image, product:price:amount.
    Возвращает dict {title, price, image, url} или {"error": True, "reason": "..."}.
    """
    try:
        async with aiohttp.ClientSession() as session:
            html = await fetch_html(session, url, timeout=timeout)
            if not html:
                return {"error": True, "reason": "no_html", "url": url}

            title = ""
            image = ""
            price = ""

            if BeautifulSoup:
                soup = BeautifulSoup(html, "html.parser")
                og_title = soup.find("meta", property="og:title")
                if og_title and og_title.get("content"):
                    title = og_title["content"].strip()
                else:
                    t = soup.find("title")
                    if t:
                        title = t.get_text().strip()

                og_image = soup.find("meta", property="og:image")
                if og_image and og_image.get("content"):
                    image = og_image["content"].strip()
                else:
                    img = soup.select_one("img")
                    if img and img.get("src"):
                        image = img.get("src").strip()

                price_meta = soup.find("meta", {"property": "product:price:amount"})
                if price_meta and price_meta.get("content"):
                    price = price_meta["content"].strip()
                else:
                    m = re.search(r'[\$€£]\s?\d{1,3}(?:[.,]\d{2})?', html)
                    if m:
                        price = m.group(0).strip()
            else:
                # crude regex fallbacks
                m = re.search(r'<meta property="og:title" content="([^"]+)"', html)
                if m:
                    title = m.group(1).strip()
                m = re.search(r'<meta property="og:image" content="([^"]+)"', html)
                if m:
                    image = m.group(1).strip()
                m = re.search(r'product:price:amount" content="([^"]+)"', html)
                if m:
                    price = m.group(1).strip()
                if not price:
                    m = re.search(r'[\$€£]\s?\d{1,3}(?:[.,]\d{2})?', html)
                    if m:
                        price = m.group(0).strip()

            return {"title": title or "", "price": price or "", "image": image or "", "url": url}
    except Exception as e:
        logger.exception("scrape_etsy exception: %s", e)
        return {"error": True, "reason": str(e), "url": url}


# ========== БОТ: обработчики ==========

@dp.message(Command("start"))
async def cmd_start(msg: types.Message):
    if msg.from_user.id not in ALLOWED_USERS:
        return await msg.reply("🚫 У тебя нет доступа к этому боту.")
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="🟢 START"), KeyboardButton(text="🛑 STOP")]],
        resize_keyboard=True
    )
    await msg.reply("👋 Привет! Пришли CSV файл со ссылками (колонки: url,title,price_label,photo_label,shop_name).\nКнопки: START / STOP", reply_markup=kb)


@dp.message(F.text == "🟢 START")
async def start_button(msg: types.Message):
    stop_flags[msg.from_user.id] = False
    await msg.reply("🟢 START — готов принимать файл.")


@dp.message(F.text == "🛑 STOP")
async def stop_button(msg: types.Message):
    stop_flags[msg.from_user.id] = True
    await msg.reply("🛑 STOP — флаг установлен. Остановлю процесс при следующем чекпоинте.")


@dp.message(F.document)
async def handle_csv(msg: types.Message):
    user_id = msg.from_user.id
    if user_id not in ALLOWED_USERS:
        return await msg.reply("🚫 У тебя нет доступа.")

    stop_flags[user_id] = False

    doc = msg.document
    if not doc.file_name or not doc.file_name.lower().endswith(".csv"):
        return await msg.reply("⚠️ Пришли, пожалуйста, .csv файл (CSV с колонками url,title,price_label,photo_label,shop_name).")

    await msg.reply("📥 Файл получен — скачиваю и читаю...")

    os.makedirs("downloads", exist_ok=True)
    try:
        file_info = await bot.get_file(doc.file_id)
        path = f"downloads/{int(time.time())}_{doc.file_name}"
        await bot.download_file(file_info.file_path, path)
    except Exception as e:
        logger.exception("file download error: %s", e)
        return await msg.reply(f"❌ Не удалось скачать файл: {e}")

    # Read CSV
    try:
        csv_data = pd.read_csv(path)
    except Exception as e:
        logger.exception("read csv error: %s", e)
        return await msg.reply(f"❌ Ошибка при чтении CSV: {e}")

    # Normalize / required columns
    expected = {"url", "title", "price_label", "photo_label", "shop_name"}
    lower_map = {c.lower(): c for c in csv_data.columns}
    missing = [c for c in expected if c not in map(str.lower, csv_data.columns)]
    if missing:
        return await msg.reply(f"⚠️ В файле отсутствуют необходимые столбцы: {', '.join(missing)}. Ожидаемые: url,title,price_label,photo_label,shop_name")

    # Map real column names
    url_col = lower_map["url"]
    title_col = lower_map["title"]
    price_col = lower_map["price_label"]
    photo_col = lower_map["photo_label"]
    shop_col = lower_map["shop_name"]

    # Build normalized dataframe
    df = pd.DataFrame()
    df["url"] = csv_data[url_col].astype(str).str.strip()
    df["title"] = csv_data[title_col].astype(str)
    df["price_label"] = csv_data[price_col].astype(str)
    df["photo_label"] = csv_data[photo_col].astype(str)
    df["shop_name"] = csv_data[shop_col].astype(str)

    df = df[df["url"].str.strip().astype(bool)].reset_index(drop=True)
    if df.empty:
        return await msg.reply("⚠️ Файл пуст или нет корректных URL в колонке url.")

    await msg.reply(f"🔎 Найдено {len(df)} строк. Начинаю обработку. Нажми 🛑 STOP чтобы остановить.")

    for idx, row in df.iterrows():
        if stop_flags.get(user_id, False):
            await msg.reply("🛑 Обработка остановлена пользователем.")
            return

        url = row["url"]
        csv_title = row["title"]
        raw_price = row["price_label"]
        csv_image = row["photo_label"]
        shop_name = row["shop_name"]

        await msg.reply(f"⏳ [{idx+1}/{len(df)}] Обрабатываю: {url}")

        # Try to scrape missing info if needed
        try:
            scraped = await scrape_etsy(url)
        except Exception as e:
            logger.exception("scrape error: %s", e)
            scraped = {"title": "", "price": "", "image": ""}

        # Fallback logic: name <- title (CSV preferred), image <- photo_label or scraped image, amount <- parsed price_label or scraped
        final_name = (csv_title or "").strip() or (scraped.get("title") or "").strip() or url
        final_image = (csv_image.strip() if str(csv_image).strip() else (scraped.get("image") or ""))
        final_amount = parse_amount(raw_price or scraped.get("price"))

        initials = choice(US_NAMES)
        address = choice(US_ADDRESSES)

        payload = {
            "country": COUNTRY,
            "type": "services",
            "service": SERVICE,
            "version": VERSION,
            "name": final_name,
            "amount": final_amount,
            "image": final_image or "https://placehold.co/300x300",
            "initials": initials,
            "address": address
            # access_token will be added in send_to_api()
        }

        api_resp = await send_to_api(payload)
        await msg.reply(f"📨 Ответ API: {api_resp}")

        # Friendly report
        report = (
            f"🔔 Результат [{idx+1}/{len(df)}]\n"
            f"URL: {url}\n"
            f"Name: {final_name}\n"
            f"Amount: {final_amount}\n"
            f"Image: {final_image}\n"
            f"Shop: {shop_name}\n"
            f"Initials: {initials}\n"
            f"Address: {address}"
        )
        await msg.reply(report)

        # Show payload sent but redact token
        try:
            show_payload = dict(payload)
            show_payload["access_token"] = "*****REDACTED*****"
            await msg.reply(f"```json\n{show_payload}\n```", parse_mode="Markdown")
        except Exception:
            pass

        # interruptible wait (30s)
        if idx < len(df):
            await msg.reply("⏳ Жду 30 секунд перед следующей ссылкой (можно нажать STOP).")
            for _ in range(30):
                if stop_flags.get(user_id, False):
                    await msg.reply("🛑 Остановка во время паузы.")
                    return
                await asyncio.sleep(1)

    await msg.reply("✅ Все ссылки обработаны.")


# ========== Запуск ==========
async def main():
    if not BOT_TOKEN or BOT_TOKEN == "PUT_YOUR_TELEGRAM_BOT_TOKEN_HERE":
        logger.error("BOT_TOKEN не задан. Пожалуйста, вставь токен в BOT_TOKEN в начале файла.")
        return
    if not ACCESS_TOKEN or ACCESS_TOKEN == "PUT_YOUR_API_ACCESS_TOKEN_HERE":
        logger.error("ACCESS_TOKEN не задан. Пожалуйста, вставь токен в ACCESS_TOKEN в начале файла.")
        return

    logger.info("Bot started")
    await dp.start_polling(bot)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutting down...")
