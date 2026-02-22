import sys
import json

# === 🔍 Проверяем, что нужные библиотеки установлены ===
required_modules = ["aiogram", "email_validator", "dns", "unidecode"]
missing = []

for module in required_modules:
    try:
        __import__(module)
    except ImportError:
        missing.append(module)

if missing:
    print("❌ Отсутствуют обязательные модули:")
    for m in missing:
        print(f"   - {m}")
    print("\n⚙️ Установи их вручную командой:")
    print(f"python -m pip install {' '.join(missing)}\n")
    sys.exit(1)

# === Импорты ===
import os
import re
import asyncio
import socket
import smtplib
import time
from pathlib import Path
from unidecode import unidecode

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.types import FSInputFile, InlineKeyboardMarkup, InlineKeyboardButton
from email_validator import validate_email, EmailNotValidError

import dns.resolver


# ===============================
#            CONFIG
# ===============================

BOT_TOKEN = "8172373498:AAFzPrpFBWPt4CFePpYUaErFryB3lL1gtG8"

ALLOWED_USERS = {
    1652070027, 1120278102,7989784778,7561915100,8025543734,907222142,8312320440,8461541179,992347012
}

# SMTP tuning
SMTP_TIMEOUT = 8          # секунд
SMTP_TRIES_PER_MX = 1     # попыток на каждый MX
MX_LIMIT = 4              # сколько MX пробовать
CONCURRENCY = 12          # параллельных SMTP проверок
SLEEP_BETWEEN_CHECKS = 0.05

PROGRESS_EDIT_EVERY_SEC = 2.0  # как часто редактировать прогресс-сообщение

socket.setdefaulttimeout(SMTP_TIMEOUT)

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# Чтобы один юзер не мог сломать выдачу двумя файлами подряд (и чтобы файлы не перетирались)
USER_LOCKS: dict[int, asyncio.Lock] = {}

# === STOP control per user ===
USER_STOP_EVENTS: dict[int, asyncio.Event] = {}


def get_user_stop_event(user_id: int) -> asyncio.Event:
    ev = USER_STOP_EVENTS.get(user_id)
    if ev is None:
        ev = asyncio.Event()
        USER_STOP_EVENTS[user_id] = ev
    return ev


def get_user_lock(user_id: int) -> asyncio.Lock:
    lock = USER_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        USER_LOCKS[user_id] = lock
    return lock


def stop_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⛔️ Стоп", callback_data="stop")]
    ])


# ===============================
#        EMAIL HELPERS
# ===============================

def is_syntax_valid(email: str) -> bool:
    try:
        validate_email(email, check_deliverability=False)
        return True
    except EmailNotValidError:
        return False


def get_mx_hosts(domain: str, limit: int = MX_LIMIT) -> list[str]:
    """
    Возвращает список MX хостов (по приоритету).
    Если MX нет — пробуем A/AAAA самого домена.
    """
    try:
        answers = dns.resolver.resolve(domain, "MX")
        mx_sorted = sorted(
            [(r.preference, str(r.exchange).rstrip(".")) for r in answers],
            key=lambda x: x[0]
        )
        hosts = [h for _, h in mx_sorted][:limit]
        if hosts:
            return hosts
    except Exception:
        pass

    return [domain]


def smtp_rcpt_check_blocking(email: str) -> str:
    """
    Блокирующая SMTP проверка.
    Возвращает: 'deliverable' | 'undeliverable' | 'unknown'
    """
    try:
        domain = email.split("@", 1)[1].lower().strip()
        mx_hosts = get_mx_hosts(domain, limit=MX_LIMIT)

        mail_from = "check@localhost"

        for mx in mx_hosts:
            for _ in range(SMTP_TRIES_PER_MX):
                server = None
                try:
                    server = smtplib.SMTP(host=mx, port=25, timeout=SMTP_TIMEOUT)
                    server.set_debuglevel(0)
                    server.ehlo_or_helo_if_needed()

                    server.mail(mail_from)
                    code, _ = server.rcpt(email)

                    if code in (250, 251):
                        return "deliverable"

                    if code in (550, 551, 552, 553, 554):
                        return "undeliverable"

                    if code in (450, 451, 452):
                        return "unknown"

                    return "unknown"

                except (smtplib.SMTPServerDisconnected,
                        smtplib.SMTPConnectError,
                        smtplib.SMTPHeloError,
                        smtplib.SMTPDataError,
                        smtplib.SMTPResponseException,
                        TimeoutError,
                        OSError):
                    continue
                finally:
                    try:
                        if server:
                            server.quit()
                    except Exception:
                        pass

        return "unknown"
    except Exception:
        return "unknown"


async def smtp_rcpt_check(email: str) -> str:
    return await asyncio.to_thread(smtp_rcpt_check_blocking, email)


# ===============================
#   НОРМАЛИЗАЦИЯ seller -> email
# ===============================

def normalize_shop_to_local_email(seller: str) -> str | None:
    if not seller:
        return None
    s = seller.strip().lower()
    s = unidecode(s)
    s = s.replace("&", "and")
    s = re.sub(r"[^a-z0-9]+", ".", s)
    s = re.sub(r"\.{2,}", ".", s).strip(".")
    s = s[:64]
    return f"{s}@gmail.com" if s else None


# ===============================
#   SMART VALIDATION (PARALLEL)
# ===============================

async def validate_pairs_smart(
    pairs: list[tuple[str, str]],
    msg: types.Message,
    announce_matches: bool = False
):
    total = len(pairs)
    sem = asyncio.Semaphore(CONCURRENCY)

    stop_event = get_user_stop_event(msg.from_user.id)

    results = {"deliverable": [], "unknown": [], "undeliverable": []}
    checked = 0

    lock = asyncio.Lock()

    progress_message = await msg.answer(
        f"🔎 Проверено 0/{total}...\n"
        f"✅ deliverable: 0\n"
        f"❓ unknown: 0\n"
        f"❌ undeliverable: 0",
        reply_markup=stop_kb()
    )

    last_edit = 0.0

    async def safe_edit_progress(force: bool = False):
        nonlocal last_edit
        now = time.monotonic()
        if (not force) and (now - last_edit < PROGRESS_EDIT_EVERY_SEC):
            return
        last_edit = now
        try:
            async with lock:
                text = (
                    f"🔎 Проверено {checked}/{total}...\n"
                    f"✅ deliverable: {len(results['deliverable'])}\n"
                    f"❓ unknown: {len(results['unknown'])}\n"
                    f"❌ undeliverable: {len(results['undeliverable'])}"
                )
            await progress_message.edit_text(text, reply_markup=stop_kb())
        except Exception:
            pass

    async def worker(email: str, link: str):
        nonlocal checked

        if stop_event.is_set():
            return

        if not is_syntax_valid(email):
            async with lock:
                checked += 1
                results["undeliverable"].append((email, link))
            await safe_edit_progress()
            return

        async with sem:
            status = await smtp_rcpt_check(email)

        async with lock:
            checked += 1
            results[status].append((email, link))

        if announce_matches and status == "deliverable":
            try:
                await msg.answer(f"✅ Найден deliverable: {email} | {link}")
            except Exception:
                pass

        await safe_edit_progress()
        await asyncio.sleep(SLEEP_BETWEEN_CHECKS)

    tasks = [asyncio.create_task(worker(e, l)) for e, l in pairs]

    # Ждём задачи, но если пришёл /stop или кнопка — отменяем оставшиеся
    pending = set(tasks)
    while pending:
        done, pending = await asyncio.wait(pending, timeout=0.3, return_when=asyncio.FIRST_COMPLETED)
        if stop_event.is_set():
            for t in pending:
                t.cancel()
            break

    await asyncio.gather(*tasks, return_exceptions=True)

    if stop_event.is_set():
        results["_stopped"] = True

    await safe_edit_progress(force=True)
    return results


# ===============================
#        JSON: собрать валидные объявления
# ===============================

async def filter_valid_ads_from_json(json_obj: dict, msg: types.Message) -> dict:
    items: list[tuple[str, dict]] = []
    keys = sorted(json_obj.keys(), key=lambda x: int(x) if str(x).isdigit() else str(x))

    for key in keys:
        item = json_obj.get(key) or {}
        if not isinstance(item, dict):
            continue

        seller = item.get("seller") or item.get("seller_name")
        if not seller:
            continue

        email = normalize_shop_to_local_email(seller)
        if not email:
            continue

        items.append((email, item))

    if not items:
        return {}

    await msg.answer(f"📦 JSON: собрано {len(items)} кандидатов. Умно проверяю SMTP...")

    pairs = []
    for email, item in items:
        link = (item.get("adLink") or item.get("link") or item.get("url") or "").strip()
        pairs.append((email, link))

    smart = await validate_pairs_smart(pairs, msg, announce_matches=False)
    deliverable_set = set(smart["deliverable"])

    result = {}
    new_index = 0
    for email, item in items:
        link = (item.get("adLink") or item.get("link") or item.get("url") or "").strip()
        if (email, link) not in deliverable_set:
            continue

        obj = dict(item)
        obj["email"] = email
        result[str(new_index)] = obj
        new_index += 1

    return result


def build_txt_summary(valid_json: dict) -> str:
    lines = []
    for k in sorted(valid_json.keys(), key=lambda x: int(x) if str(x).isdigit() else str(x)):
        item = valid_json[k] or {}
        ad = (item.get("adLink") or "").strip()
        seller = (item.get("seller") or item.get("seller_name") or "").strip()
        price = str(item.get("price") or "").strip()
        email = (item.get("email") or "").strip()
        lines.append(f"{ad} | {seller} | {price} | {email}".strip())
    return "\n".join(lines) + ("\n" if lines else "")


def build_emails_only_txt_from_valid_json(valid_json: dict) -> str:
    # Просто список deliverable email сверху вниз (уникальные, в порядке появления)
    seen = set()
    emails = []
    for k in sorted(valid_json.keys(), key=lambda x: int(x) if str(x).isdigit() else str(x)):
        item = valid_json[k] or {}
        e = (item.get("email") or "").strip()
        if not e:
            continue
        if e in seen:
            continue
        seen.add(e)
        emails.append(e)
    return "\n".join(emails) + ("\n" if emails else "")


def build_emails_only_txt_from_pairs(pairs: list[tuple[str, str]]) -> str:
    # pairs: [(email, link), ...] -> просто список email (уникальные, по порядку)
    seen = set()
    emails = []
    for e, _ in pairs:
        e = (e or "").strip()
        if not e:
            continue
        if e in seen:
            continue
        seen.add(e)
        emails.append(e)
    return "\n".join(emails) + ("\n" if emails else "")


# ===============================
#            HANDLERS
# ===============================

@dp.message(Command("start"))
async def start(msg: types.Message):
    if msg.from_user.id not in ALLOWED_USERS:
        await msg.reply("🚫 У тебя нет доступа к этому боту.")
        return

    await msg.reply(
        "👋 Привет! Отправь файл:\n\n"
        "• JSON (.txt/.json) в формате: {\"0\": {...}, \"1\": {...}}\n"
        "• или TXT вида: `URL | shop name`.\n\n"
        "В TXT режиме: при deliverable адресе — сразу напишу `email | URL`."
    )


@dp.message(Command("stop"))
async def stop_cmd(msg: types.Message):
    if msg.from_user.id not in ALLOWED_USERS:
        await msg.reply("🚫 У тебя нет доступа к этому боту.")
        return

    get_user_stop_event(msg.from_user.id).set()
    await msg.reply("⛔️ Стоп получен. Останавливаю текущую обработку и сформирую промежуточный результат.")


@dp.callback_query(F.data == "stop")
async def stop_button(cb: types.CallbackQuery):
    if cb.from_user.id not in ALLOWED_USERS:
        try:
            await cb.answer("🚫 Нет доступа.", show_alert=True)
        except Exception:
            pass
        return

    get_user_stop_event(cb.from_user.id).set()
    try:
        await cb.answer("⛔️ Останавливаю...", show_alert=False)
    except Exception:
        pass


@dp.message(F.document)
async def handle_file(msg: types.Message):
    if msg.from_user.id not in ALLOWED_USERS:
        await msg.reply("🚫 У тебя нет доступа к этому боту.")
        return

    # Лочим обработку по юзеру, чтобы 2 файла подряд не ломали выдачу
    user_lock = get_user_lock(msg.from_user.id)
    async with user_lock:
        # Сбрасываем stop-флаг при новом файле
        get_user_stop_event(msg.from_user.id).clear()

        doc = msg.document
        filename = os.path.basename(doc.file_name)

        os.makedirs("downloads", exist_ok=True)
        file = await bot.get_file(doc.file_id)
        path = os.path.join("downloads", f"{msg.chat.id}_{msg.message_id}_{filename}")

        await bot.download_file(file.file_path, destination=Path(path))

        # Уникальные имена результатов под каждое сообщение
        def uniq(prefix: str, ext: str) -> str:
            return f"{prefix}_{msg.chat.id}_{msg.message_id}.{ext}"

        # ============================
        # 1) JSON-режим
        # ============================
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                json_data = json.load(f)

            if isinstance(json_data, dict):
                await msg.reply("📦 Файл определён как JSON. Фильтрую deliverable объявления...")

                valid_json = await filter_valid_ads_from_json(json_data, msg)

                if not valid_json:
                    await msg.reply("❌ Не найдено deliverable объявлений (часть может быть unknown из-за антиспама).")
                    return

                out_json_path = uniq("valid_ads_only", "json")
                out_txt_path = uniq("valid_ads_only", "txt")
                out_emails_path = uniq("valid_emails_only", "txt")

                with open(out_json_path, "w", encoding="utf-8") as f:
                    json.dump(valid_json, f, ensure_ascii=False, indent=2)

                with open(out_txt_path, "w", encoding="utf-8") as f:
                    f.write(build_txt_summary(valid_json))

                with open(out_emails_path, "w", encoding="utf-8") as f:
                    f.write(build_emails_only_txt_from_valid_json(valid_json))

                try:
                    await msg.reply_document(
                        FSInputFile(out_json_path),
                        caption=f"✅ JSON готов. Deliverable: {len(valid_json)}"
                    )
                    await msg.reply_document(
                        FSInputFile(out_txt_path),
                        caption="✅ TXT (adLink | seller | price | email)"
                    )
                    await msg.reply_document(
                        FSInputFile(out_emails_path),
                        caption="✅ TXT только валидные email (список)"
                    )
                except Exception as e:
                    await msg.reply(f"⚠️ Не смог отправить файлы (ошибка Telegram/сети): {e}")
                finally:
                    for p in (out_json_path, out_txt_path, out_emails_path):
                        try:
                            if os.path.exists(p):
                                os.remove(p)
                        except Exception:
                            pass

                return

        except Exception:
            pass

        # ============================
        # 2) TXT-режим
        # ============================
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = [l.strip() for l in f if l.strip()]
        except Exception:
            await msg.reply("⚠️ Не смог прочитать файл.")
            return

        if not any("|" in l for l in lines):
            await msg.reply("⚠️ Файл не похож ни на JSON, ни на формат `URL | shop`.")
            return

        pairs = []
        for line in lines:
            parts = line.split("|", 1)
            if len(parts) != 2:
                continue
            url = parts[0].strip()
            shop = parts[1].strip()

            email = normalize_shop_to_local_email(shop)
            if not email:
                continue

            pairs.append((email, url))

        if not pairs:
            await msg.reply("⚠️ Не удалось собрать пары email/ссылка из TXT.")
            return

        await msg.reply(f"🔎 Найдено {len(pairs)} адресов из TXT. Умно проверяю SMTP...")

        smart = await validate_pairs_smart(pairs, msg, announce_matches=True)

        if not smart["deliverable"] and not smart["unknown"] and not smart["undeliverable"]:
            await msg.reply("❌ Вообще ничего не прошло (ни deliverable, ни unknown).")
            return

        out_del = uniq("deliverable_emails_links", "txt")
        out_unk = uniq("unknown_emails_links", "txt")
        out_bad = uniq("undeliverable_emails_links", "txt")
        out_emails = uniq("valid_emails_only", "txt")

        def dump(path_out: str, data: list[tuple[str, str]]):
            with open(path_out, "w", encoding="utf-8") as f2:
                for email, link in data:
                    f2.write(f"{email} | {link}\n")

        dump(out_del, smart["deliverable"])
        dump(out_unk, smart["unknown"])
        dump(out_bad, smart["undeliverable"])

        # файл только с валидными (deliverable) почтами - список сверху вниз
        with open(out_emails, "w", encoding="utf-8") as f:
            f.write(build_emails_only_txt_from_pairs(smart["deliverable"]))

        try:
            if smart["deliverable"]:
                await msg.reply_document(FSInputFile(out_del), caption=f"✅ Deliverable: {len(smart['deliverable'])}")
                await msg.reply_document(FSInputFile(out_emails), caption="✅ TXT только валидные email (список)")
            else:
                await msg.reply("✅ Deliverable: 0 (скорее всего антиспам режет RCPT).")

            if smart["unknown"]:
                await msg.reply_document(FSInputFile(out_unk), caption=f"❓ Unknown (антиспам/greylist): {len(smart['unknown'])}")

            if smart["undeliverable"]:
                await msg.reply_document(FSInputFile(out_bad), caption=f"❌ Undeliverable/Invalid: {len(smart['undeliverable'])}")

        except Exception as e:
            await msg.reply(f"⚠️ Не смог отправить файлы (ошибка Telegram/сети): {e}")

        finally:
            for p in (out_del, out_unk, out_bad, out_emails):
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass

        # чистим входной файл
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass


# === 🚀 Entry ===
async def main():
    print("🤖 Бот запущен и готов к работе...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
