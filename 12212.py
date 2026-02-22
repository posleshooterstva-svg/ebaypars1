import asyncio
import os
import re
import queue
import threading
import time
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, CallbackQuery, Message,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

from webdriver_manager.chrome import ChromeDriverManager
from selenium.webdriver.chrome.service import Service


# =========================
# TOKEN
# =========================
TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError('❌ Не найден BOT_TOKEN. В PowerShell: $env:BOT_TOKEN="ВАШ_ТОКЕН"')

# =========================
# Категории
# =========================
CATEGORY_DICT = {
    'accessories': 'https://www.etsy.com/c/accessories',
    'clothing': 'https://www.etsy.com/c/clothing',
    'jewelry': 'https://www.etsy.com/c/jewelry',
    'home-and-living': 'https://www.etsy.com/c/home-and-living',
    'art-and-collectibles': 'https://www.etsy.com/c/art-and-collectibles',
    'craft-supplies-and-tools': 'https://www.etsy.com/c/craft-supplies-and-tools',
    'baby': 'https://www.etsy.com/c/baby',
    'electronics-and-accessories': 'https://www.etsy.com/c/electronics-and-accessories',
    'bags-and-purses': 'https://www.etsy.com/c/bags-and-purses',
    'weddings': 'https://www.etsy.com/c/weddings',
    'bath-and-beauty': 'https://www.etsy.com/c/bath-and-beauty',
    'toys-and-games': 'https://www.etsy.com/c/toys-and-games',
    'books-movies-and-music': 'https://www.etsy.com/c/books-movies-and-music',
    'paper-and-party-supplies': 'https://www.etsy.com/c/paper-and-party-supplies',
    'pet-supplies': 'https://www.etsy.com/c/pet-supplies',
    'shoes': 'https://www.etsy.com/c/shoes',
    'gifts': 'https://www.etsy.com/c/gifts',
}

CATEGORY_DICT_RU = {
    'accessories': 'Аксессуары',
    'clothing': 'Одежда',
    'jewelry': 'Украшения',
    'home-and-living': 'Дом и интерьер',
    'art-and-collectibles': 'Арт и коллекции',
    'craft-supplies-and-tools': 'Товары для творчества',
    'baby': 'Детские товары',
    'electronics-and-accessories': 'Электроника',
    'bags-and-purses': 'Сумки и кошельки',
    'weddings': 'Свадьбы',
    'bath-and-beauty': 'Ванна и красота',
    'toys-and-games': 'Игрушки и игры',
    'books-movies-and-music': 'Книги, кино и музыка',
    'paper-and-party-supplies': 'Товары для праздников',
    'pet-supplies': 'Зоотовары',
    'shoes': 'Обувь',
    'gifts': 'Подарки',
}

stop_parsing_flag = {}

dp = Dispatcher()

# =========================
# Утилиты парсинга
# =========================
def parse_int(s: str):
    if not s:
        return None
    m = re.search(r"(\d+)", s.replace(",", ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except:
        return None


def parse_price(s: str):
    # вытаскиваем первое число из строки
    if not s:
        return None
    m = re.search(r"(\d+[.,]?\d*)", s)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", "."))
    except:
        return None


# =========================
# Selenium Parser
# =========================
class EtsySeleniumParser:
    def __init__(self, headless=False):
        # headless=False — чтобы можно было пройти капчу/баннер, и Etsy чаще отдаёт карточки
        options = Options()
        if headless:
            options.add_argument("--headless=new")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_argument("--window-size=1400,900")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument(
            "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121 Safari/537.36"
        )

        service = Service(ChromeDriverManager().install())
        self.driver = webdriver.Chrome(service=service, options=options)
        self.wait = WebDriverWait(self.driver, 25)

    def close(self):
        try:
            self.driver.quit()
        except:
            pass

    def build_url(self, category, min_price, max_price):
        base = CATEGORY_DICT[category]
        return f"{base}?explicit=1&min={min_price}&max={max_price}"

    def _try_accept_cookies(self):
        # Иногда появляется кнопка Accept/OK — пытаемся нажать, если есть
        candidates = [
            (By.XPATH, "//button[contains(.,'Accept')]"),
            (By.XPATH, "//button[contains(.,'I agree')]"),
            (By.XPATH, "//button[contains(.,'OK')]"),
            (By.XPATH, "//button[contains(.,'Принять')]"),
        ]
        for by, sel in candidates:
            try:
                btn = self.driver.find_element(by, sel)
                if btn and btn.is_displayed():
                    btn.click()
                    time.sleep(1)
                    return
            except:
                pass

    def _scroll_to_load(self, scrolls=6):
        for _ in range(scrolls):
            self.driver.execute_script("window.scrollBy(0, document.body.scrollHeight);")
            time.sleep(1.0)

    def _collect_listing_anchors(self):
        # ищем ссылки на листинги
        # Etsy иногда подгружает — поэтому ждём хоть одну
        self.wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "a[href*='/listing/']")))
        return self.driver.find_elements(By.CSS_SELECTOR, "a[href*='/listing/']")

    def _extract_listing(self, a_tag):
        href = a_tag.get_attribute("href") or ""
        if "/listing/" not in href:
            return None

        code_m = re.search(r"/listing/(\d+)", href)
        code = code_m.group(1) if code_m else "???"

        # title
        title = (a_tag.get_attribute("aria-label") or "").strip()
        if not title:
            t = (a_tag.text or "").strip()
            title = t.split("\n")[0].strip() if t else "Без названия"

        # image
        img_url = ""
        try:
            img = a_tag.find_element(By.CSS_SELECTOR, "img")
            img_url = img.get_attribute("src") or ""
        except:
            img_url = ""

        # пробуем вытащить цену и отзывы из ближайшего контейнера
        price_text = ""
        reviews_val = None
        rating_text = ""

        try:
            container = a_tag.find_element(By.XPATH, "./ancestor::*[self::li or self::div][1]")
        except:
            container = None

        if container:
            # price candidates
            try:
                els = container.find_elements(By.XPATH, ".//*[contains(text(),'$') or contains(text(),'€') or contains(text(),'£')]")
                for el in els[:8]:
                    tx = (el.text or "").strip()
                    if parse_price(tx) is not None:
                        price_text = tx
                        break
            except:
                pass

            # rating (aria-label)
            try:
                stars = container.find_elements(By.XPATH, ".//*[@aria-label]")
                for el in stars[:10]:
                    al = (el.get_attribute("aria-label") or "")
                    if "out of 5" in al or "stars" in al:
                        rating_text = al
                        break
            except:
                pass

            # reviews count
            try:
                revs = container.find_elements(By.XPATH, ".//*[contains(text(),'review') or contains(text(),'reviews') or contains(text(),'отзыв')]")
                for el in revs[:10]:
                    tx = (el.text or "").strip()
                    v = parse_int(tx)
                    if v is not None:
                        reviews_val = v
                        break
            except:
                pass

        listing = {
            "product_url": href.split("?")[0],
            "product_code": code,
            "title": title or "Без названия",
            "image_url": img_url,
            "price": price_text if price_text else "N/A",
            "reviews_count": str(reviews_val) if reviews_val is not None else "N/A",
            "reviews_value": reviews_val,  # int|None
            "rating": rating_text if rating_text else "N/A",
            "published_date": datetime.now().strftime("%d.%m.%Y %H:%M:%S"),
        }
        return listing

    def parse_category(
        self,
        url: str,
        category: str,
        delay: float,
        listing_queue: "queue.Queue",
        user_id: int,
        min_reviews: int,
        max_reviews: int,
        max_pages: int = 5,
    ):
        """
        Парсим страницы категории. В конце кладём ("__CATEGORY_DONE__", category)
        """
        seen_codes = set()

        for page_num in range(1, max_pages + 1):
            if stop_parsing_flag.get(user_id):
                break

            page_url = f"{url}&page={page_num}" if page_num > 1 else url
            try:
                self.driver.get(page_url)
            except Exception as e:
                listing_queue.put(("__LOG__", f"❌ Ошибка загрузки: {e}"))
                break

            time.sleep(2)
            self._try_accept_cookies()
            self._scroll_to_load(scrolls=6)

            try:
                anchors = self._collect_listing_anchors()
            except Exception as e:
                listing_queue.put(("__LOG__", f"⚠️ Не вижу листинги (возможно капча/блок): {e}"))
                break

            got_any = False
            for a in anchors:
                if stop_parsing_flag.get(user_id):
                    break

                item = self._extract_listing(a)
                if not item:
                    continue

                code = item["product_code"]
                if code in seen_codes:
                    continue
                seen_codes.add(code)

                item["category"] = CATEGORY_DICT_RU.get(category, category)

                # фильтр отзывов применяем только если число есть
                rv = item.get("reviews_value")
                if rv is not None and (rv < min_reviews or rv > max_reviews):
                    continue

                listing_queue.put(("__ITEM__", item))
                got_any = True

            if not got_any:
                listing_queue.put(("__LOG__", "⚠️ На странице не нашёл новых карточек. Возможно нужна капча/подтверждение."))

            time.sleep(delay)

        listing_queue.put(("__CATEGORY_DONE__", category))


# =========================
# Telegram send
# =========================
async def send_listing_to_chat(bot: Bot, chat_id: int, listing: dict):
    text = (
        f"<b>{listing['title']}</b>\n\n"
        f"Категория: {listing['category']}\n"
        f"Код товара: {listing['product_code']}\n"
        f"Ссылка: {listing['product_url']}\n"
        f"Отзывы: {listing['reviews_count']}\n"
        f"Рейтинг: {listing['rating']}\n"
        f"Цена: {listing['price']}\n"
        f"Дата: {listing['published_date']}\n"
    )
    img = listing.get("image_url") or ""
    try:
        if img:
            await bot.send_photo(chat_id, img, caption=text)
        else:
            await bot.send_message(chat_id, text)
    except:
        await bot.send_message(chat_id, text)


# =========================
# FSM
# =========================
class ParseStates(StatesGroup):
    choose_category = State()
    set_min_price = State()
    set_max_price = State()
    set_min_reviews = State()
    set_max_reviews = State()
    confirm = State()
    parsing = State()


async def create_category_keyboard(selected):
    buttons = []
    for key in CATEGORY_DICT:
        mark = "✅ " if key in selected else ""
        name = CATEGORY_DICT_RU.get(key, key)
        buttons.append([InlineKeyboardButton(text=f"{mark}{name}", callback_data=f"cat_{key}")])

    if len(selected) == len(CATEGORY_DICT):
        buttons.append([InlineKeyboardButton(text="❌ Снять все", callback_data="toggle_all")])
    else:
        buttons.append([InlineKeyboardButton(text="✅ Выбрать все", callback_data="toggle_all")])

    buttons.append([InlineKeyboardButton(text="➡️ Далее", callback_data="next")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@dp.message(Command("start"))
async def start_command(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(ParseStates.choose_category)
    await state.update_data(categories=[])
    kb = await create_category_keyboard([])
    await message.answer("🔍 <b>Выберите категории Etsy</b>", reply_markup=kb)


@dp.callback_query(F.data.startswith("cat_"), ParseStates.choose_category)
async def toggle_category(callback: CallbackQuery, state: FSMContext):
    cat = callback.data.replace("cat_", "")
    data = await state.get_data()
    selected = data.get("categories", [])

    if cat in selected:
        selected.remove(cat)
    else:
        selected.append(cat)

    await state.update_data(categories=selected)
    kb = await create_category_keyboard(selected)
    await callback.message.edit_reply_markup(reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data == "toggle_all", ParseStates.choose_category)
async def toggle_all(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected = data.get("categories", [])
    selected = [] if len(selected) == len(CATEGORY_DICT) else list(CATEGORY_DICT.keys())
    await state.update_data(categories=selected)
    kb = await create_category_keyboard(selected)
    await callback.message.edit_reply_markup(reply_markup=kb)
    await callback.answer()


@dp.callback_query(F.data == "next", ParseStates.choose_category)
async def next_step(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("categories"):
        await callback.answer("⚠️ Выберите хотя бы одну категорию!", show_alert=True)
        return
    await state.set_state(ParseStates.set_min_price)
    await callback.message.answer("💵 Введите минимальную цену ($):")
    await callback.answer()


@dp.message(ParseStates.set_min_price)
async def set_min_price(message: Message, state: FSMContext):
    try:
        await state.update_data(min_price=int(message.text))
        await state.set_state(ParseStates.set_max_price)
        await message.answer("💰 Введите максимальную цену ($):")
    except:
        await message.answer("❌ Введите число!")


@dp.message(ParseStates.set_max_price)
async def set_max_price(message: Message, state: FSMContext):
    try:
        await state.update_data(max_price=int(message.text))
        await state.set_state(ParseStates.set_min_reviews)
        await message.answer("📊 Минимальное количество отзывов:")
    except:
        await message.answer("❌ Введите число!")


@dp.message(ParseStates.set_min_reviews)
async def set_min_reviews(message: Message, state: FSMContext):
    try:
        await state.update_data(min_reviews=int(message.text))
        await state.set_state(ParseStates.set_max_reviews)
        await message.answer("📈 Максимальное количество отзывов:")
    except:
        await message.answer("❌ Введите число!")


@dp.message(ParseStates.set_max_reviews)
async def set_max_reviews(message: Message, state: FSMContext):
    try:
        await state.update_data(max_reviews=int(message.text))
        data = await state.get_data()

        summary = (
            "<b>Проверь параметры:</b>\n\n"
            f"Категории: {', '.join(CATEGORY_DICT_RU.get(c, c) for c in data['categories'])}\n"
            f"Цена: ${data['min_price']} — ${data['max_price']}\n"
            f"Отзывы: {data['min_reviews']} — {data['max_reviews']}\n\n"
            "Если Etsy покажет капчу/баннер — браузер откроется, пройди один раз, и дальше пойдёт."
        )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🚀 Запустить парсинг", callback_data="parse_start")]]
        )
        await state.set_state(ParseStates.confirm)
        await message.answer(summary, reply_markup=kb)
    except:
        await message.answer("❌ Введите число!")


@dp.callback_query(F.data == "parse_start", ParseStates.confirm)
async def start_parse(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    categories = data["categories"]
    min_price = data["min_price"]
    max_price = data["max_price"]
    min_reviews = data["min_reviews"]
    max_reviews = data["max_reviews"]

    user_id = callback.from_user.id
    stop_parsing_flag[user_id] = False

    stop_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="⛔ Остановить парсинг")]],
        resize_keyboard=True
    )

    await callback.message.answer(
        "🔄 <b>Парсинг запущен!</b>\n"
        "⚠️ Откроется Chrome. Если будет проверка — пройди её.\n"
        "После этого карточки начнут приходить в Telegram.\n\n"
        "Нажми ⛔ чтобы остановить.",
        reply_markup=stop_kb
    )

    await state.set_state(ParseStates.parsing)

    listing_queue: "queue.Queue" = queue.Queue()

    def worker():
        # ВАЖНО: headless=False — чтобы реально грузились карточки.
        parser = EtsySeleniumParser(headless=False)
        try:
            for cat in categories:
                if stop_parsing_flag.get(user_id):
                    break
                url = parser.build_url(cat, min_price, max_price)
                parser.parse_category(
                    url=url,
                    category=cat,
                    delay=2,
                    listing_queue=listing_queue,
                    user_id=user_id,
                    min_reviews=min_reviews,
                    max_reviews=max_reviews,
                    max_pages=5,  # можно увеличить
                )
        finally:
            parser.close()
            listing_queue.put(("__ALL_DONE__", None))

    threading.Thread(target=worker, daemon=True).start()

    sent = 0
    done_cats = 0

    while True:
        await asyncio.sleep(0.1)
        try:
            kind, payload = listing_queue.get_nowait()
        except queue.Empty:
            continue

        if kind == "__ALL_DONE__":
            break

        if kind == "__LOG__":
            await callback.message.answer(str(payload))
            continue

        if kind == "__CATEGORY_DONE__":
            done_cats += 1
            await callback.message.answer(f"✅ Готово: <b>{CATEGORY_DICT_RU.get(payload, payload)}</b> ({done_cats}/{len(categories)})")
            continue

        if kind == "__ITEM__":
            await send_listing_to_chat(bot, user_id, payload)
            sent += 1
            continue

    reason = "остановлен пользователем" if stop_parsing_flag.get(user_id) else "завершён"
    await callback.message.answer(
        f"✅ Парсинг {reason}\n📦 Отправлено: {sent}\n📚 Категорий: {done_cats}/{len(categories)}",
        reply_markup=ReplyKeyboardRemove()
    )

    stop_parsing_flag.pop(user_id, None)
    await state.clear()
    await callback.answer()


@dp.message(F.text == "⛔ Остановить парсинг", ParseStates.parsing)
async def stop_button(message: Message):
    stop_parsing_flag[message.from_user.id] = True
    await message.answer("⏸ Останавливаю... подожди пару секунд.")


# =========================
# RUN
# =========================
bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))

if __name__ == "__main__":
    import logging
    logging.basicConfig(level=logging.INFO)
    print("🤖 Бот запущен!")
    dp.run_polling(bot)
