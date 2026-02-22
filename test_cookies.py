# test_cookies.py
import requests
import cloudscraper
import sys
import time

# ───────────── ВСТАВЬ СЮДА СВОИ КУКИ ─────────────
# Пример: "uaid=xxxx; user_prefs=yyyy; fve=zzzz; ..."
COOKIES_RAW = "uaid=gKX-5qrhG1macFqHgGThJPhzng9jZACCjCWHV8LoaqXSxMwUJSsliyhfE_PsotyI5HCnggzdCB8f79yy-DC3AFOfPKVaBgA.; user_prefs=jHqzV1d5HFm3WV6bdPsjiBKX5rBjZACCjCWHV8LoaKXQYBclnbzSnBwdpdQ8XXcnJR2lAG-oiBGEwkXEMgAA; session-key-www=878649180-1402631681467-2a6d7348c8c66280553706173057dfc17fbf09bef7e193ebff7a8115|1763405910; fve=1755628457.0"
# (вставь сюда строку точно как в браузере, без слова 'Cookie:')
# ──────────────────────────────────────────────────

# (опционально) прокси, если хочешь тестировать через прокси
PROXY = "http://13230530-zone-custom-region-AT-sessid-LTqTDCOo-sessTime-15:OgtKfNbe@eu.proxys5.net:6200"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.etsy.com/",
    # Cookie будет добавлен в запросы ниже
}

TIMEOUT = 12

def build_session_with_cookies(cookie_value, use_cloudscraper=False, proxy=None):
    """Возвращает сессию requests или cloudscraper с заданными куки и опциональным прокси."""
    if use_cloudscraper:
        sess = cloudscraper.create_scraper()
    else:
        sess = requests.Session()
    sess.headers.update(HEADERS)
    # добавим cookie как заголовок (альтернативно можно парсить и set-cookie)
    sess.headers.update({"Cookie": cookie_value})
    if proxy:
        sess.proxies.update({"http": proxy, "https": proxy})
    return sess

def short_preview(text, n=600):
    return text[:n].replace("\n", " ").replace("\r", " ")

def test_with_session(sess):
    url = "https://www.etsy.com/"
    try:
        print("-> Запрос на", url)
        r = sess.get(url, timeout=TIMEOUT)
        print("HTTP status:", r.status_code)
        sc = r.headers.get("Set-Cookie")
        if sc:
            print("Set-Cookie header present (часть):", sc if len(sc) < 300 else sc[:300] + " ...")
        else:
            print("Set-Cookie header: None")

        # быстрый эвристический анализ содержимого страницы:
        body = r.text.lower()
        preview = short_preview(r.text, 800)
        print("\n-- Начало ответа (предпросмотр) --\n")
        print(preview)
        print("\n-- Конец предпросмотра --\n")

        # простые проверки: ищем фразы, которые обычно на гостевой странице
        guest_indicators = ["sign in", "sign in to", "log in", "create an account", "cart"]
        user_indicators = ["my account", "orders", "sign out", "your account", "favorites", "shop manager"]

        guest_score = sum(1 for s in guest_indicators if s in body)
        user_score = sum(1 for s in user_indicators if s in body)

        print("guest indicators found:", guest_score, " | user indicators found:", user_score)

        if user_score > guest_score:
            print("✅ Похоже, Etsy видит твои куки (контент похож на авторизованного/зарегистрированного пользователя).")
        elif guest_score > user_score:
            print("⚠️ Похоже, Etsy НЕ видит твои куки (контент выглядит как гостевой).")
        else:
            print("ℹ️ Невозможно однозначно определить — см. предпросмотр ответа выше.")
    except Exception as e:
        print("Ошибка при запросе:", repr(e))

def main():
    if not COOKIES_RAW or COOKIES_RAW.strip().startswith("uaid=XXXX"):
        print("Ошибка: вставь свои куки в переменную COOKIES_RAW в этом файле (см. комментарии).")
        sys.exit(1)

    print("=== Тест cookies к Etsy ===")
    print("Cookie (усечённо):", (COOKIES_RAW[:120] + "...") if len(COOKIES_RAW) > 120 else COOKIES_RAW)
    print()

    # Сначала попробуем через обычный requests
    print(">> Тест через requests.Session() (без Cloudscraper)")
    sess = build_session_with_cookies(COOKIES_RAW, use_cloudscraper=False, proxy=PROXY)
    test_with_session(sess)
    print("\n---\n")

    # Затем попробуем через cloudscraper (иногда Cloudflare требует выполнения JS)
    print(">> Тест через cloudscraper (имитация браузера + обход Cloudflare)")
    sess2 = build_session_with_cookies(COOKIES_RAW, use_cloudscraper=True, proxy=PROXY)
    test_with_session(sess2)
    print("\n=== Тест завершён ===")

if __name__ == "__main__":
    main()
