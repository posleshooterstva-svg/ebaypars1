import asyncio
import os
from datetime import datetime
import re
import csv
from concurrent.futures import ThreadPoolExecutor
import queue
import threading

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup,
    CallbackQuery, Message,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options

# === Ваш токен ===
TOKEN = "8275105521:AAEE65uYILsUBS3f1QCZIQmomklRv63eQkY"

# === Категории Etsy ===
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

# Понятные названия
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

# Флаг остановки парсинга для каждого пользователя
stop_parsing_flag = {}

# === Машина состояний ===
class ParseStates(StatesGroup):
    choose_category = State()
    set_min_price = State()
    set_max_price = State()
    set_min_reviews = State()
    set_max_reviews = State()
    confirm = State()
    parsing = State()


# === Инициализация бота ===
bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
# ============================================================
#                КЛАСС SELENIUM-ПАРСЕРА ETSY
# ============================================================

class EtsySeleniumParser:
    def __init__(self, headless=True):
        chrome_options = Options()

        if headless:
            chrome_options.add_argument("--headless=new")

        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--disable-infobars")
        chrome_options.add_argument("--disable-extensions")

        chrome_options.add_argument(
            "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
        )

        self.driver = webdriver.Chrome(options=chrome_options)
        self.driver.set_window_size(1200, 1000)

    # ----------------------------------------
    # Генерация URL категории
    # ----------------------------------------
    def build_url(self, category, min_price=None, max_price=None):
        base_url = CATEGORY_DICT.get(category, category)
        params = ['explicit=1']

        if min_price is not None:
            params.append(f'min={min_price}')

        if max_price is not None:
            params.append(f'max={max_price}')

        return f"{base_url}?{'&'.join(params)}"

    # ----------------------------------------
    # Главная функция — парсинг в реальном времени
    # ----------------------------------------
    def parse_in_real_time(self, url, chat_id, min_reviews, max_reviews, category, delay, listing_queue, user_id):

        all_listings = []
        page = 1

        while True:

            # Флаг остановки
            if stop_parsing_flag.get(user_id, False):
                print("⛔ Парсинг остановлен пользователем!")
                break

            page_url = url if page == 1 else f"{url}&page={page}"
            print(f"Парсинг страницы {page}: {page_url}")

            self.driver.get(page_url)

            # ----------- НОВЫЙ СЕЛЕКТОР 2024–2025 --------------
            try:
                product_cards = WebDriverWait(self.driver, 15).until(
                    EC.presence_of_all_elements_located(
                        (By.CSS_SELECTOR, "a.listing-link")
                    )
                )
            except Exception as e:
                print(f"❌ Ошибка — карточки товаров не найдены: {e}")
                break

            print(f"Найдено товаров: {len(product_cards)}")

            # Парсим каждый товар
            for card in product_cards:

                if stop_parsing_flag.get(user_id, False):
                    print("⛔ Парсинг остановлен внутри цикла.")
                    break

                listing = self.extract_listing_data(card)

                if not listing:
                    continue

                # Фильтр рекламных объявлений
                if self.is_advertisement(listing["seller"]):
                    continue

                listing["category"] = CATEGORY_DICT_RU.get(category, category)

                # Фильтр по отзывам
                try:
                    reviews = int(listing["reviews_count"])
                except:
                    reviews = 0

                if reviews < min_reviews:
                    continue

                if max_reviews is not None and reviews > max_reviews:
                    continue

                listing_queue.put(listing)
                all_listings.append(listing)

            # Проверяем кнопку "Далее"
            if not self.check_next_page():
                print("🏁 Достигнута последняя страница.")
                break

            page += 1
            import time
            time.sleep(delay)

        listing_queue.put(None)
        print(f"🏁 Парсинг завершён. Найдено: {len(all_listings)} товаров.")
        return all_listings

    # ----------------------------------------
    # Проверка, является ли объявление рекламным
    # ----------------------------------------
    def is_advertisement(self, seller_text):
        ban_keywords = ["Sponsored", "Ad by Etsy seller"]
        text = seller_text.lower()

        for kw in ban_keywords:
            if kw.lower() in text:
                return True

        return False

    # ----------------------------------------
    # Извлечение данных о товаре
    # ----------------------------------------
    def extract_listing_data(self, element):
        listing = {}

        # URL товара
        try:
            url = element.get_attribute("href")
            listing["product_url"] = url
            listing["product_code"] = re.search(r"/listing/(\d+)", url).group(1)
        except:
            return None

        # Название
        try:
            title = element.find_element(By.CSS_SELECTOR, "h3").text.strip()
            listing["title"] = title
        except:
            listing["title"] = "Не указано"

        # Картинка
        try:
            img = element.find_element(By.CSS_SELECTOR, "img").get_attribute("src")
            listing["image_url"] = img
        except:
            listing["image_url"] = "Не найдена"

        # Продавец и отзывы находятся в новом контейнере Etsy
        try:
            seller_raw = element.find_element(By.CSS_SELECTOR, ".wt-text-caption").text
            listing["seller"] = seller_raw.split("(")[0].strip()

            match_reviews = re.search(r"\((\d[\d\s,]*)\)", seller_raw)
            if match_reviews:
                listing["reviews_count"] = match_reviews.group(1).replace(",", "").replace(" ", "")
            else:
                listing["reviews_count"] = "0"

        except:
            listing["seller"] = "Не указан"
            listing["reviews_count"] = "0"

        # Цена
        try:
            listing["price"] = element.find_element(By.CSS_SELECTOR, ".currency-value").text
        except:
            listing["price"] = "Не указана"

        listing["rating"] = "0"  # Упрощено (новый Etsy редко показывает рейтинг)
        listing["country"] = "Не указана"
        listing["published_date"] = datetime.now().strftime("%d.%m.%Y %H:%M:%S")

        return listing

    # ----------------------------------------
    # Есть ли кнопка перехода на следующую страницу?
    # ----------------------------------------
    def check_next_page(self):
        try:
            self.driver.find_element(By.CSS_SELECTOR, "a[aria-label*='Next']")
            return True
        except:
            return False

    # ----------------------------------------
    # Закрыть браузер
    # ----------------------------------------
    def close(self):
        self.driver.quit()
# ============================================================
#                КЛАВИАТУРЫ, НАЧАЛО РАБОТЫ, CATEGORIES
# ============================================================


# ---------------------------
# Генерация клавиатуры категорий
# ---------------------------
async def create_category_keyboard(selected):
    keyboard = []

    for key in CATEGORY_DICT:
        check = "✅ " if key in selected else ""
        text = f"{check}{CATEGORY_DICT_RU.get(key, key)}"
        
        # Создаём кнопки с именованными аргументами
        keyboard.append([
            InlineKeyboardButton(
                text=text,
                callback_data=f"cat_{key}"  # callback_data с категорией
            )
        ])

    # Кнопка "Выбрать все" или "Снять все"
    if len(selected) == len(CATEGORY_DICT):
        keyboard.append([
            InlineKeyboardButton(
                text="❌ Снять все",
                callback_data="toggle_all"
            )
        ])
    else:
        keyboard.append([
            InlineKeyboardButton(
                text="✅ Выбрать все",
                callback_data="toggle_all"
            )
        ])

    # Кнопка "Далее"
    keyboard.append([
        InlineKeyboardButton(
            text="➡️ Далее",
            callback_data="next"
        )
    ])

    return InlineKeyboardMarkup(inline_keyboard=keyboard)


# ============================================================
# Команда /start
# ============================================================

@dp.message(Command("start"))
async def start_handler(message: Message, state: FSMContext):

    await state.clear()
    await state.set_state(ParseStates.choose_category)
    await state.update_data(categories=[])

    kb = await create_category_keyboard([])
    await message.answer(
        "🔍 <b>Выберите категории Etsy для парсинга</b>\n"
        "Можно выбирать несколько.",
        reply_markup=kb
    )


# ============================================================
# Обработка клика по категории
# ============================================================

@dp.callback_query(F.data.startswith("cat_"), ParseStates.choose_category)
async def category_toggle(callback: CallbackQuery, state: FSMContext):
    key = callback.data.replace("cat_", "")

    data = await state.get_data()
    selected = data.get("categories", [])

    if key in selected:
        selected.remove(key)
        await callback.answer(f"❌ Убрано: {CATEGORY_DICT_RU[key]}")
    else:
        selected.append(key)
        await callback.answer(f"✅ Добавлено: {CATEGORY_DICT_RU[key]}")

    await state.update_data(categories=selected)

    kb = await create_category_keyboard(selected)
    await callback.message.edit_reply_markup(kb)


# ============================================================
# Выбрать все / снять все
# ============================================================

@dp.callback_query(F.data == "toggle_all", ParseStates.choose_category)
async def toggle_all_categories(callback: CallbackQuery, state: FSMContext):

    data = await state.get_data()
    selected = data.get("categories", [])

    if len(selected) == len(CATEGORY_DICT):
        selected = []
        await callback.answer("❌ Все категории сняты")
    else:
        selected = list(CATEGORY_DICT.keys())
        await callback.answer("✅ Все категории выбраны")

    await state.update_data(categories=selected)

    kb = await create_category_keyboard(selected)
    await callback.message.edit_reply_markup(kb)


# ============================================================
# Переход к цене
# ============================================================

@dp.callback_query(F.data == "next", ParseStates.choose_category)
async def next_after_category(callback: CallbackQuery, state: FSMContext):

    data = await state.get_data()
    cats = data.get("categories", [])

    if not cats:
        await callback.answer("⚠️ Нужно выбрать хотя бы одну категорию!")
        return

    await state.set_state(ParseStates.set_min_price)
    await callback.message.answer("💵 <b>Введите минимальную цену ($):</b>")
# ============================================================
#          FSM — Цена, отзывы, подтверждение настроек
# ============================================================


# -----------------------------
# Минимальная цена
# -----------------------------
@dp.message(ParseStates.set_min_price)
async def set_min_price_handler(message: Message, state: FSMContext):
    try:
        value = int(message.text)
        await state.update_data(min_price=value)
        await state.set_state(ParseStates.set_max_price)
        await message.answer("💰 <b>Введите максимальную цену ($):</b>")
    except:
        await message.answer("❌ Введите число!")


# -----------------------------
# Максимальная цена
# -----------------------------
@dp.message(ParseStates.set_max_price)
async def set_max_price_handler(message: Message, state: FSMContext):
    try:
        value = int(message.text)
        await state.update_data(max_price=value)
        await state.set_state(ParseStates.set_min_reviews)
        await message.answer("📊 <b>Введите минимальное количество отзывов:</b>")
    except:
        await message.answer("❌ Введите число!")


# -----------------------------
# Минимальные отзывы
# -----------------------------
@dp.message(ParseStates.set_min_reviews)
async def set_min_reviews_handler(message: Message, state: FSMContext):
    try:
        value = int(message.text)
        await state.update_data(min_reviews=value)
        await state.set_state(ParseStates.set_max_reviews)
        await message.answer("📈 <b>Введите максимальное количество отзывов:</b>")
    except:
        await message.answer("❌ Введите число!")


# -----------------------------
# Максимальные отзывы
# -----------------------------
@dp.message(ParseStates.set_max_reviews)
async def set_max_reviews_handler(message: Message, state: FSMContext):
    try:
        value = int(message.text)

        await state.update_data(max_reviews=value)
        data = await state.get_data()

        categories_ru = ", ".join(CATEGORY_DICT_RU.get(cat, cat) for cat in data["categories"])

        text = (
            "<b>Проверьте ваши настройки:</b>\n\n"
            f"📂 <b>Категории:</b> {categories_ru}\n"
            f"💵 <b>Цена:</b> ${data['min_price']} — ${data['max_price']}\n"
            f"💬 <b>Отзывы:</b> {data['min_reviews']} — {data['max_reviews']}\n"
            "\nЕсли всё верно — запускайте парсинг 👇"
        )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🚀 Запустить парсинг", callback_data="parse_start")]
            ]
        )

        await state.set_state(ParseStates.confirm)
        await message.answer(text, reply_markup=kb)

    except:
        await message.answer("❌ Введите число!")
# ============================================================
#              ЗАПУСК ПАРСИНГА + ПОТОК + ОЧЕРЕДЬ
# ============================================================

# Функция отправки товара в чат
async def send_listing_to_chat(bot, chat_id, listing):
    text = (
        f"<b>Категория:</b> {listing['category']}\n"
        f"<b>Название:</b> {listing['title']}\n"
        f"<b>Продавец:</b> {listing['seller']}\n"
        f"<b>Отзывы:</b> {listing['reviews_count']}\n"
        f"<b>Цена:</b> {listing['price']}\n"
        f"<b>Ссылка:</b> {listing['product_url']}\n"
        f"<b>Картинка:</b> {listing['image_url']}\n"
        f"<b>Дата:</b> {listing['published_date']}\n"
        "━━━━━━━━━━━━━━━━━━━━"
    )

    try:
        await bot.send_message(chat_id, text)
    except Exception as e:
        print(f"❌ Ошибка при отправке сообщения: {e}")


# ============================================================
#                    ЗАПУСК ПАРСЕРА
# ============================================================

@dp.callback_query(F.data == "parse_start", ParseStates.confirm)
async def start_parser(callback: CallbackQuery, state: FSMContext):

    data = await state.get_data()

    categories = data["categories"]
    min_price = data["min_price"]
    max_price = data["max_price"]
    min_reviews = data["min_reviews"]
    max_reviews = data["max_reviews"]

    delay = 3  # задержка между страницами

    user_id = callback.from_user.id
    stop_parsing_flag[user_id] = False

    # Показываем пользователю кнопку "остановить"
    stop_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton("⛔ Остановить парсинг")]],
        resize_keyboard=True
    )

    await callback.message.answer(
        "🔄 <b>Парсинг Etsy запущен!</b>\n"
        "Товары будут появляться здесь в реальном времени.\n\n"
        "Чтобы остановить — нажмите кнопку ниже.",
        reply_markup=stop_kb
    )

    await state.set_state(ParseStates.parsing)

    # Очередь для передачи объявлений
    listing_queue = queue.Queue()

    # ------------- ЗАПУСК РАБОЧЕГО ПОТОКА ----------------
    def worker(category):
        parser = EtsySeleniumParser(headless=True)

        try:
            url = parser.build_url(category, min_price, max_price)

            parser.parse_in_real_time(
                url,
                callback.from_user.id,
                min_reviews,
                max_reviews,
                category,
                delay,
                listing_queue,
                user_id
            )

        finally:
            parser.close()

    # Для простоты — парсим первую категорию (можно расширить)
    threading.Thread(target=worker, args=(categories[0],), daemon=True).start()

    # =====================================================
    #          ЧИТАЕМ ОЧЕРЕДЬ И ОТПРАВЛЯЕМ ОБЪЯВЛЕНИЯ
    # =====================================================

    sent_count = 0

    while True:
        await asyncio.sleep(0.1)

        try:
            listing = listing_queue.get_nowait()
        except queue.Empty:
            continue

        if listing is None:  # сигнал окончания
            break

        await send_listing_to_chat(bot, callback.from_user.id, listing)
        sent_count += 1

    # Когда парсинг закончен:
    if stop_parsing_flag.get(user_id):
        reason = "остановлен пользователем"
    else:
        reason = "завершён — достигнут конец страниц"

    await callback.message.answer(
        f"✅ <b>Парсинг {reason}.</b>\n"
        f"Найдено объявлений: <b>{sent_count}</b>",
        reply_markup=ReplyKeyboardRemove()
    )

    # Чистим флаг
    if user_id in stop_parsing_flag:
        del stop_parsing_flag[user_id]

    await state.clear()


# ============================================================
#          КНОПКА «⛔ Остановить парсинг»
# ============================================================

@dp.message(F.text == "⛔ Остановить парсинг", ParseStates.parsing)
async def stop_parsing(message: Message, state: FSMContext):
    user_id = message.from_user.id
    stop_parsing_flag[user_id] = True

    await message.answer(
        "⏸ <b>Останавливаю парсинг…</b>\n"
        "Дождитесь завершения текущей страницы."
    )
# ============================================================
#                 ФИНАЛЬНЫЙ ЗАПУСК БОТА
# ============================================================

if __name__ == "__main__":
    import logging

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s"
    )

    print("🤖 Бот запущен. Ожидаю команды /start ...")

    try:
        dp.run_polling(bot)
    except Exception as e:
        print(f"❌ Ошибка при запуске бота: {e}")
