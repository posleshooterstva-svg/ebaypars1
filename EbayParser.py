import asyncio
import base64
import json
import logging
import html
import os
import re
import socket
import smtplib
import sys
import time
import urllib.request
import glob
import secrets
import string
from collections import OrderedDict
from datetime import datetime
from urllib.parse import quote_plus, urlencode, urlsplit

import aiofiles
from curl_cffi import CurlMime
from curl_cffi.requests import AsyncSession
from dotenv import load_dotenv

from parser_conf import categories


load_dotenv()

os.makedirs("logs/parser_logs", exist_ok=True)
os.makedirs("logs/send_logs", exist_ok=True)
os.makedirs("db", exist_ok=True)

logger = logging.getLogger("EbayParser")
logger.setLevel(logging.INFO)

formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
log_filename = f"logs/parser_logs/parser_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

file_handler = logging.FileHandler(log_filename, encoding="utf-8")
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(formatter)

console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
console_handler.setFormatter(formatter)

logger.handlers.clear()
logger.addHandler(file_handler)
logger.addHandler(console_handler)

logging = logger


class StopParsing(Exception):
    pass


class EbayParser:
    COUNTRY_CODES = {
        "US": 1,
        "GB": 3,
        "UK": 3,
        "AU": 15,
        "AT": 16,
        "BE": 23,
        "CA": 2,
        "FR": 71,
        "DE": 77,
        "IT": 101,
        "NL": 146,
        "ES": 186,
        "CH": 193,
        "PL": 162,
        "IE": 205,
        "SE": 210,
        "DK": 57,
        "FI": 73,
        "PT": 164,
        "CZ": 56,
        "HU": 98,
        "RO": 176,
        "GR": 81,
    }

    COUNTRY_DOMAINS = {
        "IT": "www.ebay.it",
        "DE": "www.ebay.de",
        "ES": "www.ebay.es",
        "US": "www.ebay.com",
        "GB": "www.ebay.co.uk",
        "FR": "www.ebay.fr",
        "WORLD": "www.ebay.com",
    }

    @staticmethod
    def _normalize_proxy(raw_proxy):
        proxy = (raw_proxy or "").strip()
        if not proxy:
            return ""

        # Ignore common placeholder values to avoid libcurl proxy parse errors.
        lowered = proxy.lower()
        if any(marker in lowered for marker in ("login:password", "ip:port", "example.com:port")):
            logging.warning("Proxy looks like a placeholder and will be ignored: %s", proxy)
            return ""

        try:
            parsed = urlsplit(proxy)
        except Exception:
            logging.warning("Proxy has invalid URL syntax and will be ignored: %s", proxy)
            return ""

        if parsed.scheme not in {"http", "https", "socks5", "socks5h"}:
            logging.warning("Unsupported proxy scheme '%s'; proxy disabled", parsed.scheme or "")
            return ""

        try:
            port = parsed.port
        except ValueError:
            logging.warning("Proxy port is invalid; proxy disabled: %s", proxy)
            return ""

        if port is None:
            logging.warning("Proxy URL has no port; proxy disabled: %s", proxy)
            return ""

        if not (0 <= port <= 65535):
            logging.warning("Proxy port is out of range; proxy disabled: %s", proxy)
            return ""

        return proxy

    def __init__(
        self,
        max_views=5,
        max_items_sold=5,
        max_active_listings=-1,
        max_feedbacks=-1,
        max_concurrent_requests=5,
        country="IT",
        fresh_only=False,
    ):
        self.session = AsyncSession(impersonate="safari_ios")
        self.semaphore = asyncio.Semaphore(max_concurrent_requests)

        self.country = country.upper()
        if self.country not in self.COUNTRY_DOMAINS:
            self.country = "IT"
        self.country_salic = self.COUNTRY_CODES.get(self.country, 101)
        self.country_domain = self.COUNTRY_DOMAINS.get(self.country, "www.ebay.com")
        self.marketplace_country = self.country if self.country != "WORLD" else "US"
        self.accept_language = f"en-{self.marketplace_country}"

        self.headers = {
            "host": "apisd.ebay.com",
            "user-agent": "eBayiPhone/6.238.0",
            "connection": "keep-alive",
            "authorization": os.getenv("EBAY_AUTH_BEARER", "").strip() or "Bearer v^1.1#paste_actual_token_here",
            "accept-language": self.accept_language,
            "accept": "application/json;presentity=inline",
            "content-type": "application/json",
            "X-EBAY-C-MARKETPLACE-ID": f"EBAY-{self.marketplace_country}",
            "accept-encoding": "gzip, deflate, br",
        }

        self.exclude_keys = {
            "RTM",
            "IMAGE_PREFETCH_MODEL",
            "SEARCH_STATUS_MODEL_V2",
            "FAB_MODEL",
            "footer_notes_list",
        }

        self.proxy = self._normalize_proxy(os.getenv("MAIN_PROXY") or os.getenv("PROXY") or "")
        self.database_file = "db/sellers_db.txt"
        self.fresh_only = bool(fresh_only)
        # Always parse with sort "Time: Newly Listed"
        self.sop_code = "10"

        self.telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.telegram_enabled = bool(self.telegram_bot_token and self.telegram_chat_id)
        self._telegram_send_lock = asyncio.Lock()
        self._telegram_next_allowed_ts = 0.0

        self.max_views = max_views
        self.max_items_sold = max_items_sold
        self.max_active_listings = max_active_listings
        self.max_feedbacks = max_feedbacks

        self.current_count = 0
        self.target_count = 0
        self.stop_requested = False
        self.progress_callback = None
        self._count_lock = asyncio.Lock()

        self.found_sellers = set()
        self.checked_sellers = set()
        self.results_list = []

        self.sellers_db_cache = None
        self._db_load_lock = asyncio.Lock()

        self.seller_info_cache = OrderedDict()
        self.cache_max_size = 1000
        self.seller_feedback_cache = OrderedDict()

    def request_stop(self):
        self.stop_requested = True

    async def parse_item(self, data, category=None):
        items_first = {k: v for k, v in data.get("modules", {}).items() if k not in self.exclude_keys}

        items_second = {}
        deferred_modules = data.get("deferred_modules") or []
        if deferred_modules:
            items_second = {
                k: v
                for k, v in deferred_modules[0].items()
                if not k.startswith(("bos_", "SEARCH"))
            }

        all_keys = set(items_first.keys()) | set(items_second.keys())

        results = []
        for key in all_keys:
            item_data = items_first.get(key) or items_second.get(key)
            if not item_data or "action" not in item_data:
                continue

            params = item_data["action"].get("params", {})
            item_id = params.get("listingId")
            item_hash = params.get("hash")
            if not item_id or not item_hash:
                continue

            search = item_data.get("__search", {})
            seller_spans = (search.get("sellerInfo", {}).get("text", {}).get("textSpans", []) or [])
            seller_text = " ".join((x.get("text", "") or "") for x in seller_spans).strip()

            username = ""
            reviews = -1
            # Primary source: same seller string where seller is shown, number in brackets right after it.
            try:
                first_span_text = (seller_spans[0].get("text", "") or "").strip() if seller_spans else ""
                m_primary = re.search(r"^\s*([^\s(]+)\s*\((\d{1,7})\)\s*$", first_span_text)
                if not m_primary:
                    m_primary = re.search(r"^\s*([^\s(]+)\s*\((\d{1,7})\)", seller_text)
                if m_primary:
                    username = m_primary.group(1).strip()
                    reviews = int(m_primary.group(2))
                else:
                    username = (first_span_text or seller_text.split(" ")[0]).strip()
            except Exception:
                username = ""

            # Fallback: SECONDARY span value like "(228)" from seller card.
            if reviews < 0:
                for span in seller_spans:
                    span_text = (span.get("text", "") or "").strip()
                    m_span = re.search(r"\((\d{1,7})\)", span_text)
                    if m_span:
                        reviews = int(m_span.group(1))
                        break

            if reviews < 0:
                try:
                    m_text = re.search(r"\((\d{1,7})\)", seller_text)
                    if m_text:
                        reviews = int(m_text.group(1))
                except Exception:
                    reviews = -1

            if reviews < 0:
                try:
                    raw_blob = json.dumps(item_data, ensure_ascii=False)
                    m_html = re.search(r"ux-textspans--SECONDARY[^\\n\\r]{0,120}\\((\\d{1,7})\\)", raw_blob, re.IGNORECASE)
                    if m_html:
                        reviews = int(m_html.group(1))
                except Exception:
                    reviews = -1

            if not username:
                continue
            if reviews < 0:
                reviews = 0
            views = 0
            try:
                raw_blob = json.dumps(item_data, ensure_ascii=False)
                m = re.search(r'(\d{1,7})\s*(?:views|view|visualizzazioni|aufrufe|vistas)', raw_blob, re.IGNORECASE)
                if m:
                    views = int(m.group(1))
            except Exception:
                views = 0

            title = item_data.get("title", {}).get("textSpans", [{}])[0].get("text", "")
            price = item_data.get("displayPrice", {}).get("value", {}).get("value")
            if not title or price is None:
                continue

            results.append(
                {
                    "item_id": item_id,
                    "item_hash": item_hash,
                    "title": title,
                    "price": price,
                    "seller": username,
                    "reviews": reviews,
                    "views": views,
                    "item_url": f"https://{self.country_domain}/itm/{item_id}?hash={item_hash}",
                    "location": search.get("itemLocation", {}).get("text", ""),
                    "category": category,
                }
            )

        return results

    async def parse_seller_info(self, username):
        if username in self.seller_info_cache:
            self.seller_info_cache.move_to_end(username)
            return self.seller_info_cache[username]

        async with self.semaphore:
            url = (
                "https://apisd.ebay.com/experience/storefront/v1/store_results"
                f"?username={username}&_odt=true&_tab=shop"
                "&supportedUxComponents=ABOUT_DESCRIPTION_V3,ABOUT_STORE_POLICIES,BUSINESS_DETAILS_V2,CHARITY_V2,"
                "FEEDBACK_DETAILED_SELLER_RATING_SUMMARY,FEEDBACK_OVERALL_RATING_SUMMARY,FEEDBACK_DETAIL_LIST_V2,"
                "PRESENCE_INFORMATION,TOP_RATED_SELLER_V2,SELLER_ALL_OFFERS,SEARCH_ALL_OFFERS,SELLER_SINGLE_OFFER,"
                "SEARCH_SINGLE_OFFER,PRESENCE_INFORMATION_V4"
            )
            response = await self.session.get(url, headers=self.headers, proxy=self.proxy)

        if response.status_code != 200:
            return None

        result = response.json()
        self.seller_info_cache[username] = result
        if len(self.seller_info_cache) > self.cache_max_size:
            self.seller_info_cache.popitem(last=False)
        return result

    async def send_to_telegram(self, item):
        if not self.telegram_enabled:
            return

        text = (
            "New listing found\n"
            f"Seller: {item['seller']}\n"
            f"Reviews: {item['reviews']}\n"
            f"Items sold: {item['seller_data']['items_sold']}\n"
            f"Followers: {item['seller_data']['followers']}\n"
            f"Price: {item['price']}\n"
            f"Location: {item.get('location', 'n/a')}\n"
            f"Category: {item.get('category', 'n/a')}\n"
            f"Title: {item['title']}\n"
            f"URL: {item['item_url']}"
        )

        url = (
            f"https://api.telegram.org/bot{self.telegram_bot_token}/sendMessage"
            f"?chat_id={self.telegram_chat_id}&text={quote_plus(text)}"
            "&disable_web_page_preview=true"
        )

        async with self._telegram_send_lock:
            wait_seconds = self._telegram_next_allowed_ts - time.time()
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)

            try:
                async with self.semaphore:
                    response = await self.session.get(url, proxy=self.proxy)

                payload = {}
                try:
                    payload = response.json()
                except Exception:
                    payload = {}

                if response.status_code == 200 and payload.get("ok") is True:
                    return

                retry_after = int((payload.get("parameters") or {}).get("retry_after", 0) or 0) if isinstance(payload, dict) else 0
                if retry_after > 0:
                    self._telegram_next_allowed_ts = time.time() + retry_after
                    await asyncio.sleep(retry_after)
                    async with self.semaphore:
                        retry_resp = await self.session.get(url, proxy=self.proxy)
                    if retry_resp.status_code != 200:
                        logging.warning("Telegram send failed after retry: %s", retry_resp.text[:300])
                    return

                logging.warning("Telegram send failed: %s", response.text[:300])
            except Exception as exc:
                logging.warning("Telegram send error: %s", exc)

    @staticmethod
    def _parse_number_with_suffix(text):
        text = (text or "0").strip().upper()
        try:
            if "K" in text:
                return int(float(text.replace("K", "")) * 1000)
            if "M" in text:
                return int(float(text.replace("M", "")) * 1000000)
            return int(text)
        except Exception:
            return 0

    def extract_seller_data(self, seller_info_json):
        try:
            modules = seller_info_json.get("modules", {})
            presence = modules.get("PRESENCE_INFORMATION_MODULE", {})

            sold_text = presence.get("soldDescription", {}).get("textSpans", [{}])[0].get("text", "0")
            followers_text = presence.get("followerDescription", {}).get("textSpans", [{}])[0].get("text", "0")

            # Try to estimate seller active listings from storefront payload.
            serialized = json.dumps(seller_info_json, ensure_ascii=False)
            count_matches = re.findall(r'"(?:totalOffers|totalItems|totalListings|resultCount|totalCount)"\s*:\s*(\d+)', serialized)
            active_listings = max([int(x) for x in count_matches], default=-1)
            feedback_matches = re.findall(r'"(?:feedbackCount|totalFeedback|totalFeedbackCount|feedback_count)"\s*:\s*(\d+)', serialized)
            feedback_count = max([int(x) for x in feedback_matches], default=-1)
            if feedback_count < 0:
                m_fb = re.search(r'feedback[^0-9]{0,30}\((\d+)\)', serialized, re.IGNORECASE)
                if m_fb:
                    feedback_count = int(m_fb.group(1))

            return {
                "items_sold": self._parse_number_with_suffix(sold_text),
                "followers": self._parse_number_with_suffix(followers_text),
                "active_listings": active_listings,
                "feedback_count": feedback_count,
            }
        except Exception as exc:
            logging.warning("Seller data parse error: %s", exc)
            return {"items_sold": 0, "followers": 0, "active_listings": -1, "feedback_count": -1}

    @staticmethod
    def _normalize_count_digits(raw):
        cleaned = re.sub(r"[^\d]", "", str(raw or ""))
        return int(cleaned) if cleaned.isdigit() else -1

    async def fetch_seller_feedback_count(self, username):
        if username in self.seller_feedback_cache:
            self.seller_feedback_cache.move_to_end(username)
            return self.seller_feedback_cache[username]

        url = f"https://{self.country_domain}/fdbk/feedback_profile/{quote_plus(username)}"
        headers = {"user-agent": "Mozilla/5.0", "accept-language": self.accept_language}
        count = -1
        try:
            async with self.semaphore:
                r = await self.session.get(url, headers=headers, proxy=self.proxy)
            if r.status_code == 200:
                body = r.text or ""
                patterns = [
                    r"Feedback\s+sul\s+venditore\s*\(([\d\.,\s]+)\)",
                    r"Feedback\s+as\s+a\s+seller\s*\(([\d\.,\s]+)\)",
                    r"Bewertungen\s+als\s+Verk[aä]ufer\s*\(([\d\.,\s]+)\)",
                    r"Valoraciones\s+como\s+vendedor\s*\(([\d\.,\s]+)\)",
                    r"feedback_profile[^\\n]{0,120}\(([\d\.,\s]+)\)",
                ]
                for p in patterns:
                    m = re.search(p, body, flags=re.IGNORECASE)
                    if m:
                        count = self._normalize_count_digits(m.group(1))
                        if count >= 0:
                            break
        except Exception:
            count = -1

        self.seller_feedback_cache[username] = count
        if len(self.seller_feedback_cache) > self.cache_max_size:
            self.seller_feedback_cache.popitem(last=False)
        return count

    async def _load_sellers_database(self):
        if self.sellers_db_cache is not None:
            return

        async with self._db_load_lock:
            if self.sellers_db_cache is not None:
                return

            try:
                async with aiofiles.open(self.database_file, encoding="utf-8") as f:
                    self.sellers_db_cache = set(line.strip() for line in (await f.read()).splitlines() if line.strip())
                logging.info("Loaded %s sellers from DB", len(self.sellers_db_cache))
            except FileNotFoundError:
                self.sellers_db_cache = set()
                logging.info("DB file not found, starting empty")

    async def _is_seller_in_database(self, username):
        if self.sellers_db_cache is None:
            await self._load_sellers_database()
        return username in self.sellers_db_cache

    async def parse_category_page(self, cat, page=1):
        if self.stop_requested:
            return None

        if self.country == "WORLD":
            location_filter = ""
        else:
            location_filter = f"&_salic={self.country_salic}&LH_LocatedIn=1"

        if isinstance(cat, str):
            url = (
                "https://apisd.ebay.com/experience/search/v1/search_results"
                f"?answersVersion=1&_pgn={page}&async=false&_sop={self.sop_code}&_nkw={cat}&mag=1&_vs=1{location_filter}"
                "&supportedUxComponentNames=ITEM_CARD,DENSE_ITEM_CARD,REWRITES_ITEMS,REWRITE_START,BASIC_MESSAGE,"
                "TWO_LINE_MESSAGE,BASIC_USER_MESSAGE,BASIC_SELLER_HEADER,PROMOTED_ITEM_CARD,PRESENCE_INFORMATION_V3,"
                "STATUS_BAR_V2,ICON_MESSAGE,TOGGLE_MESSAGE,STORE_INFORMATION,AD_PD_S2"
                "&config=SearchServiceDictionary.OsrExperienceEnabled%3Afalse"
                "&requestedPageLayoutsForMultiLayoutRegion=LIST_1_COLUMN,LARGE_1_COLUMN,GRID_2_COLUMN"
                "&enableDeferredModules=1"
            )
        else:
            url = (
                "https://apisd.ebay.com/experience/search/v1/search_results"
                f"?answersVersion=1&_pgn={page}&async=false&_sop={self.sop_code}&_vs=1&_sacat={cat}&_fsrp=1&_oaa=1{location_filter}"
                "&supportedUxComponentNames=ITEM_CARD,DENSE_ITEM_CARD,REWRITES_ITEMS,REWRITE_START,BASIC_MESSAGE,"
                "TWO_LINE_MESSAGE,BASIC_USER_MESSAGE,BASIC_SELLER_HEADER,PROMOTED_ITEM_CARD,PRESENCE_INFORMATION_V3,"
                "STATUS_BAR_V2,ICON_MESSAGE,TOGGLE_MESSAGE,STORE_INFORMATION,AD_PD_S2"
                "&config=SearchServiceDictionary.OsrExperienceEnabled%3Afalse"
                "&requestedPageLayoutsForMultiLayoutRegion=LIST_1_COLUMN,LARGE_1_COLUMN,GRID_2_COLUMN"
                "&enableDeferredModules=1"
            )

        async with self.semaphore:
            try:
                r = await self.session.get(url, headers=self.headers, proxy=self.proxy)
                if r.status_code != 200:
                    logging.warning("Search parse error for %s page %s: %s", cat, page, r.status_code)
                    return None
                data = r.json()
                return await self.parse_item(data, category=cat)
            except Exception as exc:
                logging.exception("Parse error for %s page %s: %s", cat, page, exc)
                return None

    async def process_single_item(self, item):
        if self.stop_requested or self.current_count >= self.target_count:
            raise StopParsing

        username = item["seller"]
        if not username:
            return

        if await self._is_seller_in_database(username):
            self.found_sellers.discard(username)
            return

        if username in self.checked_sellers:
            self.found_sellers.discard(username)
            return

        if item.get("views", 0) > self.max_views:
            self.checked_sellers.add(username)
            self.found_sellers.discard(username)
            return

        seller_info = await self.parse_seller_info(username)
        if not seller_info:
            self.checked_sellers.add(username)
            self.found_sellers.discard(username)
            return

        seller_data = self.extract_seller_data(seller_info)
        if seller_data["items_sold"] > self.max_items_sold:
            self.checked_sellers.add(username)
            self.found_sellers.discard(username)
            return
        if self.max_active_listings >= 0 and seller_data.get("active_listings", -1) >= 0:
            if seller_data["active_listings"] > self.max_active_listings:
                self.checked_sellers.add(username)
                self.found_sellers.discard(username)
                return
        feedback_count = int(seller_data.get("feedback_count", -1) or -1)
        if feedback_count < 0:
            # Fallback to search-card seller reviews parsed from listing text.
            try:
                feedback_count = int(item.get("reviews", -1) or -1)
            except Exception:
                feedback_count = -1
        if feedback_count < 0 and self.max_feedbacks >= 0:
            feedback_count = await self.fetch_seller_feedback_count(username)
        seller_data["feedback_count"] = feedback_count

        # Inclusive upper bound: keep sellers with feedback_count <= max_feedbacks.
        # Unknown feedback_count is rejected when limit is enabled.
        if self.max_feedbacks >= 0:
            if feedback_count < 0 or feedback_count > self.max_feedbacks:
                self.checked_sellers.add(username)
                self.found_sellers.discard(username)
                return

        self.checked_sellers.add(username)
        item["seller_data"] = seller_data
        # By default, do not spam chat with every parsed item.
        send_item_messages = os.getenv("TELEGRAM_SEND_ITEM_MESSAGES", "0").strip().lower() in {"1", "true", "yes", "on"}
        async with self._count_lock:
            if self.stop_requested or self.current_count >= self.target_count:
                raise StopParsing
            self.results_list.append(item)
            self.current_count += 1
            current_count = self.current_count
        if self.sellers_db_cache is not None:
            self.sellers_db_cache.add(username)
        await add_seller_to_database(username, self.database_file)

        if send_item_messages:
            await self.send_to_telegram(item)

        logging.info("New target seller: %s | %s", username, item["item_url"])
        if self.progress_callback is not None:
            try:
                await self.progress_callback(current_count, self.target_count)
            except Exception as exc:
                logging.warning("Progress callback error: %s", exc)

        if current_count >= self.target_count:
            raise StopParsing

    async def process_items(self, items):
        tasks = []
        remaining_slots = max(0, self.target_count - self.current_count)
        for item in items:
            if self.stop_requested or self.current_count >= self.target_count:
                raise StopParsing

            username = item.get("seller")
            if not username or username in self.found_sellers or username in self.checked_sellers:
                continue

            self.found_sellers.add(username)
            tasks.append(asyncio.create_task(self.process_single_item(item)))
            if len(tasks) >= remaining_slots:
                break

        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, StopParsing):
                for task in tasks:
                    if not task.done():
                        task.cancel()
                raise StopParsing

    async def parse_category_multiple_pages(self, cat, max_pages=25):
        # Always start from the newest listings on first pages.
        warmup_pages = [1, 2]
        scanned = set()

        for page in warmup_pages:
            if page > max_pages:
                continue
            if self.stop_requested or self.current_count >= self.target_count:
                raise StopParsing

            logging.info("Парсинг категории '%s', страница %s", cat, page)
            items = await self.parse_category_page(cat, page)
            scanned.add(page)
            if not items:
                continue
            await self.process_items(items)
            await asyncio.sleep(0.2)

        for page in range(1, max_pages + 1):
            if page in scanned:
                continue
            if self.stop_requested or self.current_count >= self.target_count:
                raise StopParsing

            logging.info("Парсинг категории '%s', страница %s", cat, page)
            items = await self.parse_category_page(cat, page)
            if not items:
                break

            await self.process_items(items)
            await asyncio.sleep(0.2)

    async def start_parser(self, items_count, max_pages_per_category=25, max_iterations=30):
        self.results_list.clear()
        self.found_sellers.clear()
        self.checked_sellers.clear()

        self.current_count = 0
        self.target_count = items_count
        self.stop_requested = False
        start_time = time.time()

        logging.info("Старт парсера [%s]. Цель: %s объявлений", self.country, items_count)

        iteration = 0
        while not self.stop_requested and self.current_count < self.target_count and iteration < max_iterations:
            iteration += 1
            tasks = [asyncio.create_task(self.parse_category_multiple_pages(cat, max_pages_per_category)) for cat in categories]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            if self.stop_requested or any(isinstance(result, StopParsing) for result in results) or self.current_count >= self.target_count:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                break

            logging.info("Итерация %s завершена: найдено %s/%s", iteration, self.current_count, self.target_count)
            await asyncio.sleep(1)

        logging.info("Завершено за %.2fs, всего найдено: %s", time.time() - start_time, self.current_count)
        return self.results_list


async def add_seller_to_database(username, database_file):
    async with aiofiles.open(database_file, mode="a", encoding="utf-8") as f:
        await f.write(f"{username}\n")


async def save_results_to_txt(results, country):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = f"logs/send_logs/results_{country}_{timestamp}.txt"

    lines = []
    for item in results:
        url = item.get("item_url", "").strip()
        seller = item.get("seller", "").strip()
        if not url:
            continue
        lines.append(f"{url}|{seller}")

    async with aiofiles.open(output_path, mode="w", encoding="utf-8") as f:
        await f.write("\n".join(lines))

    return output_path


def _normalize_seller_local_part(seller):
    raw = (seller or "").strip().lower()
    raw = re.sub(r"\s+", "", raw)
    raw = re.sub(r"[-_]+0+$", "", raw)
    raw = re.sub(r"[^a-z0-9._-]", "", raw)
    raw = re.sub(r"[._-]{2,}", ".", raw)
    raw = raw.strip("._-")
    if len(raw) > 30:
        raw = raw[:30].rstrip("._-")
    return raw


def _email_domains():
    # User requirement: validate only against gmail.com
    return ["gmail.com"]


def _candidate_emails_for_seller(seller):
    local = _normalize_seller_local_part(seller)
    if not local:
        return []
    variants = [local]
    if "-" in local:
        variants.append(local.replace("-", "_"))
        variants.append(local.replace("-", ""))
    if "_" in local:
        variants.append(local.replace("_", "-"))
        variants.append(local.replace("_", ""))
    if "." in local:
        variants.append(local.replace(".", ""))

    dedup = []
    for v in variants:
        v = re.sub(r"[._-]{2,}", ".", v).strip("._-")
        if not v:
            continue
        if v not in dedup:
            dedup.append(v)
    max_variants = int(os.getenv("EMAIL_MAX_LOCAL_VARIANTS", "6"))
    locals_to_try = dedup[: max(1, max_variants)]

    emails = []
    for v in locals_to_try:
        emails.append(f"{v}@gmail.com")
    return emails


def _seller_to_gmail(seller):
    emails = _candidate_emails_for_seller(seller)
    return emails[0] if emails else ""


def _sanitize_reason(text):
    reason = str(text or "")
    reason = reason.replace("\r", " ").replace("\n", " ")
    reason = re.sub(r"\s+", " ", reason).strip()
    return reason
class HttpProxySMTP(smtplib.SMTP):
    def __init__(self, proxy_url, *args, **kwargs):
        self._proxy = urlsplit(proxy_url)
        super().__init__(*args, **kwargs)

    def _get_socket(self, host, port, timeout):
        proxy_host = self._proxy.hostname
        proxy_port = self._proxy.port or 8080
        if not proxy_host:
            raise OSError("proxy host is empty")

        sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
        target = f"{host}:{port}"

        headers = [f"CONNECT {target} HTTP/1.1", f"Host: {target}", "Proxy-Connection: Keep-Alive"]
        if self._proxy.username:
            username = self._proxy.username
            password = self._proxy.password or ""
            token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            headers.append(f"Proxy-Authorization: Basic {token}")

        request = "\r\n".join(headers) + "\r\n\r\n"
        sock.sendall(request.encode("ascii", errors="ignore"))

        response = b""
        sock.settimeout(timeout)
        while b"\r\n\r\n" not in response and len(response) < 16384:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk

        first_line = response.split(b"\r\n", 1)[0].decode("iso-8859-1", errors="ignore")
        if " 200 " not in first_line:
            sock.close()
            raise OSError(f"proxy CONNECT failed: {first_line or 'empty response'}")

        return sock

def _smtp_validate_email(email):
    hosts_raw = os.getenv(
        "SMTP_HOSTS",
        os.getenv("SMTP_HOST", "gmail-smtp-in.l.google.com,alt1.gmail-smtp-in.l.google.com"),
    ).strip()
    hosts = [h.strip() for h in hosts_raw.split(",") if h.strip()]
    if not hosts:
        hosts = ["gmail-smtp-in.l.google.com"]

    port = int(os.getenv("SMTP_PORT", "25"))
    timeout = int(os.getenv("SMTP_TIMEOUT_SECONDS", "8"))
    helo = os.getenv("SMTP_HELO", "localhost").strip() or "localhost"
    mail_from = os.getenv("SMTP_MAIL_FROM", "validator@localhost").strip() or "validator@localhost"
    retries = int(os.getenv("SMTP_RETRIES", "1"))
    default_smtp_proxy = "http://7rYZDWvvfa3XdhLY:7rYZDWvvfa3XdhLY@37.143.131.235:11540"
    proxy_url = (os.getenv("SMTP_PROXY") or default_smtp_proxy).strip()
    proxy_url = EbayParser._normalize_proxy(proxy_url) if proxy_url else ""
    fallback_direct = os.getenv("SMTP_FALLBACK_DIRECT", "1").strip().lower() in {"1", "true", "yes", "on"}
    proxy_candidates = [proxy_url] if proxy_url else []
    if fallback_direct:
        proxy_candidates.append("")
    if not proxy_candidates:
        proxy_candidates = [""]

    last_error = "smtp validation failed"
    for _attempt in range(1, retries + 1):
        for current_proxy in proxy_candidates:
            for host in hosts:
                try:
                    if current_proxy:
                        smtp_client = HttpProxySMTP(current_proxy, host=host, port=port, timeout=timeout)
                    else:
                        smtp_client = smtplib.SMTP(host=host, port=port, timeout=timeout)

                    with smtp_client as smtp:
                        smtp.ehlo(helo)
                        smtp.mail(mail_from)
                        code, message = smtp.rcpt(email)
                        text = (
                            message.decode("utf-8", errors="ignore")
                            if isinstance(message, (bytes, bytearray))
                            else str(message)
                        ).strip()
                        if 200 <= int(code) < 300:
                            return {"status": "valid", "code": int(code), "reason": _sanitize_reason(text), "host": host}
                        if int(code) in {550, 551, 552, 553, 554}:
                            return {"status": "invalid", "code": int(code), "reason": _sanitize_reason(text), "host": host}
                        return {"status": "unknown", "code": int(code), "reason": _sanitize_reason(text), "host": host}
                except Exception as exc:
                    via = f"via proxy {current_proxy}" if current_proxy else "direct"
                    last_error = f"{host}:{port} {via} {exc}"
                    continue

    return {"status": "unknown", "code": 0, "reason": _sanitize_reason(last_error)}
def build_email_validation_stats(results):
    checked = 0
    deliverable = 0
    undeliverable = 0
    unknown = 0
    for item in results:
        info = item.get("email_validation") or {}
        if not info:
            continue
        checked += 1
        status = (info.get("status") or "").lower()
        code = int(info.get("code") or 0)
        reason = (info.get("reason") or "").lower()
        if status == "valid":
            deliverable += 1
            continue
        if status == "unknown":
            unknown += 1
            continue
        if code in {550, 551, 552, 553, 554}:
            undeliverable += 1
            continue
        if any(k in reason for k in ("timeout", "temporar", "unavailable", "try again", "reset", "refused")):
            unknown += 1
            continue
        undeliverable += 1
    return {
        "checked": checked,
        "deliverable": deliverable,
        "undeliverable": undeliverable,
        "unknown": unknown,
    }
async def validate_results_emails(results, progress_callback=None):
    enabled = os.getenv("EMAIL_SMTP_VALIDATION_ENABLED", "1").strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        for item in results:
            item["email_validation"] = {"email": "", "status": "invalid", "code": 0, "reason": "validation disabled"}
        return

    concurrency = int(os.getenv("EMAIL_VALIDATION_CONCURRENCY", "8"))
    semaphore = asyncio.Semaphore(max(1, concurrency))
    per_email_timeout = int(os.getenv("EMAIL_VALIDATION_PER_EMAIL_TIMEOUT", "8"))

    def pick_best(current, candidate):
        rank = {"valid": 3, "unknown": 2, "invalid": 1}
        if current is None:
            return candidate
        if rank.get(candidate.get("status"), 0) > rank.get(current.get("status"), 0):
            return candidate
        return current

    async def _validate_item(item):
        seller = item.get("seller", "")
        emails = _candidate_emails_for_seller(seller)
        if not emails:
            item["email_validation"] = {"email": "", "status": "invalid", "code": 0, "reason": "invalid seller for email"}
            return

        best = None
        for email in emails:
            async with semaphore:
                try:
                    result = await asyncio.wait_for(asyncio.to_thread(_smtp_validate_email, email), timeout=per_email_timeout)
                except asyncio.TimeoutError:
                    result = {"status": "unknown", "code": 0, "reason": f"validation timeout>{per_email_timeout}s"}
            result["email"] = email
            result["reason"] = _sanitize_reason(result.get("reason", ""))
            best = pick_best(best, result)
            if result.get("status") == "valid":
                break

        item["email_validation"] = best or {"email": emails[0], "status": "unknown", "code": 0, "reason": "no smtp response"}

    tasks = [asyncio.create_task(_validate_item(item)) for item in results]
    done = 0
    total = len(tasks)
    for task in asyncio.as_completed(tasks):
        await task
        done += 1
        if progress_callback is not None:
            await progress_callback(done, total)
async def save_email_validation_txts(results, country):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    valid_only_path = f"logs/send_logs/emails_valid_only_{country}_{timestamp}.txt"
    valid_with_links_path = f"logs/send_logs/emails_valid_with_links_{country}_{timestamp}.txt"
    invalid_path = f"logs/send_logs/emails_invalid_{country}_{timestamp}.txt"

    valid_only_lines = []
    valid_with_links_lines = []
    invalid_lines = []
    for item in results:
        seller = (item.get("seller") or "").strip()
        url = (item.get("item_url") or "").strip()
        info = item.get("email_validation") or {}
        email = (info.get("email") or "").strip()
        status = (info.get("status") or "invalid").strip()
        reason = _sanitize_reason(info.get("reason") or "")

        if status == "valid" and email:
            valid_only_lines.append(email)
            valid_with_links_lines.append(f"{email}|{seller}|{url}")
        else:
            invalid_lines.append(f"{email}|{seller}|{url}|{status}|{reason}")

    async with aiofiles.open(valid_only_path, mode="w", encoding="utf-8") as f:
        await f.write("\n".join(valid_only_lines))
    async with aiofiles.open(valid_with_links_path, mode="w", encoding="utf-8") as f:
        await f.write("\n".join(valid_with_links_lines))
    async with aiofiles.open(invalid_path, mode="w", encoding="utf-8") as f:
        await f.write("\n".join(invalid_lines))

    return valid_only_path, valid_with_links_path, invalid_path


def _effective_validation_total_timeout(items_count):
    base = int(os.getenv("EMAIL_VALIDATION_TOTAL_TIMEOUT", "90"))
    per_email = int(os.getenv("EMAIL_VALIDATION_PER_EMAIL_TIMEOUT", "20"))
    concurrency = max(1, int(os.getenv("EMAIL_VALIDATION_CONCURRENCY", "1")))
    estimated = int((max(1, items_count) * per_email) / concurrency) + 15
    return max(base, estimated)


async def send_results_txt_to_telegram(session, bot_token, chat_id, file_path, proxy=""):
    if not bot_token or not chat_id:
        logging.info("Telegram credentials are empty; skip txt send")
        return False

    if not os.path.exists(file_path):
        logging.warning("Results txt not found, cannot send: %s", file_path)
        return False
    if os.path.getsize(file_path) == 0:
        logging.info("Skip Telegram send for empty file: %s", file_path)
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendDocument"
    retries = int(os.getenv("TELEGRAM_SEND_RETRIES", "3"))

    for attempt in range(1, retries + 1):
        try:
            mime = CurlMime.from_list(
                [
                    {"name": "chat_id", "data": str(chat_id).encode("utf-8")},
                    {"name": "caption", "data": f"Results file: {os.path.basename(file_path)}".encode("utf-8")},
                    {
                        "name": "document",
                        "filename": os.path.basename(file_path),
                        "local_path": file_path,
                        "content_type": "text/plain",
                    },
                ]
            )
            try:
                response = await session.post(url, multipart=mime, proxy=proxy)
            finally:
                mime.close()

            payload = {}
            try:
                payload = response.json()
            except Exception:
                payload = {}

            if response.status_code == 200 and payload.get("ok") is True:
                logging.info("Results txt sent to Telegram: %s", file_path)
                return True

            retry_after = 0
            if isinstance(payload, dict):
                retry_after = int((payload.get("parameters") or {}).get("retry_after", 0) or 0)
            logging.warning("Telegram txt send failed (attempt %s/%s): %s", attempt, retries, response.text[:400])
            if retry_after > 0:
                await asyncio.sleep(retry_after)

        except Exception as exc:
            logging.warning("Telegram txt send error (attempt %s/%s): %s", attempt, retries, exc)

        if attempt < retries:
            await asyncio.sleep(2 * attempt)

    return False


async def run_parser_cycle():
    parser = EbayParser(
        max_items_sold=int(os.getenv("MAX_ITEMS_SOLD", "0")),
        max_views=int(os.getenv("MAX_VIEWS", "5")),
        max_concurrent_requests=int(os.getenv("MAX_CONCURRENT_REQUESTS", "12")),
        country=os.getenv("EBAY_COUNTRY", "IT"),
    )

    try:
        results = await parser.start_parser(
            items_count=int(os.getenv("TARGET_ITEMS_COUNT", "50")),
            max_pages_per_category=int(os.getenv("MAX_PAGES_PER_CATEGORY", "60")),
            max_iterations=int(os.getenv("MAX_ITERATIONS", "30")),
        )

        validation_total_timeout = _effective_validation_total_timeout(len(results))
        try:
            await asyncio.wait_for(validate_results_emails(results), timeout=validation_total_timeout)
        except asyncio.TimeoutError:
            for item in results:
                if "email_validation" not in item:
                    item["email_validation"] = {
                        "email": _seller_to_gmail(item.get("seller", "")),
                        "status": "unknown",
                        "code": 0,
                        "reason": f"validation total timeout>{validation_total_timeout}s",
                    }
            logging.warning("Email validation timed out after %ss, sending partial validation files", validation_total_timeout)
        output_path = await save_results_to_txt(results, parser.country)
        valid_only_path, valid_with_links_path, invalid_emails_path = await save_email_validation_txts(results, parser.country)

        sent_main = await send_results_txt_to_telegram(
            session=parser.session,
            bot_token=parser.telegram_bot_token,
            chat_id=parser.telegram_chat_id,
            file_path=output_path,
            proxy=parser.proxy,
        )
        sent_valid_only = await send_results_txt_to_telegram(
            session=parser.session,
            bot_token=parser.telegram_bot_token,
            chat_id=parser.telegram_chat_id,
            file_path=valid_only_path,
            proxy=parser.proxy,
        )
        sent_valid_with_links = await send_results_txt_to_telegram(
            session=parser.session,
            bot_token=parser.telegram_bot_token,
            chat_id=parser.telegram_chat_id,
            file_path=valid_with_links_path,
            proxy=parser.proxy,
        )
        sent_invalid = await send_results_txt_to_telegram(
            session=parser.session,
            bot_token=parser.telegram_bot_token,
            chat_id=parser.telegram_chat_id,
            file_path=invalid_emails_path,
            proxy=parser.proxy,
        )

        return (
            results,
            output_path,
            valid_only_path,
            valid_with_links_path,
            invalid_emails_path,
            sent_main,
            sent_valid_only,
            sent_valid_with_links,
            sent_invalid,
        )
    finally:
        try:
            await parser.session.close()
        except Exception:
            pass


def build_parser(country=None, fresh_only=False, max_views=None, max_items_sold=None, max_active_listings=None, max_feedbacks=None):
    selected_country = (country or os.getenv("EBAY_COUNTRY", "IT")).strip().upper()
    resolved_max_views = 5 if max_views is None else int(max_views)
    resolved_max_items_sold = 0 if max_items_sold is None else int(max_items_sold)
    resolved_max_active_listings = -1 if max_active_listings is None else int(max_active_listings)
    resolved_max_feedbacks = -1 if max_feedbacks is None else int(max_feedbacks)
    return EbayParser(
        max_items_sold=resolved_max_items_sold,
        max_views=resolved_max_views,
        max_active_listings=resolved_max_active_listings,
        max_feedbacks=resolved_max_feedbacks,
        max_concurrent_requests=int(os.getenv("MAX_CONCURRENT_REQUESTS", "12")),
        country=selected_country,
        fresh_only=fresh_only,
    )


async def run_parser_cycle_with_parser(parser, items_count):
    max_pages = 3 if getattr(parser, "fresh_only", False) else int(os.getenv("MAX_PAGES_PER_CATEGORY", "60"))
    results = await parser.start_parser(
        items_count=items_count,
        max_pages_per_category=max_pages,
        max_iterations=int(os.getenv("MAX_ITERATIONS", "30")),
    )

    output_path = await save_results_to_txt(results, parser.country)
    sent_main = False

    validation_total_timeout = _effective_validation_total_timeout(len(results))
    progress_every = int(os.getenv("EMAIL_PROGRESS_EVERY", "3"))
    progress_to_telegram = os.getenv("EMAIL_PROGRESS_TO_TELEGRAM", "0").strip().lower() in {"1", "true", "yes", "on"}
    logging.info("Старт проверки email: 0/%s", len(results))
    if hasattr(parser, "email_progress_callback") and parser.email_progress_callback is not None:
        try:
            await parser.email_progress_callback(0, len(results), {"deliverable": 0, "unknown": 0, "undeliverable": 0})
        except Exception as exc:
            logging.warning("Email progress callback start error: %s", exc)
    if progress_to_telegram:
        await tg_send_text(
            parser.session,
            parser.telegram_bot_token,
            parser.telegram_chat_id,
            f"📧 Проверка email: 0/{len(results)}",
            proxy=parser.proxy,
        )

    async def _progress_cb(done, total):
        if total <= 0:
            return
        if done == total or done % max(1, progress_every) == 0:
            stats = build_email_validation_stats(results)
            if hasattr(parser, "email_progress_callback") and parser.email_progress_callback is not None:
                try:
                    await parser.email_progress_callback(done, total, stats)
                except Exception as exc:
                    logging.warning("Email progress callback error: %s", exc)
            logging.info(
                "Проверено email %s/%s: deliverable=%s unknown=%s undeliverable=%s",
                done,
                total,
                stats["deliverable"],
                stats["unknown"],
                stats["undeliverable"],
            )
            if progress_to_telegram:
                await tg_send_text(
                    parser.session,
                    parser.telegram_bot_token,
                    parser.telegram_chat_id,
                    (
                        f"📧 Проверено {done}/{total}\n"
                        f"✅ deliverable: {stats['deliverable']}\n"
                        f"❓ unknown: {stats['unknown']}\n"
                        f"❌ undeliverable: {stats['undeliverable']}"
                    ),
                    proxy=parser.proxy,
                )

    try:
        await asyncio.wait_for(
            validate_results_emails(results, progress_callback=_progress_cb),
            timeout=validation_total_timeout,
        )
    except asyncio.TimeoutError:
        for item in results:
            if "email_validation" not in item:
                item["email_validation"] = {
                    "email": _seller_to_gmail(item.get("seller", "")),
                    "status": "unknown",
                    "code": 0,
                    "reason": f"validation total timeout>{validation_total_timeout}s",
                }
        logging.warning("Таймаут проверки email после %ss, отправляю частичные файлы", validation_total_timeout)

    valid_only_path, valid_with_links_path, invalid_emails_path = await save_email_validation_txts(results, parser.country)
    sent_valid_only = False
    sent_valid_with_links = False
    sent_invalid = False
    stats = build_email_validation_stats(results)
    return (
        results,
        output_path,
        valid_only_path,
        valid_with_links_path,
        invalid_emails_path,
        sent_main,
        sent_valid_only,
        sent_valid_with_links,
        sent_invalid,
        stats,
    )


def parse_items_count_from_command(text):
    default_count = int(os.getenv("TARGET_ITEMS_COUNT", "50"))
    value = parse_items_count_from_text(text)
    if value is None:
        return default_count
    return value


def parse_items_count_from_text(text):
    msg = (text or "").strip()
    if not msg:
        return None

    # Telegram may send keycap digits like "2️⃣2️⃣", where digits are split by variation chars.
    all_digits = "".join(ch for ch in msg if ch.isdigit())
    if not all_digits:
        m = re.search(r"(\d+)", msg)
        if not m:
            return None
        all_digits = m.group(1).strip().strip("{}[]()")

    try:
        value = int(all_digits)
    except Exception:
        return None
    if value <= 0:
        return None
    return value


def parse_int_from_text(text):
    msg = (text or "").strip()
    if not msg:
        return None
    m = re.search(r"-?\d+", msg)
    if not m:
        return None
    try:
        return int(m.group(0))
    except Exception:
        return None


def _read_text_lines(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return [x.strip() for x in f.read().splitlines() if x.strip()]
    except FileNotFoundError:
        return []


def _write_text_lines(path, lines):
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _load_json_file(path, default_value):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default_value


def _save_json_file(path, data):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logging.warning("settings save error: %s", exc)


def _append_unique_line(path, value):
    value = str(value).strip()
    if not value:
        return
    lines = set(_read_text_lines(path))
    if value in lines:
        return
    lines.add(value)
    _write_text_lines(path, sorted(lines))


def _generate_access_keys(keys_path, count):
    count = max(1, min(int(count), 500))
    alphabet = string.ascii_letters + string.digits
    existing = set(_read_text_lines(keys_path))
    created = []
    while len(created) < count:
        key = "".join(secrets.choice(alphabet) for _ in range(32))
        if key in existing:
            continue
        existing.add(key)
        created.append(key)
    _write_text_lines(keys_path, sorted(existing))
    return created


def _activate_chat_with_key(chat_id, key, keys_path, activated_path):
    chat_id = str(chat_id)
    activated = _read_text_lines(activated_path)
    if chat_id in activated:
        return True, "✅ Доступ уже активирован для этого чата."

    key = (key or "").strip()
    if len(key) != 32:
        return False, "⚠️ Ключ должен быть длиной 32 символа."

    keys = _read_text_lines(keys_path)
    if key not in keys:
        return False, "❌ Неверный или уже использованный ключ."

    keys = [k for k in keys if k != key]
    _write_text_lines(keys_path, keys)

    if chat_id not in activated:
        activated.append(chat_id)
        _write_text_lines(activated_path, activated)

    return True, "✅ Ключ принят. Доступ к боту открыт."


def tg_stop_keyboard():
    return '{"keyboard":[["🛑 Стоп парсинг"]],"resize_keyboard":true,"one_time_keyboard":false}'


def tg_start_keyboard():
    return '{"keyboard":[["▶️ Начать парсинг"]],"resize_keyboard":true,"one_time_keyboard":false}'


def tg_after_parse_keyboard():
    return '{"keyboard":[["🔁 Повторить последний запрос"],["▶️ Начать парсинг"]],"resize_keyboard":true,"one_time_keyboard":false}'


def tg_remove_keyboard():
    return '{"remove_keyboard":true}'


def _country_label(country_code):
    labels = {
        "IT": "🇮🇹 IT",
        "DE": "🇩🇪 DE",
        "US": "🇺🇸 US",
        "ES": "🇪🇸 ES",
        "WORLD": "🌐 WORLD",
    }
    return labels.get((country_code or "IT").upper(), "🇮🇹 IT")


def tg_main_inline_keyboard(country_code="IT", is_admin=False):
    rows = [
        [{"text": "🚀 Парсить", "callback_data": "open_parse_menu"}],
        [{"text": f"🌍 Страна: {_country_label(country_code)}", "callback_data": "change_country"}],
        [{"text": "⚙️ Настройки", "callback_data": "open_settings"}],
        [{"text": "📚 История парсинга", "callback_data": "show_history"}],
        [{"text": "🔁 Повторить последний запрос", "callback_data": "repeat_last"}],
    ]
    if is_admin:
        rows.append([{"text": "🛠 Админ панель", "callback_data": "open_admin_panel"}])
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def tg_admin_inline_keyboard():
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": "🔑 Сгенерировать 10 ключей", "callback_data": "admin_gen_10"}],
                [{"text": "🔢 Сгенерировать N ключей", "callback_data": "admin_gen_custom"}],
                [{"text": "⛔ Забанить пользователя", "callback_data": "admin_ban_user"}],
                [{"text": "✅ Разбанить пользователя", "callback_data": "admin_unban_user"}],
                [{"text": "📣 Рассылка всем", "callback_data": "admin_broadcast"}],
                [{"text": "📊 Статистика", "callback_data": "admin_stats"}],
                [{"text": "⬅️ Назад", "callback_data": "back_menu"}],
            ]
        },
        ensure_ascii=False,
    )


def tg_history_inline_keyboard(file_labels=None):
    rows = []
    for idx, label in enumerate((file_labels or [])[:8]):
        button_text = label
        if len(button_text) > 60:
            button_text = button_text[:57] + "..."
        rows.append([{"text": button_text, "callback_data": f"hist_file_{idx}"}])
    rows.append([{"text": "⬅️ Назад", "callback_data": "back_menu"}])
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def tg_country_inline_keyboard():
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": "🇮🇹 Италия", "callback_data": "set_country_IT"}],
                [{"text": "🇩🇪 Германия", "callback_data": "set_country_DE"}],
                [{"text": "🇺🇸 США", "callback_data": "set_country_US"}],
                [{"text": "🇪🇸 Испания", "callback_data": "set_country_ES"}],
                [{"text": "🌐 ВСЕМИР", "callback_data": "set_country_WORLD"}],
                [{"text": "⬅️ Назад", "callback_data": "back_menu"}],
            ]
        },
        ensure_ascii=False,
    )


def tg_stop_inline_keyboard():
    return json.dumps(
        {"inline_keyboard": [[{"text": "🛑 Стоп парсинг", "callback_data": "stop_parse"}]]},
        ensure_ascii=False,
    )


def tg_parse_mode_inline_keyboard():
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": "🔢 Обычный парсинг (по количеству)", "callback_data": "start_parse"}],
                [{"text": "🆕 Свежайшие объявления", "callback_data": "start_fresh"}],
                [{"text": "⬅️ Назад", "callback_data": "back_menu"}],
            ]
        },
        ensure_ascii=False,
    )


def tg_settings_inline_keyboard():
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": "👀 Макс просмотров", "callback_data": "settings_reviews"}],
                [{"text": "💰 Макс продаж", "callback_data": "settings_sales"}],
                [{"text": "📦 Макс объявлений seller", "callback_data": "settings_listings"}],
                [{"text": "💬 Макс комментариев seller", "callback_data": "settings_feedbacks"}],
                [{"text": "⬅️ Назад", "callback_data": "back_menu"}],
            ]
        },
        ensure_ascii=False,
    )


def tg_settings_values_keyboard(kind):
    if kind == "reviews":
        rows = [[{"text": "0", "callback_data": "set_reviews_0"}, {"text": "5", "callback_data": "set_reviews_5"}],
                [{"text": "10", "callback_data": "set_reviews_10"}, {"text": "20", "callback_data": "set_reviews_20"}],
                [{"text": "✍️ Ввести вручную", "callback_data": "input_reviews_manual"}]]
    elif kind == "sales":
        rows = [[{"text": "0", "callback_data": "set_sales_0"}, {"text": "1", "callback_data": "set_sales_1"}],
                [{"text": "5", "callback_data": "set_sales_5"}, {"text": "10", "callback_data": "set_sales_10"}],
                [{"text": "✍️ Ввести вручную", "callback_data": "input_sales_manual"}]]
    elif kind == "feedbacks":
        rows = [[{"text": "0", "callback_data": "set_feedbacks_0"}, {"text": "10", "callback_data": "set_feedbacks_10"}],
                [{"text": "50", "callback_data": "set_feedbacks_50"}, {"text": "100", "callback_data": "set_feedbacks_100"}],
                [{"text": "500", "callback_data": "set_feedbacks_500"}],
                [{"text": "∞", "callback_data": "set_feedbacks_-1"}],
                [{"text": "✍️ Ввести вручную", "callback_data": "input_feedbacks_manual"}]]
    else:
        rows = [[{"text": "10", "callback_data": "set_listings_10"}, {"text": "50", "callback_data": "set_listings_50"}],
                [{"text": "100", "callback_data": "set_listings_100"}, {"text": "500", "callback_data": "set_listings_500"}],
                [{"text": "∞", "callback_data": "set_listings_-1"}],
                [{"text": "✍️ Ввести вручную", "callback_data": "input_listings_manual"}]]
    rows.append([{"text": "⬅️ Назад", "callback_data": "open_settings"}])
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def tg_result_files_keyboard(run_id):
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": "📄 Объявления и ники", "callback_data": f"run_{run_id}_main"}],
                [{"text": "✅ Только валидные email", "callback_data": f"run_{run_id}_valid_only"}],
                [{"text": "🔗 Валидные email и объявления", "callback_data": f"run_{run_id}_valid_links"}],
                [{"text": "❌ Невалид email", "callback_data": f"run_{run_id}_invalid"}],
                [{"text": "⬅️ Назад", "callback_data": "back_menu"}],
            ]
        },
        ensure_ascii=False,
    )


def tg_input_back_keyboard():
    return json.dumps({"inline_keyboard": [[{"text": "⬅️ Назад", "callback_data": "open_settings"}]]}, ensure_ascii=False)


def _telegram_api_call_sync(bot_token, method, params=None, proxy=""):
    params = params or {}
    query = urlencode(params)
    url = f"https://api.telegram.org/bot{bot_token}/{method}"
    if query:
        url = f"{url}?{query}"

    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(url, timeout=30) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
    try:
        return json.loads(raw)
    except Exception:
        return {"ok": False, "description": raw[:300]}


async def telegram_api_call(bot_token, method, params=None, proxy=""):
    return await asyncio.to_thread(_telegram_api_call_sync, bot_token, method, params or {}, proxy or "")


async def tg_send_photo(session, bot_token, chat_id, photo_url, caption="", proxy="", reply_markup=None):
    if not photo_url:
        return None
    payload = {"chat_id": chat_id, "photo": photo_url}
    if caption:
        payload["caption"] = caption
        payload["parse_mode"] = "HTML"
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        result = await telegram_api_call(bot_token, "sendPhoto", payload, proxy=proxy)
        if not isinstance(result, dict) or result.get("ok") is not True:
            logging.warning("Telegram sendPhoto error: %s", str(result)[:300])
            return None
        return ((result.get("result") or {}).get("message_id"))
    except Exception as exc:
        logging.warning("Telegram sendPhoto exception: %s", exc)
        return None


async def tg_send_text(session, bot_token, chat_id, text, proxy="", reply_markup=None):
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": "true", "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        result = await telegram_api_call(bot_token, "sendMessage", payload, proxy=proxy)
        if not isinstance(result, dict) or result.get("ok") is not True:
            logging.warning("Telegram command reply error: %s", str(result)[:300])
            return None
        return ((result.get("result") or {}).get("message_id"))
    except Exception as exc:
        logging.warning("Telegram command reply error: %s", exc)
        return None


async def tg_edit_text(bot_token, chat_id, message_id, text, proxy="", reply_markup=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "disable_web_page_preview": "true", "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        result = await telegram_api_call(bot_token, "editMessageText", payload, proxy=proxy)
        return isinstance(result, dict) and result.get("ok") is True
    except Exception as exc:
        logging.warning("Telegram edit text error: %s", exc)
        return False


async def tg_edit_caption(bot_token, chat_id, message_id, caption, proxy="", reply_markup=None):
    payload = {"chat_id": chat_id, "message_id": message_id, "caption": caption, "parse_mode": "HTML"}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        result = await telegram_api_call(bot_token, "editMessageCaption", payload, proxy=proxy)
        if isinstance(result, dict):
            desc = str(result.get("description", "")).lower()
            if "message is not modified" in desc:
                return True
        if not (isinstance(result, dict) and result.get("ok") is True):
            logging.warning("Telegram edit caption error: %s", str(result)[:300])
        return isinstance(result, dict) and result.get("ok") is True
    except Exception as exc:
        logging.warning("Telegram edit caption error: %s", exc)
        return False


def tg_caption_limit(text, limit=900):
    text = str(text or "")
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


async def tg_get_updates(session, bot_token, offset, timeout_seconds, proxy=""):
    payload = await telegram_api_call(
        bot_token,
        "getUpdates",
        {"offset": offset, "timeout": timeout_seconds, "allowed_updates": '["message","edited_message","callback_query"]'},
        proxy=proxy,
    )
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        desc = str((payload or {}).get("description", ""))
        if "Conflict" in desc:
            logging.warning("getUpdates conflict: another bot instance is polling")
        else:
            logging.warning("getUpdates failed: %s", str(payload)[:300])
        return []
    return payload.get("result", [])


async def tg_delete_webhook(session, bot_token, proxy=""):
    try:
        payload = await telegram_api_call(
            bot_token,
            "deleteWebhook",
            {"drop_pending_updates": "false"},
            proxy=proxy,
        )
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            logging.warning("deleteWebhook failed: %s", str(payload)[:300])
    except Exception as exc:
        logging.warning("deleteWebhook error: %s", exc)


async def tg_answer_callback(bot_token, callback_id, proxy=""):
    if not callback_id:
        return
    try:
        await telegram_api_call(
            bot_token,
            "answerCallbackQuery",
            {"callback_query_id": callback_id},
            proxy=proxy,
        )
    except Exception as exc:
        logging.warning("answerCallbackQuery error: %s", exc)


async def tg_delete_message(bot_token, chat_id, message_id, proxy=""):
    if not message_id:
        return False
    try:
        result = await telegram_api_call(
            bot_token,
            "deleteMessage",
            {"chat_id": chat_id, "message_id": message_id},
            proxy=proxy,
        )
        return isinstance(result, dict) and result.get("ok") is True
    except Exception:
        return False


async def command_mode_loop():
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    default_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    # Telegram should use dedicated proxy only if explicitly configured.
    proxy = EbayParser._normalize_proxy(os.getenv("TELEGRAM_PROXY", "").strip())
    poll_timeout = int(os.getenv("TELEGRAM_POLL_TIMEOUT", "30"))
    allow_any_chat = os.getenv("TELEGRAM_COMMAND_ANY_CHAT", "1").strip().lower() in {"1", "true", "yes", "on"}
    activation_required = os.getenv("TELEGRAM_KEY_ACTIVATION_REQUIRED", "1").strip().lower() in {"1", "true", "yes", "on"}
    keys_path = os.getenv("TELEGRAM_ACCESS_KEYS_FILE", "db/access_keys.txt").strip() or "db/access_keys.txt"
    activated_path = os.getenv("TELEGRAM_ACTIVATED_USERS_FILE", "db/activated_users.txt").strip() or "db/activated_users.txt"
    bot_lock_path = os.getenv("TELEGRAM_BOT_LOCK_FILE", "db/telegram_bot.lock").strip() or "db/telegram_bot.lock"
    runtime_settings_path = os.getenv("TELEGRAM_RUNTIME_SETTINGS_FILE", "db/runtime_settings.json").strip() or "db/runtime_settings.json"
    users_path = os.getenv("TELEGRAM_ALL_USERS_FILE", "db/all_users.txt").strip() or "db/all_users.txt"
    banned_path = os.getenv("TELEGRAM_BANNED_USERS_FILE", "db/banned_users.txt").strip() or "db/banned_users.txt"
    admin_chat_id = (os.getenv("TELEGRAM_ADMIN_CHAT_ID", "7989784778") or "7989784778").strip()
    os.makedirs(os.path.dirname(keys_path) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(activated_path) or ".", exist_ok=True)
    if not os.path.exists(activated_path):
        _write_text_lines(activated_path, [])

    lock_fd = None
    os.makedirs(os.path.dirname(bot_lock_path) or ".", exist_ok=True)
    try:
        lock_fd = os.open(bot_lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(lock_fd, str(os.getpid()).encode("utf-8"))
        os.fsync(lock_fd)
    except FileExistsError:
        existing_pid = ""
        try:
            with open(bot_lock_path, "r", encoding="utf-8") as f:
                existing_pid = (f.read() or "").strip()
        except Exception:
            existing_pid = "unknown"
        # Auto-recover from stale lock if process is not alive anymore.
        stale = False
        try:
            pid_num = int(existing_pid)
            try:
                os.kill(pid_num, 0)
                stale = False
            except OSError:
                stale = True
        except Exception:
            stale = True

        if stale:
            try:
                os.remove(bot_lock_path)
            except Exception:
                pass
            lock_fd = os.open(bot_lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(lock_fd, str(os.getpid()).encode("utf-8"))
            os.fsync(lock_fd)
        else:
            raise RuntimeError(f"Already running (lock: {bot_lock_path}, pid: {existing_pid})")

    if not bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required for command mode")

    session = AsyncSession(impersonate="safari_ios")
    offset = 0
    parser_task = None
    parser = None
    active_chat_id = ""
    task_reported = True
    awaiting_count_chat_id = ""
    awaiting_count_mode = {}
    last_requested_count = int(os.getenv("TARGET_ITEMS_COUNT", "50"))
    last_requested_fresh = False
    default_country = (os.getenv("EBAY_COUNTRY", "IT") or "IT").strip().upper()
    if default_country not in {"IT", "DE", "US", "ES", "WORLD"}:
        default_country = "IT"
    runtime_settings = _load_json_file(runtime_settings_path, {"chat_country": {}, "chat_filters": {}, "last_requests": {}})
    chat_country = runtime_settings.get("chat_country", {}) or {}
    chat_filters = runtime_settings.get("chat_filters", {}) or {}
    chat_last_requests = runtime_settings.get("last_requests", {}) or {}
    file_history = {}
    menu_message_state = {}
    active_status_message_id = None
    active_status_is_photo = False
    email_progress_state = {}
    parse_runs = {}
    parse_run_seq = 0
    awaiting_filter_input = {}
    activation_lock = asyncio.Lock()
    activated_users = set(_read_text_lines(activated_path))
    all_users = set(_read_text_lines(users_path))
    banned_users = set(_read_text_lines(banned_path))
    admin_pending_action = {}

    logging.info("Режим команд включен. Команды: /parser, /fresh, /stop, /start")
    if activation_required:
        logging.info("Активация по ключу включена. Файл ключей: %s", keys_path)

    conflict_backoff_until = 0.0
    activation_prompt_ts = {}
    banned_prompt_ts = {}

    def _save_runtime_settings():
        _save_json_file(
            runtime_settings_path,
            {
                "chat_country": chat_country,
                "chat_filters": chat_filters,
                "last_requests": chat_last_requests,
            },
        )

    def _save_user_sets():
        _write_text_lines(users_path, sorted(all_users))
        _write_text_lines(banned_path, sorted(banned_users))

    try:
        await tg_delete_webhook(session, bot_token, proxy=proxy)

        def _default_filters():
            return {"max_views": 5, "max_items_sold": 0, "max_active_listings": -1, "max_feedbacks": -1}

        def _email_status_text(chat_id):
            return (
                "\n\n━━━━━━━━━━━━\n"
                "<b>🧩 Контакты:</b>\n"
                "• <code>@ywbchase_bot</code> - заводить только сюда\n"
                "• <code>@monohrome</code> - баги и предложения"
            )

        def _filters_short(chat_id):
            cfg = chat_filters.get(chat_id, _default_filters())
            listings_text = "∞" if int(cfg["max_active_listings"]) < 0 else str(cfg["max_active_listings"])
            feedbacks_text = "∞" if int(cfg.get("max_feedbacks", -1)) < 0 else str(cfg.get("max_feedbacks", -1))
            return f"👀≤{cfg['max_views']} | 💰≤{cfg['max_items_sold']} | 📦≤{listings_text} | 💬≤{feedbacks_text}"

        async def _edit_or_send_menu_card(chat_id, text, force_new=False):
            start_image_url = os.getenv("START_IMAGE_URL", "").strip()
            selected_country = chat_country.get(chat_id, default_country)
            is_admin = str(chat_id) == str(admin_chat_id)
            f = chat_filters.get(chat_id, _default_filters())
            listings_text = "∞" if int(f["max_active_listings"]) < 0 else str(f["max_active_listings"])
            feedbacks_text = "∞" if int(f.get("max_feedbacks", -1)) < 0 else str(f.get("max_feedbacks", -1))
            filters_line = f"\nФильтры: 👀≤{f['max_views']} | 💰≤{f['max_items_sold']} | 📦≤{listings_text} | 💬≤{feedbacks_text}"
            state = menu_message_state.get(chat_id, {})
            message_id = state.get("message_id")
            is_photo = bool(state.get("is_photo"))

            if start_image_url:
                caption = (
                    f"<b>🧭 Панель парсера</b>\n"
                    f"🆔 <code>{chat_id}</code>\n"
                    f"<b>{text}</b>\n"
                    f"<b>🌍 Страна:</b> <code>{_country_label(selected_country)}</code>"
                    f"\n<b>{filters_line.strip()}</b>{_email_status_text(chat_id)}"
                )
                if message_id and is_photo and not force_new:
                    ok = await tg_edit_caption(
                        bot_token,
                        chat_id,
                        message_id,
                        caption,
                        proxy=proxy,
                        reply_markup=tg_main_inline_keyboard(selected_country, is_admin=is_admin),
                    )
                    if ok:
                        return message_id, True
                new_id = await tg_send_photo(
                    session,
                    bot_token,
                    chat_id,
                    start_image_url,
                    caption=caption,
                    proxy=proxy,
                    reply_markup=tg_main_inline_keyboard(selected_country, is_admin=is_admin),
                )
                if new_id:
                    menu_message_state[chat_id] = {"message_id": new_id, "is_photo": True}
                    return new_id, True

            text_message = (
                f"<b>🧭 Панель парсера</b>\n"
                f"🆔 <code>{chat_id}</code>\n"
                f"<b>{text}</b>\n"
                f"<b>🌍 Страна:</b> <code>{_country_label(selected_country)}</code>"
                f"\n<b>{filters_line.strip()}</b>{_email_status_text(chat_id)}"
            )
            if message_id and not is_photo and not force_new:
                ok = await tg_edit_text(
                    bot_token,
                    chat_id,
                    message_id,
                    text_message,
                    proxy=proxy,
                    reply_markup=tg_main_inline_keyboard(selected_country, is_admin=is_admin),
                )
                if ok:
                    return message_id, False
            new_id = await tg_send_text(
                session,
                bot_token,
                chat_id,
                text_message,
                proxy=proxy,
                reply_markup=tg_main_inline_keyboard(selected_country, is_admin=is_admin),
            )
            if new_id:
                menu_message_state[chat_id] = {"message_id": new_id, "is_photo": False}
                return new_id, False
            return None, False

        async def _send_admin_menu(chat_id, force_new=False):
            if str(chat_id) != str(admin_chat_id):
                await tg_send_text(session, bot_token, chat_id, "⛔ Нет доступа к админ-панели.", proxy=proxy)
                return None

            start_image_url = os.getenv("START_IMAGE_URL", "").strip()
            state = menu_message_state.get(chat_id, {})
            message_id = state.get("message_id")
            is_photo = bool(state.get("is_photo"))
            text = (
                "<b>🛠 Админ-панель</b>\n"
                f"🆔 <code>{chat_id}</code>\n"
                f"<b>👥 Пользователей:</b> <code>{len(all_users)}</code>\n"
                f"<b>✅ Активированных:</b> <code>{len(activated_users)}</code>\n"
                f"<b>⛔ Забаненных:</b> <code>{len(banned_users)}</code>\n"
                f"<b>🔑 Ключей осталось:</b> <code>{len(_read_text_lines(keys_path))}</code>"
            )

            if start_image_url:
                if message_id and is_photo and not force_new:
                    ok = await tg_edit_caption(
                        bot_token,
                        chat_id,
                        message_id,
                        text,
                        proxy=proxy,
                        reply_markup=tg_admin_inline_keyboard(),
                    )
                    if ok:
                        return message_id
                new_id = await tg_send_photo(
                    session,
                    bot_token,
                    chat_id,
                    start_image_url,
                    caption=text,
                    proxy=proxy,
                    reply_markup=tg_admin_inline_keyboard(),
                )
                if new_id:
                    menu_message_state[chat_id] = {"message_id": new_id, "is_photo": True}
                    return new_id

            if message_id and (not is_photo) and not force_new:
                ok = await tg_edit_text(
                    bot_token,
                    chat_id,
                    message_id,
                    text,
                    proxy=proxy,
                    reply_markup=tg_admin_inline_keyboard(),
                )
                if ok:
                    return message_id
            new_id = await tg_send_text(
                session,
                bot_token,
                chat_id,
                text,
                proxy=proxy,
                reply_markup=tg_admin_inline_keyboard(),
            )
            if new_id:
                menu_message_state[chat_id] = {"message_id": new_id, "is_photo": False}
            return new_id

        async def start_parser_for_chat(chat_id, items_count, fresh_mode=False):
            nonlocal parser, parser_task, active_chat_id, task_reported, last_requested_count, awaiting_count_chat_id
            nonlocal active_status_message_id, active_status_is_photo
            nonlocal last_requested_fresh
            if parser_task and not parser_task.done():
                await _send_menu(chat_id, "⏳ Парсер уже запущен")
                return False
            if items_count > 100:
                awaiting_count_chat_id = ""
                await _send_menu(chat_id, "⚠️ Нельзя запустить больше 100 объявлений за раз. Укажи число до 100.")
                return False
            if items_count <= 0:
                awaiting_count_chat_id = ""
                await _send_menu(chat_id, "⚠️ Число должно быть больше 0.")
                return False

            selected_country = chat_country.get(chat_id, default_country)
            current_filters = chat_filters.get(chat_id, _default_filters())
            parser = build_parser(
                selected_country,
                fresh_only=fresh_mode,
                max_views=current_filters["max_views"],
                max_items_sold=current_filters["max_items_sold"],
                max_active_listings=current_filters["max_active_listings"],
                max_feedbacks=current_filters.get("max_feedbacks", -1),
            )
            chat_db_name = re.sub(r"[^0-9A-Za-z_-]", "_", str(chat_id))
            parser.database_file = os.path.join("db", f"sellers_db_{chat_db_name}.txt")
            os.makedirs(os.path.dirname(parser.database_file) or ".", exist_ok=True)
            if not os.path.exists(parser.database_file):
                _write_text_lines(parser.database_file, [])
            parser.sellers_db_cache = None
            parser.telegram_chat_id = chat_id or default_chat_id
            active_chat_id = chat_id or default_chat_id
            email_progress_state[chat_id] = {"checked": 0, "total": 0, "deliverable": 0, "unknown": 0, "undeliverable": 0}

            last_sent = {"value": -1}

            parse_image_url = os.getenv("PARSER_PROGRESS_IMAGE_URL", "https://i.postimg.cc/wvvytKwz/Chat-GPT-Image-22-fevr-2026-g-01-16-52.png").strip()

            async def _update_status_message(text):
                nonlocal active_status_message_id, active_status_is_photo
                text = tg_caption_limit(text, limit=850)
                if active_status_message_id:
                    ok = False
                    if active_status_is_photo:
                        ok = await tg_edit_caption(
                            bot_token,
                            chat_id,
                            active_status_message_id,
                            text,
                            proxy=proxy,
                            reply_markup=tg_stop_inline_keyboard(),
                        )
                    else:
                        ok = await tg_edit_text(
                            bot_token,
                            chat_id,
                            active_status_message_id,
                            text,
                            proxy=proxy,
                            reply_markup=tg_stop_inline_keyboard(),
                        )
                    if ok:
                        return

                new_id = None
                is_photo = False
                if parse_image_url:
                    new_id = await tg_send_photo(
                        session,
                        bot_token,
                        chat_id,
                        parse_image_url,
                        caption=text,
                        proxy=proxy,
                        reply_markup=tg_stop_inline_keyboard(),
                    )
                    is_photo = bool(new_id)
                if not new_id:
                    new_id = await tg_send_text(
                        session,
                        bot_token,
                        chat_id,
                        text,
                        proxy=proxy,
                        reply_markup=tg_stop_inline_keyboard(),
                    )
                    is_photo = False
                active_status_message_id = new_id
                active_status_is_photo = is_photo

            async def _parser_progress(found, target):
                if found == last_sent["value"]:
                    return
                last_sent["value"] = found
                mode_text = "СВЕЖИЕ" if fresh_mode else "ОБЫЧНЫЙ"
                progress_text = (
                    f"<b>🚀 Парсинг запущен</b>\n"
                    f"<b>🌍 Режим:</b> <code>{_country_label(selected_country)} | {mode_text}</code>\n"
                    f"<b>⚙️ Фильтры:</b> <code>{_filters_short(chat_id)}</code>\n"
                    f"<b>📦 Объявления:</b> <code>{found}/{target}</code>"
                    f"{_email_status_text(chat_id)}"
                )
                await _update_status_message(progress_text)

            parser.progress_callback = _parser_progress

            async def _email_progress(done, total, stats):
                email_progress_state[chat_id] = {
                    "checked": done,
                    "total": total,
                    "deliverable": stats.get("deliverable", 0),
                    "unknown": stats.get("unknown", 0),
                    "undeliverable": stats.get("undeliverable", 0),
                }
                parse_found = last_sent["value"] if last_sent["value"] >= 0 else 0
                mode_text = "СВЕЖИЕ" if fresh_mode else "ОБЫЧНЫЙ"
                progress_text = (
                    f"<b>🚀 Парсинг</b>\n"
                    f"<b>🌍 Режим:</b> <code>{_country_label(selected_country)} | {mode_text}</code>\n"
                    f"<b>⚙️ Фильтры:</b> <code>{_filters_short(chat_id)}</code>\n"
                    f"<b>📦 Объявления:</b> <code>{parse_found}/{items_count}</code>\n"
                    f"<b>📧 Проверка email:</b> <code>{done}/{total}</code>\n"
                    f"<b>✅ Валид:</b> <code>{stats.get('deliverable', 0)}</code>\n"
                    f"<b>❓ Неизвестно:</b> <code>{stats.get('unknown', 0)}</code>\n"
                    f"<b>❌ Невалид:</b> <code>{stats.get('undeliverable', 0)}</code>"
                    f"{_email_status_text(chat_id)}"
                )
                await _update_status_message(progress_text)

            parser.email_progress_callback = _email_progress

            parser_task = asyncio.create_task(run_parser_cycle_with_parser(parser, items_count))
            task_reported = False
            last_requested_count = items_count
            last_requested_fresh = fresh_mode
            chat_last_requests[str(chat_id)] = {"count": int(items_count), "fresh": bool(fresh_mode)}
            _save_runtime_settings()
            awaiting_count_chat_id = ""
            awaiting_count_mode.pop(chat_id, None)
            mode_text = "СВЕЖИЕ" if fresh_mode else "ОБЫЧНЫЙ"
            progress_text = (
                f"<b>🚀 Старт парсера</b>\n"
                f"<b>🌍 Режим:</b> <code>{_country_label(selected_country)} | {mode_text}</code>\n"
                f"<b>⚙️ Фильтры:</b> <code>{_filters_short(chat_id)}</code>\n"
                f"<b>🎯 Цель:</b> <code>{items_count}</code>\n"
                f"<b>📦 Объявления:</b> <code>0/{items_count}</code>\n"
                "<b>📧 Проверка email:</b> <code>0/0</code>"
                f"{_email_status_text(chat_id)}"
            )
            await _update_status_message(progress_text)
            return True

        def _add_history(chat_id, path):
            if not path or not os.path.exists(path):
                return
            if os.path.getsize(path) == 0:
                return
            label = f"📄 {os.path.basename(path)}"
            history = file_history.get(chat_id, [])
            history = [h for h in history if h["label"] != label]
            history.insert(0, {"label": label, "path": path})
            file_history[chat_id] = history[:8]

        def _load_previous_valid_email_files(chat_id):
            if not chat_id:
                return
            if file_history.get(chat_id):
                return
            patterns = [
                os.path.join("logs", "send_logs", "emails_valid_only_*.txt"),
                os.path.join("logs", "send_logs", "emails_valid_with_links_*.txt"),
            ]
            files = []
            for pattern in patterns:
                files.extend(glob.glob(pattern))
            files = [p for p in files if os.path.isfile(p) and os.path.getsize(p) > 0]
            files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            for path in files[:8]:
                _add_history(chat_id, path)

        async def _send_menu(chat_id, text="Меню парсера", force_new=False):
            _load_previous_valid_email_files(chat_id)
            await _edit_or_send_menu_card(chat_id, text, force_new=force_new)

        async def _show_compact_prompt(chat_id, prompt_text, callback_message_id=None, callback_is_photo=False):
            if callback_message_id:
                if callback_is_photo:
                    ok = await tg_edit_caption(
                        bot_token,
                        chat_id,
                        callback_message_id,
                        tg_caption_limit(prompt_text, 850),
                        proxy=proxy,
                        reply_markup=tg_input_back_keyboard(),
                    )
                else:
                    ok = await tg_edit_text(
                        bot_token,
                        chat_id,
                        callback_message_id,
                        prompt_text,
                        proxy=proxy,
                        reply_markup=tg_input_back_keyboard(),
                    )
                if ok:
                    return
            await tg_send_text(
                session,
                bot_token,
                chat_id,
                prompt_text,
                proxy=proxy,
                reply_markup=tg_input_back_keyboard(),
            )

        async def _send_count_prompt(chat_id, fresh_mode=False):
            selected_country = chat_country.get(chat_id, default_country)
            mode_text = "СВЕЖАЙШИЕ" if fresh_mode else "ОБЫЧНЫЙ"
            prompt_text = (
                f"ID: {chat_id}\n"
                f"Режим: {mode_text}\n"
                "Укажи количество объявлений для парсинга (1-100, например: 7 или 25)\n"
                f"Страна: {_country_label(selected_country)}\n"
                f"Фильтры: {_filters_short(chat_id)}"
                f"{_email_status_text(chat_id)}"
            )
            parse_image_url = os.getenv("PARSER_PROGRESS_IMAGE_URL", "https://i.postimg.cc/wvvytKwz/Chat-GPT-Image-22-fevr-2026-g-01-16-52.png").strip()
            if parse_image_url:
                await tg_send_photo(session, bot_token, chat_id, parse_image_url, caption=tg_caption_limit(prompt_text), proxy=proxy)
            else:
                await tg_send_text(session, bot_token, chat_id, prompt_text, proxy=proxy)

        while True:
            if parser_task and parser_task.done() and not task_reported:
                task_reported = True
                try:
                    (
                        results,
                        output_path,
                        valid_only_path,
                        valid_with_links_path,
                        invalid_emails_path,
                        sent_main,
                        sent_valid_only,
                        sent_valid_with_links,
                        sent_invalid,
                        email_stats,
                    ) = parser_task.result()
                    target_chat = active_chat_id or getattr(parser, "telegram_chat_id", "") or default_chat_id
                    logging.info("parser_task done: sending final menu to chat %s", target_chat)
                    if not target_chat:
                        raise RuntimeError("target_chat is empty for final menu")
                    _add_history(target_chat, output_path)
                    _add_history(target_chat, valid_only_path)
                    _add_history(target_chat, valid_with_links_path)
                    _add_history(target_chat, invalid_emails_path)
                    parse_run_seq += 1
                    run_id = parse_run_seq
                    parse_runs[(str(target_chat), run_id)] = {
                        "main": output_path,
                        "valid_only": valid_only_path,
                        "valid_links": valid_with_links_path,
                        "invalid": invalid_emails_path,
                    }
                    finished_text = tg_caption_limit(
                        (
                            f"<b>📦 Парс #{run_id} завершен</b>\n"
                            f"<b>🌍 Страна:</b> <code>{_country_label(chat_country.get(target_chat, default_country))}</code>\n"
                            f"<b>📊 Найдено:</b> <code>{len(results)}</code>\n"
                            f"<b>📧 Проверено:</b> <code>{email_stats['checked']}</code>\n"
                            f"<b>✅ Валид:</b> <code>{email_stats['deliverable']}</code> | "
                            f"<b>❓ Неизвестно:</b> <code>{email_stats['unknown']}</code> | "
                            f"<b>❌ Невалид:</b> <code>{email_stats['undeliverable']}</code>\n"
                            "<b>Выбери файл для скачивания:</b>"
                        ),
                        limit=850,
                    )
                    results_image_url = os.getenv("PARSER_RESULTS_IMAGE_URL", "https://i.postimg.cc/RqrNbW46/Chat-GPT-Image-22-fevr-2026-g-01-16-54.png").strip()
                    sent = False
                    if results_image_url:
                        sent_id = await tg_send_photo(
                            session,
                            bot_token,
                            target_chat,
                            results_image_url,
                            caption=finished_text,
                            proxy=proxy,
                            reply_markup=tg_result_files_keyboard(run_id),
                        )
                        sent = bool(sent_id)
                    if not sent:
                        logging.warning("final photo menu send failed; fallback to text menu")
                        await tg_send_text(
                            session,
                            bot_token,
                            target_chat,
                            finished_text,
                            proxy=proxy,
                            reply_markup=tg_result_files_keyboard(run_id),
                        )
                except Exception as exc:
                    await tg_send_text(session, bot_token, active_chat_id or default_chat_id, f"Parser failed: {exc}", proxy=proxy)
                finally:
                    if parser is not None:
                        try:
                            await parser.session.close()
                        except Exception:
                            pass
                    parser = None
                    parser_task = None
                    active_chat_id = ""
                    active_status_message_id = None

            try:
                effective_timeout = 1 if (parser_task and not parser_task.done()) else poll_timeout
                updates = await tg_get_updates(session, bot_token, offset, effective_timeout, proxy=proxy)
            except Exception as exc:
                msg = str(exc)
                if "409" in msg and "Conflict" in msg:
                    now = time.time()
                    if now >= conflict_backoff_until:
                        logging.warning("getUpdates 409 Conflict: active duplicate instance detected")
                        conflict_backoff_until = now + 20
                    await asyncio.sleep(5)
                    continue
                logging.warning("getUpdates error: %s", exc)
                await asyncio.sleep(2)
                continue

            for upd in updates:
                update_id = upd.get("update_id")
                if isinstance(update_id, int):
                    offset = max(offset, update_id + 1)

                callback = upd.get("callback_query") or {}
                if callback:
                    callback_id = callback.get("id")
                    callback_data = (callback.get("data") or "").strip()
                    callback_msg = callback.get("message") or {}
                    chat_id = str((callback_msg.get("chat") or {}).get("id", ""))
                    callback_message_id = callback_msg.get("message_id")
                    callback_is_photo = bool(callback_msg.get("photo"))
                    if chat_id and callback_message_id:
                        menu_message_state[chat_id] = {"message_id": callback_message_id, "is_photo": callback_is_photo}
                        if chat_id not in all_users:
                            all_users.add(chat_id)
                            _save_user_sets()
                    await tg_answer_callback(bot_token, callback_id, proxy=proxy)
                    if not chat_id:
                        continue
                    if not allow_any_chat and default_chat_id and chat_id != default_chat_id:
                        continue
                    if chat_id in banned_users and str(chat_id) != str(admin_chat_id):
                        now = time.time()
                        if now - banned_prompt_ts.get(chat_id, 0) > 5:
                            banned_prompt_ts[chat_id] = now
                            await tg_send_text(session, bot_token, chat_id, "⛔ Доступ заблокирован администратором.", proxy=proxy)
                        continue
                    if activation_required and chat_id not in activated_users:
                        activated_users = set(_read_text_lines(activated_path))
                        if chat_id in activated_users:
                            continue
                        now = time.time()
                        if now - activation_prompt_ts.get(chat_id, 0) < 4:
                            continue
                        activation_prompt_ts[chat_id] = now
                        await tg_send_text(
                            session,
                            bot_token,
                            chat_id,
                            "🔐 Для доступа отправь ключ активации (32 символа) одним сообщением.",
                            proxy=proxy,
                        )
                        continue

                    if callback_data == "open_admin_panel":
                        await _send_admin_menu(chat_id, force_new=False)
                        continue
                    if callback_data == "admin_gen_10":
                        if str(chat_id) != str(admin_chat_id):
                            continue
                        created = _generate_access_keys(keys_path, 10)
                        preview = "\n".join(f"<code>{k}</code>" for k in created)
                        await tg_send_text(session, bot_token, chat_id, f"<b>🔑 Создано 10 ключей:</b>\n{preview}", proxy=proxy)
                        continue
                    if callback_data == "admin_gen_custom":
                        if str(chat_id) != str(admin_chat_id):
                            continue
                        admin_pending_action[chat_id] = "gen_custom"
                        await tg_send_text(session, bot_token, chat_id, "🔢 Введи количество ключей (1-500).", proxy=proxy)
                        continue
                    if callback_data == "admin_ban_user":
                        if str(chat_id) != str(admin_chat_id):
                            continue
                        admin_pending_action[chat_id] = "ban_user"
                        await tg_send_text(session, bot_token, chat_id, "⛔ Введи chat_id пользователя для бана.", proxy=proxy)
                        continue
                    if callback_data == "admin_unban_user":
                        if str(chat_id) != str(admin_chat_id):
                            continue
                        admin_pending_action[chat_id] = "unban_user"
                        await tg_send_text(session, bot_token, chat_id, "✅ Введи chat_id пользователя для разбана.", proxy=proxy)
                        continue
                    if callback_data == "admin_broadcast":
                        if str(chat_id) != str(admin_chat_id):
                            continue
                        admin_pending_action[chat_id] = "broadcast"
                        await tg_send_text(session, bot_token, chat_id, "📣 Введи текст рассылки для всех пользователей.", proxy=proxy)
                        continue
                    if callback_data == "admin_stats":
                        if str(chat_id) != str(admin_chat_id):
                            continue
                        await tg_send_text(
                            session,
                            bot_token,
                            chat_id,
                            (
                                "<b>📊 Статистика</b>\n"
                                f"<b>Всего пользователей:</b> <code>{len(all_users)}</code>\n"
                                f"<b>Активированных:</b> <code>{len(activated_users)}</code>\n"
                                f"<b>Забаненных:</b> <code>{len(banned_users)}</code>\n"
                                f"<b>Ключей осталось:</b> <code>{len(_read_text_lines(keys_path))}</code>"
                            ),
                            proxy=proxy,
                        )
                        continue

                    if callback_data == "open_parse_menu":
                        text = "Выбери режим парсинга:"
                        if callback_message_id:
                            if callback_is_photo:
                                await tg_edit_caption(
                                    bot_token,
                                    chat_id,
                                    callback_message_id,
                                    text,
                                    proxy=proxy,
                                    reply_markup=tg_parse_mode_inline_keyboard(),
                                )
                            else:
                                await tg_edit_text(
                                    bot_token,
                                    chat_id,
                                    callback_message_id,
                                    text,
                                    proxy=proxy,
                                    reply_markup=tg_parse_mode_inline_keyboard(),
                                )
                        continue
                    if callback_data == "open_settings":
                        current = chat_filters.get(chat_id, _default_filters())
                        listings_text = "∞" if int(current["max_active_listings"]) < 0 else str(current["max_active_listings"])
                        feedbacks_text = "∞" if int(current.get("max_feedbacks", -1)) < 0 else str(current.get("max_feedbacks", -1))
                        settings_text = (
                            "⚙️ Настройки фильтров seller:\n"
                            f"👀 Макс просмотров: {current['max_views']}\n"
                            f"💰 Макс продаж: {current['max_items_sold']}\n"
                            f"📦 Макс объявлений seller: {listings_text}\n"
                            f"💬 Макс комментариев seller: {feedbacks_text}"
                        )
                        if callback_message_id:
                            if callback_is_photo:
                                await tg_edit_caption(bot_token, chat_id, callback_message_id, settings_text, proxy=proxy, reply_markup=tg_settings_inline_keyboard())
                            else:
                                await tg_edit_text(bot_token, chat_id, callback_message_id, settings_text, proxy=proxy, reply_markup=tg_settings_inline_keyboard())
                        continue
                    if callback_data == "settings_reviews":
                        text = "Выбери лимит просмотров объявления"
                        if callback_is_photo:
                            await tg_edit_caption(bot_token, chat_id, callback_message_id, text, proxy=proxy, reply_markup=tg_settings_values_keyboard("reviews"))
                        else:
                            await tg_edit_text(bot_token, chat_id, callback_message_id, text, proxy=proxy, reply_markup=tg_settings_values_keyboard("reviews"))
                        continue
                    if callback_data == "settings_sales":
                        text = "Выбери лимит продаж seller"
                        if callback_is_photo:
                            await tg_edit_caption(bot_token, chat_id, callback_message_id, text, proxy=proxy, reply_markup=tg_settings_values_keyboard("sales"))
                        else:
                            await tg_edit_text(bot_token, chat_id, callback_message_id, text, proxy=proxy, reply_markup=tg_settings_values_keyboard("sales"))
                        continue
                    if callback_data == "settings_listings":
                        text = "Выбери лимит количества объявлений seller"
                        if callback_is_photo:
                            await tg_edit_caption(bot_token, chat_id, callback_message_id, text, proxy=proxy, reply_markup=tg_settings_values_keyboard("listings"))
                        else:
                            await tg_edit_text(bot_token, chat_id, callback_message_id, text, proxy=proxy, reply_markup=tg_settings_values_keyboard("listings"))
                        continue
                    if callback_data == "settings_feedbacks":
                        text = "Выбери лимит комментариев (feedback) seller"
                        if callback_is_photo:
                            await tg_edit_caption(bot_token, chat_id, callback_message_id, text, proxy=proxy, reply_markup=tg_settings_values_keyboard("feedbacks"))
                        else:
                            await tg_edit_text(bot_token, chat_id, callback_message_id, text, proxy=proxy, reply_markup=tg_settings_values_keyboard("feedbacks"))
                        continue
                    if callback_data == "input_listings_manual":
                        awaiting_filter_input[chat_id] = "max_active_listings"
                        await _show_compact_prompt(chat_id, "✍️ Введи лимит объявлений seller\nПример: 250 или -1", callback_message_id, callback_is_photo)
                        continue
                    if callback_data == "input_reviews_manual":
                        awaiting_filter_input[chat_id] = "max_views"
                        await _show_compact_prompt(chat_id, "✍️ Введи лимит просмотров объявления\nПример: 0 или 7", callback_message_id, callback_is_photo)
                        continue
                    if callback_data == "input_sales_manual":
                        awaiting_filter_input[chat_id] = "max_items_sold"
                        await _show_compact_prompt(chat_id, "✍️ Введи лимит продаж seller\nПример: 0", callback_message_id, callback_is_photo)
                        continue
                    if callback_data == "input_feedbacks_manual":
                        awaiting_filter_input[chat_id] = "max_feedbacks"
                        await _show_compact_prompt(chat_id, "✍️ Введи лимит комментариев seller\nПример: 0, 50 или -1", callback_message_id, callback_is_photo)
                        continue
                    if callback_data.startswith("set_reviews_"):
                        value = int(callback_data.replace("set_reviews_", "", 1))
                        cfg = chat_filters.get(chat_id, _default_filters())
                        cfg["max_views"] = value
                        chat_filters[chat_id] = cfg
                        _save_runtime_settings()
                        await _send_menu(chat_id, f"✅ Лимит просмотров обновлен: {value}")
                        continue
                    if callback_data.startswith("set_sales_"):
                        value = int(callback_data.replace("set_sales_", "", 1))
                        cfg = chat_filters.get(chat_id, _default_filters())
                        cfg["max_items_sold"] = value
                        chat_filters[chat_id] = cfg
                        _save_runtime_settings()
                        await _send_menu(chat_id, f"✅ Лимит продаж обновлен: {value}")
                        continue
                    if callback_data.startswith("set_listings_"):
                        value = int(callback_data.replace("set_listings_", "", 1))
                        cfg = chat_filters.get(chat_id, _default_filters())
                        cfg["max_active_listings"] = value
                        chat_filters[chat_id] = cfg
                        _save_runtime_settings()
                        txt = "∞" if value < 0 else str(value)
                        await _send_menu(chat_id, f"✅ Лимит объявлений seller обновлен: {txt}")
                        continue
                    if callback_data.startswith("set_feedbacks_"):
                        value = int(callback_data.replace("set_feedbacks_", "", 1))
                        cfg = chat_filters.get(chat_id, _default_filters())
                        cfg["max_feedbacks"] = value
                        chat_filters[chat_id] = cfg
                        _save_runtime_settings()
                        txt = "∞" if value < 0 else str(value)
                        await _send_menu(chat_id, f"✅ Лимит комментариев seller обновлен: до {txt}")
                        continue
                    if callback_data == "start_parse":
                        awaiting_count_chat_id = chat_id
                        awaiting_count_mode[chat_id] = False
                        await _send_count_prompt(chat_id, fresh_mode=False)
                        continue
                    if callback_data == "start_fresh":
                        awaiting_count_chat_id = chat_id
                        awaiting_count_mode[chat_id] = True
                        await _send_count_prompt(chat_id, fresh_mode=True)
                        continue
                    if callback_data == "change_country":
                        text = f"Текущая страна: {_country_label(chat_country.get(chat_id, default_country))}\nВыбери страну парсинга:"
                        if callback_message_id:
                            if callback_is_photo:
                                await tg_edit_caption(
                                    bot_token,
                                    chat_id,
                                    callback_message_id,
                                    text,
                                    proxy=proxy,
                                    reply_markup=tg_country_inline_keyboard(),
                                )
                            else:
                                await tg_edit_text(
                                    bot_token,
                                    chat_id,
                                    callback_message_id,
                                    text,
                                    proxy=proxy,
                                    reply_markup=tg_country_inline_keyboard(),
                                )
                        continue
                    if callback_data.startswith("set_country_"):
                        selected_country = callback_data.replace("set_country_", "", 1).upper()
                        if selected_country not in {"IT", "DE", "US", "ES", "WORLD"}:
                            selected_country = default_country
                        chat_country[chat_id] = selected_country
                        _save_runtime_settings()
                        await _send_menu(chat_id, f"Страна изменена: {_country_label(selected_country)}")
                        continue
                    if callback_data == "repeat_last":
                        req = chat_last_requests.get(str(chat_id), {"count": last_requested_count, "fresh": last_requested_fresh})
                        await start_parser_for_chat(chat_id, int(req.get("count", last_requested_count)), fresh_mode=bool(req.get("fresh", last_requested_fresh)))
                        continue
                    if callback_data == "stop_parse":
                        if parser_task and not parser_task.done() and parser is not None:
                            parser.request_stop()
                            if callback_message_id:
                                stop_text = "Stop requested. Finishing current cycle and preparing stats/files..."
                                if callback_is_photo:
                                    await tg_edit_caption(
                                        bot_token,
                                        chat_id,
                                        callback_message_id,
                                        stop_text,
                                        proxy=proxy,
                                        reply_markup=tg_main_inline_keyboard(chat_country.get(chat_id, default_country), is_admin=(str(chat_id) == str(admin_chat_id))),
                                    )
                                else:
                                    await tg_edit_text(
                                        bot_token,
                                        chat_id,
                                        callback_message_id,
                                        stop_text,
                                        proxy=proxy,
                                        reply_markup=tg_main_inline_keyboard(chat_country.get(chat_id, default_country), is_admin=(str(chat_id) == str(admin_chat_id))),
                                    )
                        else:
                            await _send_menu(chat_id, "ℹ️ Парсер сейчас не запущен")
                        continue
                    if callback_data == "show_history":
                        _load_previous_valid_email_files(chat_id)
                        labels = [x["label"] for x in file_history.get(chat_id, [])]
                        text = "История пуста" if not labels else "История парсинга:"
                        if not labels:
                            if callback_is_photo:
                                await tg_edit_caption(
                                    bot_token,
                                    chat_id,
                                    callback_message_id,
                                    text,
                                    proxy=proxy,
                                    reply_markup=tg_history_inline_keyboard([]),
                                )
                            else:
                                await tg_edit_text(
                                    bot_token,
                                    chat_id,
                                    callback_message_id,
                                    text,
                                    proxy=proxy,
                                    reply_markup=tg_history_inline_keyboard([]),
                                )
                        else:
                            if callback_is_photo:
                                await tg_edit_caption(
                                    bot_token,
                                    chat_id,
                                    callback_message_id,
                                    text,
                                    proxy=proxy,
                                    reply_markup=tg_history_inline_keyboard(labels),
                                )
                            else:
                                await tg_edit_text(
                                    bot_token,
                                    chat_id,
                                    callback_message_id,
                                    text,
                                    proxy=proxy,
                                    reply_markup=tg_history_inline_keyboard(labels),
                                )
                        continue
                    if callback_data == "back_menu":
                        await _send_menu(chat_id, "Меню парсера")
                        continue
                    if callback_data.startswith("hist_file_"):
                        idx_str = callback_data.replace("hist_file_", "", 1)
                        try:
                            idx = int(idx_str)
                        except Exception:
                            idx = -1
                        history_items = file_history.get(chat_id, [])
                        if 0 <= idx < len(history_items):
                            await send_results_txt_to_telegram(
                                session=session,
                                bot_token=bot_token,
                                chat_id=chat_id,
                                file_path=history_items[idx]["path"],
                                proxy=proxy,
                            )
                            await _send_menu(chat_id, "Меню парсера")
                        continue
                    if callback_data.startswith("run_"):
                        m = re.match(r"run_(\d+)_(main|valid_only|valid_links|invalid)$", callback_data)
                        if not m:
                            continue
                        run_id = int(m.group(1))
                        key = m.group(2)
                        run_payload = parse_runs.get((str(chat_id), run_id))
                        if run_payload and run_payload.get(key):
                            await send_results_txt_to_telegram(
                                session=session,
                                bot_token=bot_token,
                                chat_id=chat_id,
                                file_path=run_payload[key],
                                proxy=proxy,
                            )
                        continue

                message = upd.get("message") or {}
                text = (message.get("text") or "").strip()
                if not text:
                    continue
                user_message_id = message.get("message_id")

                chat_id = str((message.get("chat") or {}).get("id", ""))
                if not allow_any_chat and default_chat_id and chat_id != default_chat_id:
                    continue
                if chat_id not in all_users:
                    all_users.add(chat_id)
                    _save_user_sets()
                if chat_id in banned_users and str(chat_id) != str(admin_chat_id):
                    now = time.time()
                    if now - banned_prompt_ts.get(chat_id, 0) > 5:
                        banned_prompt_ts[chat_id] = now
                        await tg_send_text(session, bot_token, chat_id, "⛔ Доступ заблокирован администратором.", proxy=proxy)
                    continue
                if activation_required and chat_id not in activated_users:
                    activated_users = set(_read_text_lines(activated_path))
                    if chat_id in activated_users:
                        continue
                    cmd_probe = (text.strip().split()[0].lower() if text.strip() else "")
                    cmd_probe = cmd_probe.split("@", 1)[0]
                    if cmd_probe in {"/start", "/menu"}:
                        await tg_send_text(
                            session,
                            bot_token,
                            chat_id,
                            "🔐 Введи ключ активации (32 символа), чтобы пользоваться ботом.",
                            proxy=proxy,
                        )
                        continue
                    async with activation_lock:
                        ok, msg = _activate_chat_with_key(chat_id, text.strip(), keys_path, activated_path)
                        if ok:
                            activated_users.add(chat_id)
                    await tg_send_text(session, bot_token, chat_id, msg, proxy=proxy)
                    if ok:
                        await _send_menu(chat_id, "Меню парсера")
                    continue

                if str(chat_id) == str(admin_chat_id) and chat_id in admin_pending_action:
                    action = admin_pending_action.get(chat_id)
                    if action == "gen_custom":
                        cnt = parse_int_from_text(text)
                        if cnt is None or cnt <= 0:
                            await tg_send_text(session, bot_token, chat_id, "⚠️ Укажи число 1..500", proxy=proxy)
                            continue
                        created = _generate_access_keys(keys_path, cnt)
                        preview = "\n".join(f"<code>{k}</code>" for k in created[:50])
                        more = "" if len(created) <= 50 else f"\n... и еще {len(created) - 50}"
                        await tg_send_text(session, bot_token, chat_id, f"<b>🔑 Создано ключей:</b> <code>{len(created)}</code>\n{preview}{more}", proxy=proxy)
                        admin_pending_action.pop(chat_id, None)
                        continue
                    if action == "ban_user":
                        target = re.sub(r"[^\d-]", "", text.strip())
                        if not target:
                            await tg_send_text(session, bot_token, chat_id, "⚠️ Укажи корректный chat_id.", proxy=proxy)
                            continue
                        banned_users.add(target)
                        _save_user_sets()
                        admin_pending_action.pop(chat_id, None)
                        await tg_send_text(session, bot_token, chat_id, f"⛔ Забанен: <code>{target}</code>", proxy=proxy)
                        continue
                    if action == "unban_user":
                        target = re.sub(r"[^\d-]", "", text.strip())
                        if not target:
                            await tg_send_text(session, bot_token, chat_id, "⚠️ Укажи корректный chat_id.", proxy=proxy)
                            continue
                        banned_users.discard(target)
                        _save_user_sets()
                        admin_pending_action.pop(chat_id, None)
                        await tg_send_text(session, bot_token, chat_id, f"✅ Разбанен: <code>{target}</code>", proxy=proxy)
                        continue
                    if action == "broadcast":
                        sent = 0
                        failed = 0
                        for uid in sorted(all_users):
                            if uid in banned_users:
                                continue
                            mid = await tg_send_text(session, bot_token, uid, f"<b>📣 Рассылка</b>\n{text}", proxy=proxy)
                            if mid:
                                sent += 1
                            else:
                                failed += 1
                        admin_pending_action.pop(chat_id, None)
                        await tg_send_text(session, bot_token, chat_id, f"<b>Готово.</b>\nОтправлено: <code>{sent}</code>\nОшибок: <code>{failed}</code>", proxy=proxy)
                        continue

                normalized_text = text.strip().lower()
                if normalized_text in {"🛑 стоп парсинг", "стоп парсинг"}:
                    normalized_text = "/stop"
                if normalized_text in {"▶️ начать парсинг", "начать парсинг"}:
                    normalized_text = "/start_parse"
                if normalized_text in {"🚀 парсить", "парсить"}:
                    normalized_text = "/start_parse"
                if normalized_text in {"🔁 повторить последний запрос", "повторить последний запрос"}:
                    normalized_text = "/repeat_last"

                raw_cmd = normalized_text.split()[0].lower()
                cmd = raw_cmd.split("@", 1)[0]

                if chat_id in awaiting_filter_input and cmd not in {"/stop", "/start", "/menu"}:
                    kind = awaiting_filter_input.get(chat_id)
                    val = parse_int_from_text(text.strip())
                    if val is None:
                        await _send_menu(chat_id, "⚠️ Укажи число. Пример: 250 или -1", force_new=True)
                        continue
                    cfg = chat_filters.get(chat_id, _default_filters())
                    if kind in {"max_views", "max_items_sold"} and val < 0:
                        await _send_menu(chat_id, "⚠️ Значение должно быть >= 0", force_new=True)
                        continue
                    if kind in {"max_active_listings", "max_feedbacks"} and val < -1:
                        await _send_menu(chat_id, "⚠️ Для этого лимита используй число >=0 или -1", force_new=True)
                        continue
                    cfg[kind] = val
                    chat_filters[chat_id] = cfg
                    _save_runtime_settings()
                    awaiting_filter_input.pop(chat_id, None)
                    txt = "∞" if val < 0 else str(val)
                    label = "объявлений seller"
                    if kind == "max_views":
                        label = "просмотров"
                    elif kind == "max_items_sold":
                        label = "продаж seller"
                    elif kind == "max_feedbacks":
                        label = "комментариев seller"
                    if kind == "max_feedbacks":
                        await _send_menu(chat_id, f"✅ Лимит {label} обновлен: до {txt}")
                    else:
                        await _send_menu(chat_id, f"✅ Лимит {label} обновлен: {txt}")
                    await tg_delete_message(bot_token, chat_id, user_message_id, proxy=proxy)
                    continue

                if awaiting_count_chat_id == chat_id and cmd not in {"/stop", "/start_parse", "/start", "/menu"}:
                    count_value = parse_items_count_from_text(text.strip())
                    logging.info("Получен ввод количества из чата %s: '%s' -> %s", chat_id, text.strip(), count_value)
                    if count_value is not None:
                        await tg_delete_message(bot_token, chat_id, user_message_id, proxy=proxy)
                        fresh_mode = bool(awaiting_count_mode.get(chat_id, False))
                        await start_parser_for_chat(chat_id, count_value, fresh_mode=fresh_mode)
                        continue
                    await _send_menu(chat_id, "✍️ Укажи число, например: 10", force_new=True)
                    continue

                if cmd == "/start" or cmd == "/menu":
                    await _send_menu(chat_id, "Меню парсера", force_new=True)
                elif cmd == "/admin":
                    if str(chat_id) != str(admin_chat_id):
                        await tg_send_text(session, bot_token, chat_id, "⛔ Нет доступа к админ-панели.", proxy=proxy)
                    else:
                        await _send_admin_menu(chat_id, force_new=True)
                elif cmd == "/start_parse":
                    awaiting_count_chat_id = chat_id
                    awaiting_count_mode[chat_id] = False
                    await _send_count_prompt(chat_id, fresh_mode=False)
                elif cmd == "/repeat_last":
                    req = chat_last_requests.get(str(chat_id), {"count": last_requested_count, "fresh": last_requested_fresh})
                    await start_parser_for_chat(chat_id, int(req.get("count", last_requested_count)), fresh_mode=bool(req.get("fresh", last_requested_fresh)))
                elif cmd == "/fresh":
                    awaiting_count_chat_id = chat_id
                    awaiting_count_mode[chat_id] = True
                    await _send_count_prompt(chat_id, fresh_mode=True)
                elif cmd == "/parser":
                    if len((text or "").split()) < 2:
                        awaiting_count_chat_id = chat_id
                        awaiting_count_mode[chat_id] = False
                        await _send_count_prompt(chat_id, fresh_mode=False)
                        continue
                    items_count = parse_items_count_from_command(text)
                    await start_parser_for_chat(chat_id, items_count)
                elif cmd == "/stop":
                    if parser_task and not parser_task.done() and parser is not None:
                        parser.request_stop()
                        state = menu_message_state.get(chat_id, {})
                        msg_id = state.get("message_id")
                        is_photo = bool(state.get("is_photo"))
                        text_stop = "Stop requested. Finishing current cycle and preparing stats/files..."
                        if msg_id:
                            if is_photo:
                                await tg_edit_caption(
                                    bot_token,
                                    chat_id,
                                    msg_id,
                                    text_stop,
                                    proxy=proxy,
                                    reply_markup=tg_main_inline_keyboard(chat_country.get(chat_id, default_country), is_admin=(str(chat_id) == str(admin_chat_id))),
                                )
                            else:
                                await tg_edit_text(
                                    bot_token,
                                    chat_id,
                                    msg_id,
                                    text_stop,
                                    proxy=proxy,
                                    reply_markup=tg_main_inline_keyboard(chat_country.get(chat_id, default_country), is_admin=(str(chat_id) == str(admin_chat_id))),
                                )
                        else:
                            await tg_send_text(session, bot_token, chat_id, text_stop, proxy=proxy)
                    else:
                        await _send_menu(chat_id, "ℹ️ Парсер сейчас не запущен")
                else:
                    for entry in file_history.get(chat_id, []):
                        if text.strip() == entry["label"]:
                            await send_results_txt_to_telegram(
                                session=session,
                                bot_token=bot_token,
                                chat_id=chat_id,
                                file_path=entry["path"],
                                proxy=proxy,
                            )
                            break
    finally:
        if parser is not None:
            try:
                await parser.session.close()
            except Exception:
                pass
        try:
            await session.close()
        except Exception:
            pass
        try:
            if lock_fd is not None:
                os.close(lock_fd)
            if os.path.exists(bot_lock_path):
                os.remove(bot_lock_path)
        except Exception:
            pass


async def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    await command_mode_loop()


if __name__ == "__main__":
    asyncio.run(main())







