"""
Karrimor Alarm
--------------
Checks the Karrimor men's sale on sportsdirect.com and sends a Telegram
message (with product photo) when it finds an item that:
  * is at least MIN_DISCOUNT percent off the RRP
  * is in stock in size XXL (clothing) or EU 43 (shoes)
  * has not been reported before (or got cheaper since the last alert)

Settings come from environment variables (GitHub Secrets):
  TELEGRAM_TOKEN    - bot token from @BotFather
  TELEGRAM_CHAT_ID  - your chat id
Optional:
  MIN_DISCOUNT      - default 50
  MAX_PAGES         - listing pages to scan, default 8
  DEBUG             - "1" saves raw HTML into debug/ for troubleshooting
"""

import json
import os
import re
import sys
import time
from html import unescape
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from curl_cffi import requests as browser_requests  # looks like real Chrome to the shop

BASE = "https://www.sportsdirect.com"
LISTING_URLS = [
    BASE + "/sale/karrimor/mens",
]
STATE_FILE = Path(__file__).with_name("seen.json")
DEBUG_DIR = Path(__file__).with_name("debug")

MIN_DISCOUNT = float(os.getenv("MIN_DISCOUNT", "50"))
MAX_PAGES = int(os.getenv("MAX_PAGES", "8"))
DEBUG = os.getenv("DEBUG") == "1"

# Size patterns: clothing XXL and shoes EU 43
SIZE_PATTERNS = [
    re.compile(r"^\s*(XXL|2XL|XX\s*-?\s*Large)\s*$", re.I),
    re.compile(r"\b43\b"),            # e.g. "9 (43)", "EU 43", "43"
]

session = browser_requests.Session(impersonate="chrome")
session.headers.update({"Accept-Language": "en-GB,en;q=0.9"})


# ---------------------------------------------------------------- helpers
def get(url, tries=3):
    for attempt in range(1, tries + 1):
        try:
            r = session.get(url, timeout=45)
            r.raise_for_status()
            return r.text
        except Exception as e:
            print(f"[warn] {url} attempt {attempt}: {e}")
            if attempt == tries:
                raise
            time.sleep(5 * attempt)


def save_debug(name, html):
    if DEBUG:
        DEBUG_DIR.mkdir(exist_ok=True)
        (DEBUG_DIR / name).write_text(html, encoding="utf-8")


def to_float(s):
    try:
        return float(str(s).replace(",", "").replace("£", "").strip())
    except (TypeError, ValueError):
        return None


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


# ---------------------------------------------------------------- listing
PRODUCT_LINK = re.compile(r'href="(/[a-z0-9\-/]+-\d{6})(?:#colcode=(\d+))?"', re.I)


def collect_product_links():
    links = {}
    for base_url in LISTING_URLS:
        for page in range(1, MAX_PAGES + 1):
            url = base_url if page == 1 else f"{base_url}?dcp={page}"
            try:
                html = get(url)
            except Exception as e:
                print(f"[warn] listing {url}: {e}")
                break
            save_debug(f"listing_{page}.html", html)
            found = 0
            for path, colcode in PRODUCT_LINK.findall(unescape(html)):
                if not path.startswith("/karrimor-"):
                    continue
                full = BASE + path + (f"#colcode={colcode}" if colcode else "")
                key = colcode or path
                if key not in links:
                    links[key] = full
                    found += 1
            print(f"[info] {url}: {found} new links")
            if found == 0:
                break
            time.sleep(1.5)
    return links


# ---------------------------------------------------------------- product page
def find_jsonld_products(soup):
    out = []
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except json.JSONDecodeError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                t = item.get("@type")
                if t == "Product" or (isinstance(t, list) and "Product" in t):
                    out.append(item)
                stack.extend(v for v in item.values() if isinstance(v, (dict, list)))
            elif isinstance(item, list):
                stack.extend(item)
    return out


def offers_of(product):
    offers = product.get("offers") or []
    if isinstance(offers, dict):
        offers = offers.get("offers", [offers])
    return [o for o in offers if isinstance(o, dict)]


def size_label(offer, product_name):
    for key in ("size", "name", "description"):
        v = offer.get(key)
        if isinstance(v, str) and v.strip() and v.strip() != product_name:
            return v.strip()
    item = offer.get("itemOffered")
    if isinstance(item, dict):
        for key in ("size", "name"):
            if isinstance(item.get(key), str):
                return item[key].strip()
    return ""


def size_matches(label):
    return any(p.search(label) for p in SIZE_PATTERNS)


def in_stock(offer):
    return "InStock" in str(offer.get("availability", "InStock"))


def parse_product(url, html):
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)

    name = image = None
    price = None
    sizes_ok = []

    for prod in find_jsonld_products(soup):
        name = name or prod.get("name")
        img = prod.get("image")
        if isinstance(img, list):
            img = img[0] if img else None
        if isinstance(img, dict):
            img = img.get("url")
        image = image or img
        for o in offers_of(prod):
            p = to_float(o.get("price") or o.get("lowPrice"))
            if p is not None:
                price = p if price is None else min(price, p)
            label = size_label(o, prod.get("name", ""))
            if label and size_matches(label) and in_stock(o):
                sizes_ok.append(label)

    # Fallbacks from meta tags / visible text
    if not name:
        m = soup.find("meta", property="og:title")
        name = m["content"] if m else url
    if not image:
        m = soup.find("meta", property="og:image")
        image = m["content"] if m else None

    rrp = None
    m = re.search(r"RRP\s*£\s*([\d,]+(?:\.\d{1,2})?)", text)
    if m:
        rrp = to_float(m.group(1))

    if price is None:
        m = re.search(r"£\s*([\d,]+\.\d{2})", text)
        price = to_float(m.group(1)) if m else None

    # If JSON-LD had no per-size offers, look for size data in embedded JSON
    if not sizes_ok:
        for label, stock in re.findall(
            r'"(?:sizeName|size|displaySize)"\s*:\s*"([^"]{1,20})"[^{}]{0,200}?"(?:inStock|isInStock|available)"\s*:\s*(true|false)',
            html,
        ):
            if stock == "true" and size_matches(label):
                sizes_ok.append(label)

    return {
        "name": name,
        "image": image,
        "price": price,
        "rrp": rrp,
        "sizes": sorted(set(sizes_ok)),
    }


# ---------------------------------------------------------------- telegram
def send_telegram(item, url):
    token = os.environ["TELEGRAM_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    caption = (
        f"🔥 <b>{item['name']}</b>\n"
        f"💷 £{item['price']:.2f}  (RRP £{item['rrp']:.2f}, -{item['discount']:.0f}%)\n"
        f"📏 {', '.join(item['sizes'])}\n"
        f'<a href="{url}">اشتري الآن</a>'
    )
    api = f"https://api.telegram.org/bot{token}"
    if item.get("image"):
        r = requests.post(
            f"{api}/sendPhoto",
            data={"chat_id": chat_id, "photo": item["image"], "caption": caption, "parse_mode": "HTML"},
            timeout=30,
        )
        if r.ok:
            return
        print(f"[warn] sendPhoto failed: {r.text}")
    requests.post(
        f"{api}/sendMessage",
        data={"chat_id": chat_id, "text": caption, "parse_mode": "HTML"},
        timeout=30,
    ).raise_for_status()


# ---------------------------------------------------------------- main
def main():
    state = load_state()
    links = collect_product_links()
    print(f"[info] {len(links)} products in listing")
    if not links:
        print("[error] no products found - the site may block this runner or its layout changed")
        sys.exit(1)

    alerts = 0
    for key, url in links.items():
        try:
            html = get(url)
        except Exception as e:
            print(f"[warn] product {url}: {e}")
            continue
        save_debug(f"product_{key}.html", html)
        item = parse_product(url, html)
        time.sleep(1.0)

        if not item["price"] or not item["rrp"] or item["rrp"] <= item["price"]:
            continue
        item["discount"] = (1 - item["price"] / item["rrp"]) * 100
        if item["discount"] < MIN_DISCOUNT or not item["sizes"]:
            continue

        last = state.get(key)
        if last is not None and item["price"] >= last:
            continue  # already reported at this price

        print(f"[alert] {item['name']} £{item['price']} -{item['discount']:.0f}% {item['sizes']}")
        send_telegram(item, url)
        state[key] = item["price"]
        alerts += 1

    save_state(state)
    print(f"[info] done, {alerts} alert(s) sent")


if __name__ == "__main__":
    main()
