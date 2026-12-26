"""Scan Indian Steam discounts and Epic Games giveaways for Keqing Deals."""
import argparse
import hashlib
import http.client
import json
import math
import os
import re
import time
import unicodedata
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit
from uuid import uuid4


STEAM_SEARCH = "https://store.steampowered.com/search/results/"
STEAM_ITEMS = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
EPIC_PROMOTIONS = "https://store-site-backend-static.ak.epicgames.com/freeGamesPromotions"
EPIC_CATALOG = "https://store.epicgames.com/graphql"
EPIC_CATALOG_PAGE_SIZE = 50
EPIC_CATALOG_MAX_PAGES = 8
EPIC_CATALOG_QUERY = """
query FreeBaseGames($country: String!, $start: Int!, $count: Int!) {
  Catalog {
    searchStore(country: $country, allowCountries: $country, locale: "en-US",
      category: "games/edition/base", comingSoon: false, freeGame: true, onSale: true,
      sortBy: "title", sortDir: "ASC", start: $start, count: $count) {
      paging { total }
      elements {
        id namespace title offerType effectiveDate productSlug urlSlug
        catalogNs { mappings(pageType: "productHome") { pageSlug } }
        offerMappings { pageSlug pageType }
        categories { path }
        keyImages { type url }
        price(country: $country) {
          totalPrice { originalPrice discountPrice voucherDiscount currencyCode currencyInfo { decimals } }
          lineOffers {
            appliedRules { startDate endDate discountSetting { discountType discountPercentage } }
          }
        }
      }
    }
  }
}
"""
DISCORD = "https://discord.com/api/v10"
DEFAULT_MIN_RATING = 7  # Steam's overall score for Positive.
MIN_RATINGS = {0, 6, 7, 8, 9}
STEAM_REVIEW_LABELS = (
    "", "Overwhelmingly Negative", "Very Negative", "Negative", "Mostly Negative", "Mixed",
    "Mostly Positive", "Positive", "Very Positive", "Overwhelmingly Positive",
)
SNOWFLAKE = re.compile(r"\d{17,20}", re.ASCII)
INR_PRICE = re.compile(
    r"(?:₹|INR)\s*([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3})"
    r"(\.[0-9]{1,2})?",
    re.I,
)


class ScanError(RuntimeError):
    """A scanner error that is safe to report in Actions logs."""


class ResponseError(ScanError):
    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class ReviewSummary:
    score: int | None
    label: str
    percent: int | None
    count: int | None

    def display(self):
        parts = [self.label] if self.label else []
        if self.percent is not None:
            parts.append(f"{self.percent}% positive")
        if self.count is not None:
            parts.append(f"{self.count:,} {'review' if self.count == 1 else 'reviews'}")
        return " · ".join(parts)


@dataclass(frozen=True)
class RegionalPrice:
    current: str
    original: str = ""
    discount: int | None = None
    ends: int | None = None

    def display(self, show_discount=False):
        sale = f"~~{self.original}~~ → " if self.original else ""
        discount = f" ({self.discount}% off)" if show_discount else ""
        return f"{sale}**{self.current}**{discount}"


def announcement(title, url, store, color, label, india, us, ends, image, reviews="", *, price_fields=None):
    def field(name, value, inline=False):
        return {"name": name, "value": value, "inline": inline}

    different_discounts = (
        india is not None and us is not None and india.discount is not None
        and us.discount is not None and india.discount != us.discount
    )
    fields = price_fields if price_fields is not None else [
        field("India (INR)", india.display(different_discounts) if india else "Unavailable", True),
        field("United States (USD)", us.display(different_discounts) if us else "Unavailable", True),
    ]
    if reviews:
        fields.append(field("Steam reviews", reviews))
    expiration = f"<t:{ends}:F> (<t:{ends}:R>)" if ends else "Unavailable"
    if us and us.ends and us.ends != ends:
        expiration = f"India · {expiration}\nUnited States · <t:{us.ends}:F> (<t:{us.ends}:R>)"
    fields.extend([field("Offer ends", expiration), field("Official store", f"[View on {store}]({url})")])
    embed = {"title": title[:256], "url": url, "color": color, "description": f"**{label}**", "fields": fields}
    if image:
        embed["image"] = {"url": image}
    return embed


@dataclass(frozen=True)
class Deal:
    app: str
    title: str
    discount: int
    original: str
    final: str
    cents: int
    image: str = ""
    ends: int = 0
    reviews: ReviewSummary | None = None
    package: int | None = None
    us_price: RegionalPrice | None = None

    @property
    def key(self):
        return f"{self.app}:{self.ends}" if self.ends else self.legacy

    @property
    def legacy(self):
        return f"{self.app}:{self.discount}:{self.cents}"

    def record(self):
        return {"id": self.app, "end": self.ends, "legacy": self.legacy}

    def embed(self):
        return announcement(
            self.title, f"https://store.steampowered.com/app/{self.app}/", "Steam", 0x1B9BF0,
            f"-{self.discount}%", RegionalPrice(self.final, self.original, self.discount),
            self.us_price, self.ends, self.image, self.reviews.display() if self.reviews else "",
        )


def normalize(s):
    return " ".join("".join(" " if c.isspace() else c for c in s
                           if c.isspace() or unicodedata.category(c) not in {"Cc", "Cs"}).split())


def inr(s):
    """Reject other currencies instead of converting or mislabeling them."""
    m = INR_PRICE.fullmatch(normalize(s)) if len(s) <= 32 else None
    if m:
        return int(Decimal(m[1].replace(",", "") + (m[2] or "")) * 100)
    return None


def format_inr(minor, decimals=2):
    major, fractional = divmod(minor, 10 ** decimals)
    digits = str(major)
    tail = digits[-3:]
    digits = digits[:-3]
    while digits:
        tail = digits[-2:] + "," + tail
        digits = digits[:-2]
    return "₹" + tail + (f".{fractional:0{decimals}d}" if fractional else "")


def format_usd(minor, decimals=2):
    major, fractional = divmod(minor, 10 ** decimals)
    return f"${major:,}" + (f".{fractional:0{decimals}d}" if fractional else "")


def web_url(value):
    if not isinstance(value, str) or len(value) > 2048 or re.search(r"[\s\\]", value):
        return None
    try:
        url = urlsplit(value)
        if url.username is None and url.password is None and url.port != 0:
            return url
    except ValueError:
        pass
    return None


class SteamParser(HTMLParser):
    targets = {
        "title": "title",
        "discount_pct": "discount",
        "discount_original_price": "original",
        "discount_final_price": "final",
    }

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.deals = []
        self.row = None
        self.stack = []
        self.void = {"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = set((a.get("class") or "").split())
        if tag == "a" and "search_result_row" in classes:
            url = web_url(a.get("href"))
            m = re.match(r"^/app/([1-9][0-9]{0,9})(?:/|$)", url.path) if url else None
            self.row = None
            if m and url.hostname in (None, "store.steampowered.com"):
                self.row = {"app": m[1], "title": "", "discount": "", "original": "", "final": "", "image": ""}
            self.stack = []
            return
        if self.row is None:
            return
        if tag == "img" and not self.row["image"]:
            u = web_url(a.get("src"))
            if u and u.scheme == "https" and u.hostname and u.hostname.endswith(
                (".steamstatic.com", ".akamaihd.net", ".steampowered.com")
            ):
                self.row["image"] = a["src"]
        if tag not in self.void:
            target = next((self.targets[c] for c in classes if c in self.targets), None)
            self.stack.append((tag, target))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.void:
            self.handle_endtag(tag)

    def handle_data(self, data):
        if self.row is not None:
            target = next((target for _, target in reversed(self.stack) if target), None)
            if target:
                self.row[target] += data

    def handle_endtag(self, tag):
        if self.row is None:
            return
        if tag == "a":
            self.finish()
            self.row = None
            self.stack = []
            return
        for i in range(len(self.stack)-1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def finish(self):
        r = self.row
        title = normalize(r["title"])
        m = re.fullmatch(r"[-−]?(\d{1,3})%", normalize(r["discount"]))
        original, final = normalize(r["original"]), normalize(r["final"])
        old, new = inr(original), inr(final)
        if m and int(m[1]) == 100 and final.lower() in ("free", "free to play"):
            new, final = 0, "₹0"
        if not title or not m or old is None or new is None or old <= new:
            return
        discount = int(m[1])
        if not 1 <= discount <= 100:
            return
        self.deals.append(Deal(r["app"], title, discount, original, final, new, r["image"]))


def parse_deals(html):
    parser = SteamParser()
    parser.feed(html)
    parser.close()
    return parser.deals


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def reject_non_json_number(_value):
    raise ValueError("Non-JSON number")


def response_info(response, body, endpoint):
    media_type = response.headers.get_content_type()
    if not re.fullmatch(r"[a-z0-9.+-]{1,60}/[a-z0-9.+-]{1,60}", media_type):
        media_type = "unknown"
    if "Content-Type" not in response.headers:
        media_type = "missing"

    front = body[:512].strip().lower()
    location = web_url(response.headers.get("Location"))
    if location and (
        (location.hostname or "").endswith(".cloudflareaccess.com") or "/cdn-cgi/access/" in location.path
    ):
        detail = "Cloudflare Access login redirect"
    elif response.headers.get("cf-mitigated") == "challenge":
        detail = "Cloudflare challenge"
    elif 300 <= response.status < 400:
        detail = "redirect blocked; use the final HTTPS origin"
    elif not front:
        detail = "empty response body"
    elif media_type == "text/html" or front.startswith((b"<!doctype html", b"<html", b"<head")):
        detail = "HTML response; check Worker routing, Cloudflare Access, or an upstream error page"
    elif endpoint.startswith("Worker ") and response.status == 403 and front == b'{"error":"forbidden"}':
        detail = "Worker rejected authentication; compare the existing scan secret on both services"
    elif endpoint.startswith("Worker ") and response.status in (500, 503):
        detail = "Worker settings or D1 unavailable; check the binding, migrations, and Worker logs"
    else:
        detail = "unexpected or malformed response"
    return f"{endpoint}: HTTP {response.status} ({media_type}); {detail}."


def retry_delay(headers, body, default):
    delays = [headers.get("Retry-After")]
    try:
        data = json.loads(body)
        if isinstance(data, dict):
            delays.append(data.get("retry_after"))
    except (ValueError, UnicodeError):
        pass

    for value in delays:
        try:
            seconds = float(value)
            if math.isfinite(seconds) and seconds >= 0:
                return max(seconds, 0.25)
        except (ValueError, TypeError):
            pass
        if isinstance(value, str):
            try:
                return max(parsedate_to_datetime(value).timestamp() - time.time(), 0.25)
            except (ValueError, OverflowError, OSError):
                pass
    return default


def request_json(url, *, endpoint, data=None, headers=None, retry_safe=True):
    headers = {"User-Agent": "KeqingDeals/2.0", "Accept": "application/json", **(headers or {})}
    body = None if data is None else json.dumps(data).encode("utf-8")
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method="GET" if body is None else "POST")
    opener = urllib.request.build_opener(NoRedirect())
    for attempt in range(3):
        try:
            with opener.open(request, timeout=8) as response:
                raw = response.read(3_000_001)
                if len(raw) > 3_000_000:
                    raise ResponseError(f"{endpoint}: HTTP {response.status}; JSON response exceeded 3 MB.", response.status)
                media_type = response.headers.get_content_type()
                if media_type != "application/json" and not media_type.endswith("+json"):
                    raise ResponseError(response_info(response, raw, endpoint), response.status)
                try:
                    result = json.loads(raw, parse_constant=reject_non_json_number)
                except (ValueError, UnicodeError, RecursionError):
                    raise ResponseError(response_info(response, raw, endpoint), response.status) from None
                if not isinstance(result, dict):
                    raise ResponseError(
                        f"{endpoint}: HTTP {response.status} ({media_type}); expected a JSON object.", response.status,
                    )
                return result
        except urllib.error.HTTPError as error:
            with error:
                try:
                    raw = error.read(8192)
                except (OSError, http.client.HTTPException):
                    raw = b""
                safe_status = error.code in {408, 425, 500, 502, 503, 504} and retry_safe
                delay = retry_delay(error.headers, raw, default=2 ** attempt)
                if attempt < 2 and (error.code == 429 or safe_status) and delay <= 15:
                    print(f"{endpoint}: HTTP {error.code}; retrying in {delay:g}s.")
                    time.sleep(delay)
                    continue
                message = response_info(error, raw, endpoint)
                if error.code == 429:
                    message += " Rate limited; retry at the next scan."
                raise ResponseError(message, error.code) from None
        except (OSError, http.client.HTTPException) as error:
            if retry_safe and attempt < 2:
                print(f"{endpoint}: network failure; retrying.")
                time.sleep(0.5 * (2 ** attempt))
                continue
            raise ResponseError(f"{endpoint}: network request failed ({type(error).__name__}).", None) from None


def steam_reviews(item):
    reviews = item.get("reviews")
    overall = reviews.get("summary_filtered") if isinstance(reviews, dict) else None
    if not isinstance(overall, dict):
        return None
    count = overall.get("review_count")
    if type(count) is int and count == 0:
        return None
    percent = overall.get("percent_positive")
    score = overall.get("review_score")
    label = overall.get("review_score_label")
    label = normalize(label)[:100] if isinstance(label, str) else ""
    if type(score) is not int or not 1 <= score <= 9:
        score = STEAM_REVIEW_LABELS.index(label) if label in STEAM_REVIEW_LABELS else 0
    return ReviewSummary(
        score or None,
        label or STEAM_REVIEW_LABELS[score],
        percent if type(percent) is int and 0 <= percent <= 100 else None,
        count if type(count) is int and count > 0 else None,
    )


def steam_expiry(option, now):
    windows = option.get("active_discounts")
    return max((
        window["discount_end_date"] for window in windows if isinstance(window, dict)
        and type(window.get("discount_end_date")) is int and window["discount_end_date"] > now
    ), default=None) if isinstance(windows, list) else None


def steam_artwork(item, app):
    assets = item.get("assets")
    if not isinstance(assets, dict):
        return ""
    for key in ("main_capsule_2x", "main_capsule", "header_2x", "header"):
        filename = assets.get(key)
        if isinstance(filename, str) and re.fullmatch(r"(?:[a-f0-9]{40}/)?[a-zA-Z0-9_]+\.jpg", filename):
            return f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{app}/{filename}"
    return ""


def confirm_steam(deal, item, now):
    if item.get("success") != 1 or item.get("visible") is not True or item.get("type", 0) != 0:
        return None
    option = item.get("best_purchase_option")
    if not isinstance(option, dict) or not option.get("packageid") or option.get("must_purchase_as_set"):
        return None
    discount = option.get("discount_pct")
    original = option.get("formatted_original_price")
    final = option.get("formatted_final_price")
    if type(discount) is not int or not 1 <= discount <= 100 or not isinstance(original, str):
        return None
    old = inr(original)
    new = inr(final) if isinstance(final, str) else None
    if discount == 100 and option.get("final_price_in_cents") in (0, "0") and new is None:
        new = 0
    ends = steam_expiry(option, now)
    if not ends or old is None or new is None or old <= new:
        return None
    return replace(
        deal, discount=discount, original=format_inr(old), final=format_inr(new),
        cents=new, ends=ends, reviews=steam_reviews(item), package=option["packageid"],
        image=steam_artwork(item, deal.app) or deal.image,
    )


def steam_items(ids, country, **data_request):
    request = {
        "ids": [{"appid": int(app)} for app in ids],
        "context": {"language": "english", "country_code": country, "steam_realm": 1},
        "data_request": data_request,
    }
    params = urlencode({"input_json": json.dumps(request, separators=(",", ":"))})
    endpoint = f"Steam {country} sale details"
    result = request_json(STEAM_ITEMS + "?" + params, endpoint=endpoint)
    payload = result.get("response")
    items = payload.get("store_items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ScanError(f"{endpoint}: store_items missing.")
    return {
        str(item["appid"]): item for item in items
        if isinstance(item, dict) and type(item.get("appid")) is int
    }


def steam_us_price(deal, item, now):
    if deal.package is None or item.get("success") != 1 or item.get("visible") is not True:
        return None
    options = item.get("purchase_options")
    options = options if isinstance(options, list) else []
    for option in [item.get("best_purchase_option"), *options]:
        if not isinstance(option, dict) or option.get("packageid") != deal.package or option.get("must_purchase_as_set"):
            continue
        final = option.get("formatted_final_price")
        original = option.get("formatted_original_price")
        usd = r"\$(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]{2})?"
        discount = option.get("discount_pct", 0)
        if type(discount) is not int or not 0 <= discount <= 100:
            continue
        verified_original = original if isinstance(original, str) and re.fullmatch(usd, original) else ""
        if discount == 100 and verified_original and option.get("final_price_in_cents") in (0, "0"):
            final = "$0"
        if not isinstance(final, str) or not re.fullmatch(usd, final):
            continue
        return RegionalPrice(final, verified_original if discount and verified_original != final else "",
                             discount, steam_expiry(option, now) if discount else None)
    return None


def with_steam_us_prices(deals):
    if not deals:
        return deals
    try:
        items = steam_items([deal.app for deal in deals], "US", include_all_purchase_options=True)
    except ScanError as error:
        print(f"Steam US prices unavailable. {error}")
        return deals
    now = int(time.time())
    return [replace(deal, us_price=steam_us_price(deal, items.get(deal.app, {}), now)) for deal in deals]


def scan_steam(pages=5):
    search_hits = {}
    page_size = 50
    for page in range(pages):
        start = page * page_size
        params = urlencode({
            "query": "", "start": start, "count": page_size, "specials": 1, "category1": 998,
            "hidef2p": 1, "infinite": 1, "cc": "in", "l": "english",
        })
        result = request_json(STEAM_SEARCH + "?" + params, endpoint=f"Steam search page {page + 1}")
        html = result.get("results_html")
        if not isinstance(html, str) or result.get("success", 1) != 1:
            raise ScanError("Steam search: results_html missing or the response reported a failure.")
        if "start" in result and result["start"] not in (start, str(start)):
            raise ScanError("Steam search: pagination offset did not match the requested page.")
        total = result.get("total_count")
        if type(total) is int and total > start and "search_result_row" not in html:
            raise ScanError("Steam search: results were reported, but the response contained no search rows.")
        for deal in parse_deals(html):
            search_hits[deal.app] = deal
        if not html.strip() or (type(total) is int and start + page_size >= total):
            break
        if page + 1 < pages:
            time.sleep(0.25)

    confirmed = []
    app_ids = list(search_hits)
    for offset in range(0, len(app_ids), page_size):
        ids = app_ids[offset:offset + page_size]
        items = steam_items(ids, "IN", include_reviews=True, include_assets=True)
        now = int(time.time())
        for app in ids:
            if app in items:
                deal = confirm_steam(search_hits[app], items[app], now)
                if deal:
                    confirmed.append(deal)
        if offset + page_size < len(app_ids):
            time.sleep(0.25)
    print(f"Steam: {len(confirmed)} current dated INR discounts from {len(search_hits)} indexed search offers.")
    return confirmed


@dataclass(frozen=True)
class Giveaway:
    offer_id: str
    title: str
    url: str
    starts: int
    ends: int
    price: RegionalPrice | None = None
    us_price: RegionalPrice | None = None
    image: str = ""

    @property
    def key(self):
        return f"{self.offer_id}:{self.starts}"

    def record(self):
        return {"id": self.offer_id, "start": self.starts, "end": self.ends}

    def embed(self):
        original = self.price.original if self.price else ""
        return announcement(
            self.title, self.url, "Epic Games Store", 0x673AB7, "FREE TO KEEP",
            self.price, self.us_price, self.ends, self.image,
            price_fields=[{"name": "Price", "value": (f"~~{original}~~ " if original else "") + "**FREE**", "inline": False}],
        )


def epic_timestamp(value):
    if isinstance(value, str):
        try:
            date = datetime.fromisoformat(value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else ""))
            if date.tzinfo is not None:
                return int(date.timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    return 0


def epic_window(game, now, catalog=False):
    promotions = game.get("promotions")
    if catalog:
        price = game.get("price")
        groups = price.get("lineOffers") if isinstance(price, dict) else None
    else:
        groups = promotions.get("promotionalOffers") if isinstance(promotions, dict) else None
    windows = []
    for group in groups if isinstance(groups, list) else []:
        offers = group.get("appliedRules" if catalog else "promotionalOffers") if isinstance(group, dict) else None
        for offer in offers if isinstance(offers, list) else []:
            setting = offer.get("discountSetting") if isinstance(offer, dict) else None
            if not isinstance(setting, dict) or setting.get("discountType") != "PERCENTAGE":
                continue
            percentage = setting.get("discountPercentage")
            if type(percentage) is not int or percentage != 0:
                continue
            start, end = epic_timestamp(offer.get("startDate")), epic_timestamp(offer.get("endDate"))
            if 0 < start <= now < end:
                windows.append((start, end))
    return (min(start for start, _ in windows), max(end for _, end in windows)) if windows else None


def epic_slug(game):
    catalog = game.get("catalogNs")
    sources = [catalog.get("mappings") if isinstance(catalog, dict) else None, game.get("offerMappings")]
    slugs = [game.get("productSlug")]
    for source in sources:
        if isinstance(source, list):
            slugs.extend(mapping.get("pageSlug") for mapping in source if isinstance(mapping, dict))
    slugs.append(game.get("urlSlug"))
    for value in slugs:
        if isinstance(value, str):
            slug = value.strip("/").removesuffix("/home")
            if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,199}", slug) and not re.search(r"mystery-?game", slug, re.I):
                return slug.lower()
    return None


def epic_image(game):
    images = game.get("keyImages")
    if not isinstance(images, list):
        return ""
    by_type = {}
    for image in images:
        if not isinstance(image, dict) or not isinstance(image.get("type"), str):
            continue
        url = web_url(image.get("url"))
        if url and url.scheme == "https" and url.hostname and url.hostname.endswith(
            (".epicgames.com", ".epicgamescdn.com", ".unrealengine.com")
        ):
            by_type[image["type"]] = image["url"]
    for kind in ("OfferImageWide", "DieselStoreFrontWide"):
        if kind in by_type:
            return by_type[kind]
    return ""


def parse_epic(game, now, country="IN", *, catalog=False):
    if not isinstance(game, dict) or game.get("offerType") not in ("BASE_GAME", "EDITION", "OTHERS"):
        return None
    title = game.get("title")
    if not isinstance(title, str) or not (title := normalize(title)):
        return None
    if re.search(r"\bmystery\s+(?:game|giveaway)\b|\bfree[ -](?:weekend|trial)\b|\b(?:demo|trial)$", title, re.I):
        return None
    categories = game.get("categories")
    paths = {
        entry["path"].lower() for entry in categories
        if isinstance(entry, dict) and isinstance(entry.get("path"), str)
    } if isinstance(categories, list) else set()
    if not any(path == "games" or path.startswith("games/") for path in paths):
        return None
    if catalog:
        if game["offerType"] != "BASE_GAME" or "games/edition/base" not in paths:
            return None
        if epic_timestamp(game.get("effectiveDate")) > now:
            return None
    elif not any(path == "freegames" or path.startswith("freegames/") for path in paths):
        return None
    labels = {part for path in paths for part in re.split(r"[/_-]", path)}
    if labels & {"demo", "demos", "trial", "trials", "weekend", "addons", "dlc", "freegame", "freetoplay"}:
        return None

    window = epic_window(game, now, catalog)
    slug = epic_slug(game)
    namespace, offer = game.get("namespace"), game.get("id")
    if not window or not slug or not all(isinstance(value, str) and value for value in (namespace, offer)):
        return None

    price = game.get("price")
    total = price.get("totalPrice") if isinstance(price, dict) else None
    total = total if isinstance(total, dict) else {}
    discounted = total.get("discountPrice")
    if discounted is not None and (type(discounted) is not int or discounted != 0):
        return None
    original = total.get("originalPrice")
    code, formatter = ("INR", format_inr) if country == "IN" else ("USD", format_usd)
    if catalog and (type(original) is not int or original <= 0 or discounted != 0
                    or total.get("currencyCode") != code or total.get("voucherDiscount", 0) != 0):
        return None
    if type(original) is int and original == 0 and "freegames/vaulted" not in paths:
        return None
    if type(original) is int and original < 0:
        return None
    currency = total.get("currencyInfo")
    decimals = currency.get("decimals", 2) if isinstance(currency, dict) else 2
    regional_price = None
    if total.get("currencyCode") == code and discounted == 0:
        original_price = ""
        if type(original) is int and original > 0 and type(decimals) is int and 0 <= decimals <= 3:
            original_price = formatter(original, decimals)
        regional_price = RegionalPrice(formatter(0), original_price, ends=window[1])
    offer_id = hashlib.sha256(json.dumps([namespace, offer]).encode()).hexdigest()[:32]
    return Giveaway(
        offer_id, title, "https://store.epicgames.com/en-US/p/" + slug, *window,
        price=regional_price, image=epic_image(game),
    )


def epic_offers(country):
    params = urlencode({"locale": "en-US", "country": country, "allowCountries": country})
    result = request_json(EPIC_PROMOTIONS + "?" + params, endpoint=f"Epic Games {country} promotions")
    entries = result
    for key in ("data", "Catalog", "searchStore", "elements"):
        entries = entries.get(key) if isinstance(entries, dict) else None
    if not isinstance(entries, list) or result.get("errors"):
        raise ScanError(f"Epic Games {country} promotions: expected a catalog of offers.")
    now = int(time.time())
    giveaways = {}
    ids = set()
    for entry in entries:
        offer = parse_epic(entry, now, country)
        if not offer:
            continue
        key = offer.url if country == "IN" else offer.offer_id
        if offer.offer_id not in ids and key not in giveaways:
            ids.add(offer.offer_id)
            giveaways[key] = offer
    print(f"Epic Games {country}: {len(giveaways)} active free-to-keep giveaways from {len(entries)} catalog entries.")
    return sorted(giveaways.values(), key=lambda offer: (offer.ends, offer.title))


def epic_catalog_offers(country):
    offers = []
    now = int(time.time())
    for page in range(EPIC_CATALOG_MAX_PAGES):
        start = page * EPIC_CATALOG_PAGE_SIZE
        params = urlencode({
            "query": " ".join(EPIC_CATALOG_QUERY.split()),
            "variables": json.dumps({"country": country, "start": start, "count": EPIC_CATALOG_PAGE_SIZE}),
        })
        endpoint = f"Epic Games {country} catalog page {page + 1}"
        result = request_json(EPIC_CATALOG + "?" + params, endpoint=endpoint)
        search = result
        for key in ("data", "Catalog", "searchStore"):
            search = search.get(key) if isinstance(search, dict) else None
        entries = search.get("elements") if isinstance(search, dict) else None
        paging = search.get("paging") if isinstance(search, dict) else None
        total = paging.get("total") if isinstance(paging, dict) else None
        if result.get("errors") or not isinstance(entries, list) or type(total) is not int or total < 0:
            raise ScanError(f"{endpoint}: expected catalog offers and a result count.")
        for entry in entries:
            if offer := parse_epic(entry, now, country, catalog=True):
                offers.append(offer)
        if start + EPIC_CATALOG_PAGE_SIZE >= total:
            break
        if not entries:
            raise ScanError(f"{endpoint}: empty page before the end of catalog results.")
    else:
        print(f"Epic Games {country}: catalog search reached its page limit.")
    print(f"Epic Games {country}: {len(offers)} verified temporary free base-game offers from the catalog.")
    return offers


def discover_epic(country):
    by_id = {}
    succeeded = False
    for source in (epic_offers, epic_catalog_offers):
        try:
            offers = source(country)
        except ScanError as error:
            print(f"Epic Games {country}: {error}")
            continue
        succeeded = True
        for offer in offers:
            existing = by_id.get(offer.offer_id)
            if existing:
                price = existing.price
                if offer.price and offer.price.original and (not price or not price.original):
                    price = replace(offer.price, ends=existing.ends)
                by_id[offer.offer_id] = replace(existing, price=price, image=existing.image or offer.image)
            else:
                by_id[offer.offer_id] = offer
    if not succeeded:
        raise ScanError(f"Epic Games {country}: both discovery sources failed.")

    offers = by_id.values()
    if country == "IN":
        by_url = {}
        for offer in offers:
            by_url.setdefault(offer.url, offer)
        offers = by_url.values()
    return sorted(offers, key=lambda offer: (offer.ends, offer.title))


def scan_epic():
    return discover_epic("IN")


def with_epic_us_prices(offers):
    if not offers:
        return offers
    try:
        us_prices = {offer.offer_id: offer.price for offer in discover_epic("US")}
    except ScanError as error:
        print(f"Epic Games US prices unavailable. {error}")
        return offers
    return [replace(offer, us_price=us_prices.get(offer.offer_id)) for offer in offers]


def select_deals(deals, threshold, seen, maximum, min_rating=DEFAULT_MIN_RATING):
    return sorted(
        (
            deal for deal in deals
            if (threshold is None or deal.discount >= threshold)
            and (min_rating == 0 or (
                deal.reviews is not None and deal.reviews.score is not None and deal.reviews.score >= min_rating
            ))
            and deal.key not in seen
        ),
        key=lambda deal: (-deal.discount, deal.cents, deal.app),
    )[:maximum]


def credential(name):
    value = os.environ.get(name)
    if not value or re.search(r"[^\x21-\x7e]", value):
        raise ScanError(f"{name} is missing or contains whitespace or invalid characters.")
    return value


def worker_client():
    worker = web_url(os.environ.get("WORKER_URL", "").strip())
    if not worker or worker.scheme != "https" or not worker.hostname or (
        worker.path not in ("", "/") or worker.query or worker.fragment
    ):
        raise ScanError("WORKER_URL must be the Worker HTTPS origin, without /interactions, a query, or a fragment.")
    secret = credential("SCAN_SECRET")

    def internal(path, data=None):
        return request_json(
            f"https://{worker.netloc}/internal/{path}", endpoint="Worker /internal/" + path,
            data=data, headers={"Authorization": "Bearer " + secret},
        )

    return internal


def load_settings(internal, require_epic=True):
    config = internal("config")
    steam = {key: config.get(key) for key in ("channel", "discount", "enabled", "max_posts")}
    steam["min_rating"] = config.get("min_rating", DEFAULT_MIN_RATING)
    epic = config.get("epic")

    def valid(settings):
        return isinstance(settings, dict) and {"enabled", "channel"} <= settings.keys() and (
            type(settings["enabled"]) is int and settings["enabled"] in (0, 1)
        ) and (settings["channel"] is None or (
            isinstance(settings["channel"], str) and SNOWFLAKE.fullmatch(settings["channel"])
        ))

    if not valid(steam) or type(steam["discount"]) is not int or not 1 <= steam["discount"] <= 100 or (
        type(steam["max_posts"]) is not int or not 1 <= steam["max_posts"] <= 10
    ):
        raise ScanError("Worker /internal/config: JSON did not contain valid Steam settings.")
    if type(steam["min_rating"]) is not int or steam["min_rating"] not in MIN_RATINGS:
        raise ScanError("Worker /internal/config: invalid Steam minimum review rating.")
    if (require_epic or epic is not None) and not valid(epic):
        raise ScanError("Worker /internal/config: Epic settings missing or invalid; apply D1 migrations and deploy the updated Worker.")
    return {"steam": steam, "epic": epic}


def offer_state(internal, platform, offers, observe):
    seen = set()
    for offset in range(0, len(offers), 500):
        group = offers[offset:offset + 500]
        result = internal("offers/seen", {
            "platform": platform, "offers": [offer.record() for offer in group], "observe": observe,
        })
        keys = result.get("seen")
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            raise ScanError("Worker /internal/offers/seen: expected a list of offer keys.")
        seen.update(keys)
    return seen


def post_offer(internal, platform, offer, channel, token):
    reservation = {"platform": platform, "offer": offer.record(), "reservation": uuid4().hex}
    claimed = internal("offers/claim", reservation).get("claimed")
    if type(claimed) is not bool:
        raise ScanError("Worker /internal/offers/claim: expected a reservation result.")
    if not claimed:
        return False
    if offer.ends <= time.time():
        internal("offers/release", reservation)
        return False

    nonce = hashlib.sha256(f"{platform}:{offer.key}:{channel}".encode()).hexdigest()[:24]
    try:
        request_json(
            f"{DISCORD}/channels/{channel}/messages", endpoint="Discord create message",
            headers={"Authorization": "Bot " + token}, retry_safe=False,
            data={
                "embeds": [offer.embed()], "allowed_mentions": {"parse": []},
                "nonce": nonce, "enforce_nonce": True,
            },
        )
    except ResponseError as error:
        if error.status is not None and 400 <= error.status < 500 and error.status != 408:
            internal("offers/release", reservation)
            raise
        raise ScanError(f"{error} Delivery is uncertain; the offer remains reserved to prevent a duplicate.") from None
    return True


def scan_platform(platform, settings, internal, token, dry_run):
    label = "Steam" if platform == "steam" else "Epic Games"
    if not dry_run and (not settings["enabled"] or not settings["channel"]):
        print(f"{label}: paused or channel not selected.")
        return
    offers = scan_steam() if platform == "steam" else scan_epic()
    seen = offer_state(internal, platform, offers, observe=not dry_run) if internal else set()
    if platform == "steam":
        selected = select_deals(offers, settings["discount"], seen, len(offers), settings["min_rating"])
        maximum = settings["max_posts"]
    else:
        selected = [offer for offer in offers if offer.key not in seen]
        maximum = len(selected)

    if dry_run:
        preview = selected[:maximum]
        if platform == "steam":
            preview = with_steam_us_prices(preview)
        else:
            preview = with_epic_us_prices(preview)
        print(f"{label}: {len(preview)} eligible new offers in dry-run mode.")
        for offer in preview:
            value = f"-{offer.discount}% | {offer.original} → {offer.final}" if platform == "steam" else (
                datetime.fromtimestamp(offer.ends, timezone.utc).strftime("free to keep until %Y-%m-%d %H:%M UTC")
            )
            if platform == "steam":
                summary = offer.reviews.display() if offer.reviews else ""
                value += " | Steam reviews: " + (summary or "unavailable")
                prices = offer.embed()["fields"][:2]
            else:
                prices = [
                    {"name": name, "value": price.display() if price else "Unavailable"}
                    for name, price in (("India (INR)", offer.price), ("United States (USD)", offer.us_price))
                ]
            value += "".join(f" | {price['name']}: {price['value'].replace('**', '').replace('~~', '')}" for price in prices)
            print(f"{label} dry run | {offer.title[:256]} | {value}")
        return
    if not selected:
        print(f"{label}: no new eligible offers.")
        return
    if load_settings(internal)[platform] != settings:
        print(f"{label}: settings changed during scanning. Skipping this batch.")
        return
    posted = 0
    offset = 0
    while offset < len(selected) and posted < maximum:
        batch = selected[offset:offset + maximum - posted]
        offset += len(batch)
        if platform == "steam":
            batch = with_steam_us_prices(batch)
        else:
            batch = with_epic_us_prices(batch)
        for offer in batch:
            if offer.ends > time.time() and post_offer(internal, platform, offer, settings["channel"], token):
                posted += 1
    print(f"{label}: posted {posted} of {len(selected)} new eligible offers.")


def run(dry_run=False, use_worker=False, discount=None):
    internal = worker_client() if use_worker or not dry_run else None
    token = credential("DISCORD_BOT_TOKEN") if not dry_run else None
    if internal:
        settings = load_settings(internal)
    else:
        settings = {"steam": {"discount": None, "max_posts": 10, "min_rating": DEFAULT_MIN_RATING}, "epic": {}}
    if discount is not None:
        settings["steam"]["discount"] = discount

    failed = False
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = {
            platform: pool.submit(scan_platform, platform, settings[platform], internal, token, dry_run)
            for platform in ("steam", "epic")
        }
        for platform, job in jobs.items():
            try:
                job.result()
            except ScanError as error:
                failed = True
                print(f"{'Steam' if platform == 'steam' else 'Epic Games'} scan failed. {error}")
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Validate both stores without posting or recording")
    mode.add_argument("--check-worker", action="store_true", help="Check the authenticated config endpoint only")
    parser.add_argument("--use-worker", action="store_true", help="Use Worker settings and read-only history in dry runs")
    parser.add_argument("--discount", type=int, help="Override the Steam minimum during a dry run (1–100)")
    args = parser.parse_args()
    if args.discount is not None and not (args.dry_run and 1 <= args.discount <= 100):
        parser.error("--discount requires --dry-run and a value between 1 and 100")
    if args.use_worker and not args.dry_run:
        parser.error("--use-worker requires --dry-run")
    try:
        if args.check_worker:
            settings = load_settings(worker_client(), require_epic=False)
            version = "Steam and Epic settings" if settings["epic"] is not None else "legacy Steam settings"
            print(f"Worker /internal/config: received valid JSON with {version}.")
            return 0
        return run(args.dry_run, args.use_worker, args.discount)
    except ScanError as error:
        print(f"Scan failed. {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
