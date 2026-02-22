import asyncio
import random
import re

from pyrogram import Client, filters

# === ⚠️ ВАЖНО: ЗАПОЛНИТЕ эти поля ===
API_ID = 31170753              # ваш API_ID
API_HASH = "be37858d5c3881e4dc8688644f1a2883"     # ваш API_HASH
SESSION_NAME = "my_user_session"

# Список ID чатов
TARGET_CHAT_IDS = [-1003713624299, -1002460951350, -1003753268570]

BUTTON_TEXTS = ["взять на вбив", "взять лог", "вбиваю"]

INCLUDE_KEYWORDS = [
    "MONZO BANK LIMITED",
    "CREDIT AGRICOLE S.A.",
    "CAIXABANK",
    "bancorp",
    "REVOLUT LIMITED",
    "BANCO SABADELL S.A.",
    "INTESA SANPAOLO SPA",
    "REVOLUT BANK UAB",
]

EXCLUDE_KEYWORDS = [
    "/bin 403163",
    "chase",
    "bank of america",
    "td",
    "truist",
    "sutton",
    "monohrome",
    "выход",
]

BALANCE_MIN = 100
BALANCE_MAX = 100000.0

DELAY_MIN = 0.9
DELAY_MAX = 1.9

BALANCE_REGEX = re.compile(r"баланс:\s*([\d]+(?:\.[\d]+)?)", re.IGNORECASE)

# === Создаём клиент Pyrogram ===
app = Client(
    SESSION_NAME,
    api_id=API_ID,
    api_hash=API_HASH
)

# === Проверка текста на ключевые слова ===
def contains_any(text: str, keywords: list[str]) -> bool:
    text = text.lower()
    return any(k.lower() in text for k in keywords)

# === Извлечение баланса из текста ===
def extract_balance(text: str) -> float | None:
    match = BALANCE_REGEX.search(text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None

# === Обработчик входящих сообщений ===
@app.on_message(filters.chat(TARGET_CHAT_IDS))
async def handler(client, message):
    text = message.text or message.caption or ""
    print(f"[IN] Chat {message.chat.id} | Text: {text}")

    # фильтры включения/исключения
    if not contains_any(text, INCLUDE_KEYWORDS):
        return
    if contains_any(text, EXCLUDE_KEYWORDS):
        return

    # извлечь баланс
    balance = extract_balance(text)
    if balance is None:
        return
    if not (BALANCE_MIN <= balance <= BALANCE_MAX):
        return

    # проверить наличие кнопок
    if not message.reply_markup or not hasattr(message.reply_markup, "inline_keyboard"):
        print("[INFO] No inline buttons")
        return

    for row in message.reply_markup.inline_keyboard:
        for button in row:
            btn_text = button.text or ""
            print(f"[BTN] Found: {btn_text}")

            # если текст кнопки совпадает
            if any(bt.lower() in btn_text.lower() for bt in BUTTON_TEXTS):
                delay = random.uniform(DELAY_MIN, DELAY_MAX)
                await asyncio.sleep(delay)

                # ⭐️ Принцип клика из твоего рабочего кода
                await message.click(btn_text)
                print(f"[CLICK] Clicked: {btn_text}")

# === Запуск клиента ===
print("[START] Starting Pyrogram client...")
app.run()