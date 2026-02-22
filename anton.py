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
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, CallbackQuery, Message, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options

TOKEN = "8275105521:AAEE65uYILsUBS3f1QCZIQmomklRv63eQkY"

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

# Глобальный флаг для остановки парсинга
stop_parsing_flag = {}


class EtsySeleniumParser:
    def __init__(self, headless=True):
        chrome_options = Options()
        if headless:
            chrome_options.add_argument("--headless=new")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_argument(
            "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        self.driver = webdriver.Chrome(options=chrome_options)
        self.driver.maximize_window()

    def build_url(self, category, min_price=None, max_price=None):
        base_url = CATEGORY_DICT.get(category, category)
        params = []
        params.append('explicit=1')
        if min_price is not None:
            params.append(f'min={min_price}')
        if max_price is not None:
            params.append(f'max={max_price}')
        url = f"{base_url}?{'&'.join(params)}"
        return url

    def parse_in_real_time(self, url, chat_id, min_reviews, max_reviews, category, delay, listing_queue, user_id):
        all_listings = []
        page_num = 1

        while True:
            # Проверка флага остановки
            if stop_parsing_flag.get(user_id, False):
                print(f"⛔ Парсинг остановлен пользователем {user_id}")
                break

            page_url = url
            if page_num > 1:
                separator = '&' if '?' in page_url else '?'
                page_url = f"{page_url}{separator}page={page_num}"

            print(f"Парсинг страницы {page_num}: {page_url}")
            self.driver.get(page_url)

            try:
                products = WebDriverWait(self.driver, 10).until(
                    EC.presence_of_all_elements_located(
                        (By.CSS_SELECTOR, "div.v2-listing-card, li.wt-list-unstyled")
                    )
                )
                print(f"Найдено {len(products)} товаров на странице {page_num}")
            except Exception as e:
                print(f"Ошибка при загрузке товаров: {e}")
                break

            for idx, product in enumerate(products):
                # Проверка флага остановки внутри цикла
                if stop_parsing_flag.get(user_id, False):
                    print(f"⛔ Парсинг остановлен пользователем {user_id}")
                    break

                listing = self.extract_listing_data(product)
                if listing:
                    # Проверка на рекламу
                    if self.is_advertisement(listing['seller']):
                        continue

                    listing['category'] = CATEGORY_DICT_RU.get(category, category)
                    reviews_count = int(listing.get('reviews_count', 0))

                    if reviews_count >= min_reviews and (max_reviews is None or reviews_count <= max_reviews):
                        all_listings.append(listing)
                        listing_queue.put(listing)

            # Проверка флага остановки после обработки страницы
            if stop_parsing_flag.get(user_id, False):
                break

            has_next = self.check_next_page()
            if not has_next or not products:
                print("🏁 Достигнута последняя страница")
                break

            page_num += 1
            import time
            time.sleep(delay)

        # Сигнал об окончании парсинга
        listing_queue.put(None)
        print(f"\n🏁 Парсинг завершен. Всего найдено подходящих товаров: {len(all_listings)}")
        return all_listings

    def is_advertisement(self, seller_text):
        """Проверяет, является ли товар рекламой"""
        ad_keywords = [
            'Реклама от продавца Etsy',
            'Реклама продавца Etsy',
            'Ad by Etsy seller',
            'Etsy seller ad',
            'Sponsored',
        ]

        for keyword in ad_keywords:
            if keyword.lower() in seller_text.lower():
                return True
        return False

    def extract_listing_data(self, element):
        try:
            listing = {}

            # Название
            try:
                title_elem = element.find_element(By.CSS_SELECTOR, "h3.v2-listing-card__title, h2.wt-text-caption")
                listing['title'] = title_elem.text.strip()
            except Exception:
                listing['title'] = "Не указано"

            # Ссылка
            try:
                link_elem = element.find_element(By.CSS_SELECTOR, "a.listing-link, a[href*='/listing/']")
                listing['product_url'] = link_elem.get_attribute('href')
                match = re.search(r'/listing/(\d+)', listing['product_url'])
                listing['product_code'] = match.group(1) if match else "Не найден"
            except Exception:
                listing['product_url'] = "Не найдена"
                listing['product_code'] = "Не найден"

            # Картинка
            try:
                img_elem = element.find_element(By.CSS_SELECTOR, "img")
                img_url = img_elem.get_attribute('src') or img_elem.get_attribute('data-src')
                listing['image_url'] = re.sub(r'il_\d+x\d+', 'il_fullxfull', img_url) if img_url else "Не найдена"
            except Exception:
                listing['image_url'] = "Не найдена"

            # Продавец и отзывы
            seller_name = "Не указан"
            reviews_count = "0"

            try:
                text_elements = element.find_elements(By.CSS_SELECTOR,
                                                      "p.wt-text-caption, span.wt-text-caption, div.wt-text-caption")

                for text_elem in text_elements:
                    text = text_elem.text.strip()

                    # Ищем отзывы в формате (число) с учетом пробелов и запятых
                    match_reviews = re.search(r'\((\d+(?:[,\s]\d+)*)\)', text)
                    if match_reviews:
                        reviews_count = match_reviews.group(1).replace(',', '').replace(' ', '').replace('\xa0', '')
                        continue

                    # Если это не отзывы и текст не пустой - вероятно это продавец
                    if text and not re.match(r'^\(\d+[\s,\d]*\)$', text) and len(text) > 2:
                        seller_name = re.sub(r'\s*\(\d+(?:[,\s]\d+)*\)\s*', '', text).strip()

            except Exception:
                pass

            listing['seller'] = seller_name
            listing['reviews_count'] = reviews_count

            # Рейтинг
            try:
                rating_elem = element.find_element(By.CSS_SELECTOR, "input[name='rating']")
                listing['rating'] = rating_elem.get_attribute('value')
            except Exception:
                listing['rating'] = "0"

            # Цена
            try:
                price_elem = element.find_element(By.CSS_SELECTOR, "span.currency-value")
                currency_elem = element.find_element(By.CSS_SELECTOR, "span.currency-symbol")
                listing['price'] = f"{price_elem.text} {currency_elem.text}"
            except Exception:
                try:
                    price_elem = element.find_element(By.CSS_SELECTOR, "p.wt-text-title-01, span.wt-text-title-01")
                    listing['price'] = price_elem.text.strip()
                except Exception:
                    listing['price'] = "Не указана"

            listing['country'] = "не ебу мне похуй честно;)"
            listing['published_date'] = datetime.now().strftime('%d.%m.%Y %H:%M:%S')
            return listing

        except Exception:
            return None

    def check_next_page(self):
        try:
            self.driver.find_element(
                By.CSS_SELECTOR,
                "a.wt-btn[data-page], a[aria-label*='Next'], a[aria-label*='Следующая']"
            )
            return True
        except Exception:
            return False

    def close(self):
        self.driver.quit()

    @staticmethod
    def save_to_csv(listings, filename):
        if not listings:
            return
        keys = [
            'category', 'seller', 'title', 'country', 'product_url', 'image_url',
            'product_code', 'rating', 'reviews_count', 'price', 'published_date'
        ]
        with open(filename, 'w', newline='', encoding='utf-8-sig') as f:
            writer = csv.DictWriter(f, fieldnames=keys)
            writer.writeheader()
            writer.writerows(listings)


async def send_listing_to_chat(bot, chat_id, listing):
    text = (
        f"<b>Категория:</b> {listing['category']}\n"
        f"<b>Название:</b> {listing['title']}\n"
        f"<b>Продавец:</b> {listing['seller']}\n"
        f"<b>Страна:</b> {listing['country']}\n"
        f"<b>Ссылка:</b> {listing['product_url']}\n"
        f"<b>Картинка:</b> {listing['image_url']}\n"
        f"<b>Код:</b> {listing['product_code']}\n"
        f"<b>Рейтинг:</b> {listing['rating']}\n"
        f"<b>Отзывы:</b> {listing['reviews_count']}\n"
        f"<b>Цена:</b> {listing['price']}\n"
        f"<b>Дата:</b> {listing['published_date']}\n"
        "━━━━━━━━━━━━━━━━━━━━"
    )
    try:
        await bot.send_message(chat_id, text)
    except Exception as e:
        print(f"❌ Ошибка при отправке сообщения: {e}")


class ParseStates(StatesGroup):
    choose_category = State()
    set_min_price = State()
    set_max_price = State()
    set_min_reviews = State()
    set_max_reviews = State()
    confirm = State()
    parsing = State()


bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()


# Функция для создания клавиатуры категорий
async def create_category_keyboard(selected_categories):
    buttons = []
    for cat in CATEGORY_DICT:
        checkmark = "✅ " if cat in selected_categories else ""
        text = f"{checkmark}{CATEGORY_DICT_RU.get(cat, cat)}"
        buttons.append([InlineKeyboardButton(text=text, callback_data=f"cat_{cat}")])

    # Кнопка "Выбрать все / Снять все"
    if len(selected_categories) == len(CATEGORY_DICT):
        buttons.append([InlineKeyboardButton(text="❌ Снять все", callback_data="toggle_all")])
    else:
        buttons.append([InlineKeyboardButton(text="✅ Выбрать все", callback_data="toggle_all")])

    # Кнопка "Далее"
    buttons.append([InlineKeyboardButton(text="➡️ Далее", callback_data="next")])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


@dp.message(Command("start"))
async def start_command(message: Message, state: FSMContext):
    await state.clear()
    await state.set_state(ParseStates.choose_category)
    await state.update_data(categories=[])

    kb = await create_category_keyboard([])
    await message.answer("🔍 <b>Выберите категории для парсинга</b> (кликните по нужным):", reply_markup=kb)


@dp.callback_query(F.data.startswith("cat_"), ParseStates.choose_category)
async def category_toggle(callback: CallbackQuery, state: FSMContext):
    cat = callback.data.replace("cat_", "")
    data = await state.get_data()
    cats = data.get("categories", [])

    # Переключение категории
    if cat in cats:
        cats.remove(cat)
        await callback.answer(f"❌ Убрана: {CATEGORY_DICT_RU.get(cat, cat)}")
    else:
        cats.append(cat)
        await callback.answer(f"✅ Добавлена: {CATEGORY_DICT_RU.get(cat, cat)}")

    await state.update_data(categories=cats)

    # Обновление клавиатуры
    kb = await create_category_keyboard(cats)
    await callback.message.edit_reply_markup(reply_markup=kb)


@dp.callback_query(F.data == "toggle_all", ParseStates.choose_category)
async def toggle_all_categories(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    cats = data.get("categories", [])

    # Если все выбраны - снять все, иначе - выбрать все
    if len(cats) == len(CATEGORY_DICT):
        cats = []
        await callback.answer("❌ Все категории сняты")
    else:
        cats = list(CATEGORY_DICT.keys())
        await callback.answer("✅ Все категории выбраны")

    await state.update_data(categories=cats)

    # Обновление клавиатуры
    kb = await create_category_keyboard(cats)
    await callback.message.edit_reply_markup(reply_markup=kb)


@dp.callback_query(F.data == "next", ParseStates.choose_category)
async def category_next(callback: CallbackQuery, state: FSMContext):
    cats = (await state.get_data()).get("categories", [])
    if not cats:
        await callback.answer("⚠️ Сначала выберите хотя бы одну категорию!")
        return
    await state.set_state(ParseStates.set_min_price)
    await callback.message.answer("💵 <b>Минимальная цена ($):</b>")
    await callback.answer()


@dp.message(ParseStates.set_min_price)
async def set_min_price(message: Message, state: FSMContext):
    try:
        value = int(message.text)
        await state.update_data(min_price=value)
        await state.set_state(ParseStates.set_max_price)
        await message.answer("💰 <b>Максимальная цена ($):</b>")
    except:
        await message.answer("❌ Введите только целое число!")


@dp.message(ParseStates.set_max_price)
async def set_max_price(message: Message, state: FSMContext):
    try:
        value = int(message.text)
        await state.update_data(max_price=value)
        await state.set_state(ParseStates.set_min_reviews)
        await message.answer("📊 <b>Минимальное число отзывов:</b>")
    except:
        await message.answer("❌ Введите только целое число!")


@dp.message(ParseStates.set_min_reviews)
async def set_min_reviews(message: Message, state: FSMContext):
    try:
        value = int(message.text)
        await state.update_data(min_reviews=value)
        await state.set_state(ParseStates.set_max_reviews)
        await message.answer("📈 <b>Максимальное число отзывов:</b>")
    except:
        await message.answer("❌ Введите только целое число!")


@dp.message(ParseStates.set_max_reviews)
async def set_max_reviews(message: Message, state: FSMContext):
    try:
        value = int(message.text)
        await state.update_data(max_reviews=value)
        data = await state.get_data()
        txt = (
            f"📂 <b>Категории:</b> {', '.join(CATEGORY_DICT_RU.get(cat, cat) for cat in data['categories'])}\n"
            f"💵 <b>Цена:</b> ${data['min_price']} - ${data['max_price']}\n"
            f"💬 <b>Отзывы:</b> {data['min_reviews']} - {data['max_reviews']}\n"
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="🚀 Запустить парсинг", callback_data="parse_start")]]
        )
        await state.set_state(ParseStates.confirm)
        await message.answer(f"<b>Проверьте ваши настройки:</b>\n\n{txt}", reply_markup=kb)
    except:
        await message.answer("❌ Введите только целое число!")


@dp.callback_query(F.data == "parse_start", ParseStates.confirm)
async def start_parse(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    categories = data['categories']
    min_price = data['min_price']
    max_price = data['max_price']
    min_reviews = data['min_reviews']
    max_reviews = data['max_reviews']
    delay = 3

    user_id = callback.from_user.id
    stop_parsing_flag[user_id] = False

    # ReplyKeyboard с кнопкой остановки (отображается внизу экрана)
    stop_kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="⛔ Остановить парсинг")]],
        resize_keyboard=True
    )

    await callback.message.answer(
        "🔄 <b>Парсинг Etsy запущен!</b> Вам будут приходить объявления в реальном времени...\n"
        "Парсинг будет продолжаться до последней страницы или до нажатия кнопки остановки.",
        reply_markup=stop_kb
    )
    await state.set_state(ParseStates.parsing)

    loop = asyncio.get_event_loop()
    listing_queue = queue.Queue()

    # Запуск парсера в отдельном потоке
    def worker(category):
        parser = EtsySeleniumParser(headless=True)
        try:
            url = parser.build_url(category, min_price, max_price)
            parser.parse_in_real_time(url, callback.from_user.id, min_reviews, max_reviews, category, delay,
                                      listing_queue, user_id)
        finally:
            parser.close()

    # Запускаем парсер
    threading.Thread(target=worker, args=(categories[0],), daemon=True).start()

    # Обработка очереди в асинхронном режиме
    sent_count = 0
    while True:
        await asyncio.sleep(0.1)

        try:
            listing = listing_queue.get_nowait()
            if listing is None:  # Сигнал завершения
                break
            await send_listing_to_chat(bot, callback.from_user.id, listing)
            sent_count += 1
        except queue.Empty:
            continue

    stop_reason = "остановлен пользователем" if stop_parsing_flag.get(user_id,
                                                                       False) else "завершён (все страницы обработаны)"
    await callback.message.answer(
        f"✅ <b>Парсинг {stop_reason}!</b> Найдено объявлений: {sent_count}",
        reply_markup=ReplyKeyboardRemove()
    )

    # Очистка флага
    if user_id in stop_parsing_flag:
        del stop_parsing_flag[user_id]

    await state.clear()


# Обработчик нажатия на кнопку остановки (текстовое сообщение)
@dp.message(F.text == "⛔ Остановить парсинг", ParseStates.parsing)
async def stop_parsing_button(message: Message, state: FSMContext):
    user_id = message.from_user.id
    stop_parsing_flag[user_id] = True
    await message.answer("⏸ <b>Парсинг останавливается...</b> Подождите завершения текущей страницы.")


if __name__ == "__main__":
    import logging

    logging.basicConfig(level=logging.INFO)
    dp.run_polling(bot)
