import sys
import json
import os
import re
import asyncio
import smtplib
import time
from unidecode import unidecode
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import FSInputFile
from email_validator import validate_email, EmailNotValidError

# ===============================
#        НАСТРОЙКИ
# ===============================
BOT_TOKEN = "8172373498:AAFzPrpFBWPt4CFePpYUaErFryB3lL1gtG8"

ALLOWED_USERS = {
    1652070027, 1120278102, 7561915100, 7867631468,
    907222142, 8454579592, 8180625706,
    992796596, 8342457029, 7805220544
}

SMTP_HOST = "gmail-smtp-in.l.google.com"
SMTP_PORT = 25
SMTP_TIMEOUT = 8
MAX_PARALLEL_SMTP = 3

PROGRESS_UPDATE_EVERY_SEC = 0.7
TXT_NOTIFY_EVERY_FOUND = True          # <-- как ты просил: каждый найденный валид
TXT_NOTIFY_THROTTLE_SEC = 0.25         # <-- чтобы не словить флуд-лимит телеги на больших файлах

# ===============================
#        ПРОВЕРКА ЗАВИСИМОСТЕЙ
# ===============================
for m in ["aiogram", "email_validator", "dns", "unidecode"]:
    try:
        __import__(m)
    except ImportError:
        print(f"❌ Не установлен модуль: {m}")
        sys.exit(1)

# ===============================
#            ИНИЦИАЛИЗАЦИЯ
# ===============================
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

smtp_semaphore = asyncio.Semaphore(MAX_PARALLEL_SMTP)
email_cache: dict[str, bool] = {}

# ===============================
#        EMAIL ВАЛИДАЦИЯ
# ===============================
def is_syntax_valid(email: str) -> bool:
    try:
        validate_email(email)
        return True
    except EmailNotValidError:
        return False

async def smtp_check(email: str) -> bool:
    if email in email_cache:
        return email_cache[email]

    async with smtp_semaphore:
        try:
            server = smtplib.SMTP(timeout=SMTP_TIMEOUT)
            server.connect(SMTP_HOST, SMTP_PORT)
            server.helo()
            server.mail("validator@gmail.com")
            code, _ = server.rcpt(email)
            server.quit()

            ok = code in (250, 251)
            email_cache[email] = ok
            return ok
        except Exception:
            email_cache[email] = False
            return False

# ===============================
#   НОРМАЛИЗАЦИЯ shop → email
# ===============================
def normalize_shop_to_email(seller: str) -> str | None:
    if not seller:
        return None
    s = unidecode(seller.lower().strip())
    s = s.replace("&", "and")
    s = re.sub(r"[^a-z0-9]+", ".", s)
    s = re.sub(r"\.{2,}", ".", s).strip(".")
    s = s[:64]
    return f"{s}@gmail.com" if s else None

# ===============================
#        ПРОГРЕСС-БАР (1 сообщение)
# ===============================
def render_progress(done: int, total: int, valid: int, mode: str) -> str:
    if total <= 0:
        percent = 100
    else:
        percent = int(done / total * 100)
        if percent > 100:
            percent = 100

    filled = percent // 5
    bar = "█" * filled + "░" * (20 - filled)

    return (
        f"🔄 Проверка email ({mode})\n"
        f"{bar} {percent}%\n"
        f"Обработано: {done} / {total}\n"
        f"Валидных: {valid}"
    )

async def safe_edit(msg_obj: types.Message, text: str):
    # чтобы не падать, если текст тот же или телега режет частоту
    try:
        await msg_obj.edit_text(text)
    except Exception:
        pass

# ===============================
#        JSON ОБРАБОТКА
# ===============================
async def process_json(path: str, msg: types.Message):
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)

    keys = sorted(data.keys(), key=lambda x: int(x))
    total = len(keys)
    valid_objects = {}

    progress_msg = await msg.answer(render_progress(0, total, 0, "JSON"))
    last_update = time.time()

    for idx, key in enumerate(keys, 1):
        item = data.get(key, {}) or {}
        seller = item.get("seller") or item.get("seller_name")
        if not seller:
            continue

        email = normalize_shop_to_email(seller)
        if not email or not is_syntax_valid(email):
            continue

        if await smtp_check(email):
            item["email"] = email
            valid_objects[key] = item

        now = time.time()
        if (now - last_update) >= PROGRESS_UPDATE_EVERY_SEC or idx == total:
            await safe_edit(progress_msg, render_progress(idx, total, len(valid_objects), "JSON"))
            last_update = now

    if not valid_objects:
        await safe_edit(progress_msg, "❌ Валидных email не найдено (JSON).")
        return

    out = "valid_json_with_emails.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(valid_objects, f, ensure_ascii=False, indent=2)

    await msg.reply_document(
        FSInputFile(out),
        caption=f"✅ JSON готов. Валидных объектов: {len(valid_objects)}"
    )
    os.remove(out)

# ===============================
#        TXT ОБРАБОТКА (ОПТИМ + НАХОДКИ В ЧАТ)
# ===============================
def parse_txt_pairs(lines: list[str]) -> list[tuple[str, str]]:
    pairs = []
    for line in lines:
        if "|" not in line:
            continue
        url, shop = map(str.strip, line.split("|", 1))
        if not url or not shop:
            continue
        email = normalize_shop_to_email(shop)
        if email and is_syntax_valid(email):
            pairs.append((email, url))
    return pairs

async def process_txt(path: str, msg: types.Message):
    with open(path, "r", encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip()]

    pairs = parse_txt_pairs(lines)
    total = len(pairs)
    if total == 0:
        await msg.reply("❌ TXT: не нашёл строк формата `URL | shop name` или после нормализации email пустой.")
        return

    progress_msg = await msg.answer(render_progress(0, total, 0, "TXT"))
    last_update = time.time()

    valid: list[tuple[str, str]] = []
    last_notify = 0.0

    # Проверяем последовательно, но SMTP внутри с кешом и семафором (если захочешь — сделаю батч/очередь)
    for idx, (email, link) in enumerate(pairs, 1):
        if await smtp_check(email):
            valid.append((email, link))

            # <-- как ты просил: каждый раз когда найдено совпадение почта+ссылка
            if TXT_NOTIFY_EVERY_FOUND:
                now = time.time()
                if now - last_notify >= TXT_NOTIFY_THROTTLE_SEC:
                    await msg.answer(f"✅ Нашёл: {email} | {link}")
                    last_notify = now

        now = time.time()
        if (now - last_update) >= PROGRESS_UPDATE_EVERY_SEC or idx == total:
            await safe_edit(progress_msg, render_progress(idx, total, len(valid), "TXT"))
            last_update = now

    if not valid:
        await safe_edit(progress_msg, "❌ TXT: валидных email не найдено (после SMTP).")
        return

    out = "valid_emails_links.txt"
    with open(out, "w", encoding="utf-8") as f:
        for e, l in valid:
            f.write(f"{e} | {l}\n")

    await msg.reply_document(
        FSInputFile(out),
        caption=f"✅ TXT готов. Валидных email: {len(valid)}"
    )
    os.remove(out)

# ===============================
#            HANDLERS
# ===============================
@dp.message(Command("start"))
async def start(msg: types.Message):
    if msg.from_user.id not in ALLOWED_USERS:
        await msg.reply("🚫 Доступ запрещён.")
        return
    await msg.reply("👋 Отправь файл:\n• JSON (.json/.txt)\n• или TXT `URL | shop name`")

@dp.message(F.document)
async def handle_file(msg: types.Message):
    if msg.from_user.id not in ALLOWED_USERS:
        await msg.reply("🚫 Доступ запрещён.")
        return

    doc = msg.document
    filename = os.path.basename(doc.file_name)
    await msg.answer(f"📥 Файл получен: {filename}. Пытаюсь определить тип...")

    os.makedirs("downloads", exist_ok=True)
    file = await bot.get_file(doc.file_id)
    path = os.path.join("downloads", filename)
    await bot.download_file(file.file_path, path)

    # 1) Пробуем JSON
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            json.load(f)
        await msg.answer("📦 Это JSON. Запускаю JSON-обработку...")
        await process_json(path, msg)
    except Exception:
        await msg.answer("📄 JSON не распознан. Перехожу в TXT режим...")
        await process_txt(path, msg)

    try:
        os.remove(path)
    except Exception:
        pass

# ===============================
#              START
# ===============================
async def main():
    # Убираем webhook и старые апдейты, чтобы не ловить конфликт/залипание
    await bot.delete_webhook(drop_pending_updates=True)
    print("🤖 Бот запущен")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
