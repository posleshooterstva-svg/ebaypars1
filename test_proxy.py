# test_proxy.py
import requests
import cloudscraper
import sys

# ВСТАВЬ СЮДА ТВОЮ СТРОКУ (host:port:username:password)
PROXY_RAW = "eu.proxys5.net:6200:13230530-zone-custom-region-DE-sessid-SzO8k42e-sessTime-15:OgtKfNbe"

def make_proxy_url(raw):
    # ожидаем формат host:port:user:pass
    parts = raw.split(":")
    if len(parts) < 4:
        raise ValueError("Неправильный формат прокси. Ожидается host:port:user:pass")
    host = parts[0]
    port = parts[1]
    # username может содержать двоеточия, собираем все средние части кроме последней как user
    user = ":".join(parts[2:-1])
    password = parts[-1]
    return f"http://{user}:{password}@{host}:{port}"

def test_basic(proxy_url):
    print("→ Прокси URL:", proxy_url)
    try:
        proxies = {"http": proxy_url, "https": proxy_url}
        r = requests.get("https://httpbin.org/ip", proxies=proxies, timeout=10)
        r.raise_for_status()
        print("✅ httpbin IP:", r.json())
    except Exception as e:
        print("❌ Ошибка при запросе httpbin:", e)

def test_etsy(proxy_url):
    try:
        scraper = cloudscraper.create_scraper()
        scraper.proxies.update({"http": proxy_url, "https": proxy_url})
        scraper.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
        })
        r = scraper.get("https://www.etsy.com/", timeout=15)
        print("→ Ответ Etsy status:", r.status_code)
        if r.status_code == 200:
            print("✅ Доступ к Etsy есть через прокси")
        elif r.status_code == 403:
            print("⚠️ Etsy вернул 403 — прокси палится")
        else:
            print("ℹ️ Другой ответ от Etsy, начало страницы:")
            print(r.text[:400])
    except Exception as e:
        print("❌ Ошибка при обращении к Etsy:", e)

if __name__ == "__main__":
    try:
        proxy_url = make_proxy_url(PROXY_RAW)
    except Exception as exc:
        print("Ошибка формирования прокси:", exc)
        sys.exit(1)

    test_basic(proxy_url)
    test_etsy(proxy_url)
