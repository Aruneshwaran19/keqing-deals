"""Fetch Steam's public store search, select INR offers and post to Discord."""
import argparse
import json
import os
import re
import time
import urllib.request
import urllib.error
from dataclasses import dataclass
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urlencode, urlparse


@dataclass(frozen=True)
class Deal:
    app: str
    title: str
    discount: int
    original: str
    final: str
    cents: int
    image: str = ""

    @property
    def key(self):
        return f"{self.app}:{self.discount}:{self.cents}"

    def embed(self):
        e = {
            "title": self.title[:256],
            "url": f"https://store.steampowered.com/app/{self.app}/",
            "color": 0x1B9BF0,
            "fields": [
                {"name": "Discount", "value": f"-{self.discount}%", "inline": True},
                {"name": "Original price", "value": self.original, "inline": True},
                {"name": "Sale price", "value": self.final, "inline": True},
            ],
        }
        if self.image:
            e["thumbnail"] = {"url": self.image}
        return e


def normalize(s):
    return " ".join(s.split())


def inr(s):
    """Reject other currencies instead of converting or mislabeling them."""
    m = re.fullmatch(r"(?:₹|INR)\s*([0-9][0-9,]*(?:\.\d{1,2})?)", normalize(s), re.I)
    if m:
        return int(Decimal(m[1].replace(",", "")) * 100)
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
        classes = set(a.get("class", "").split())
        if tag == "a" and "search_result_row" in classes:
            url = urlparse(a.get("href", ""))
            m = re.match(r"^/app/(\d+)(?:/|$)", url.path)
            self.row = {"app": m[1], "title":"", "discount":"", "original":"", "final":"", "image":""} if m and url.hostname in (None,"store.steampowered.com") else None
            self.stack = []
            return
        if self.row is None:
            return
        if tag == "img" and not self.row["image"]:
            u = urlparse(a.get("src", ""))
            if u.scheme == "https" and u.hostname and (u.hostname.endswith(".steamstatic.com") or u.hostname.endswith(".akamaihd.net") or u.hostname.endswith(".steampowered.com")):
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


def request_json(url, data=None, headers=None):
    headers = {"User-Agent":"ViperHubSteamDeals/1.0", "Accept":"application/json", **(headers or {})}
    body = None if data is None else json.dumps(data).encode()
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=25) as res:
                return json.load(res)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                delay = e.headers.get("Retry-After", "3")
                try:
                    delay = float(delay)
                except ValueError:
                    delay = 3
                if attempt < 2:
                    time.sleep(min(max(delay,1),30))
                    continue
            # Never print URLs, authorization headers, or tokens.
            raise RuntimeError(f"HTTP {e.code} from {urlparse(url).hostname}") from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            raise RuntimeError(f"Request failed for {urlparse(url).hostname}") from None


def scan_steam(pages=5):
    all_deals = {}
    for page in range(pages):
        params = urlencode({"query":"","start":page*50,"count":50,"specials":1,"category1":998,
                            "hidef2p":1,"infinite":1,"cc":"in","l":"english"})
        result = request_json("https://store.steampowered.com/search/results/?" + params)
        html = result.get("results_html")
        if not isinstance(html, str):
            raise RuntimeError("Steam changed the response format: results_html missing.")
        for d in parse_deals(html):
            all_deals[d.app] = d
        if not html.strip() or (isinstance(result.get("total_count"), int) and (page+1)*50 >= result["total_count"]):
            break
        time.sleep(1)
    return list(all_deals.values())


def select_deals(deals, threshold, seen, maximum):
    return sorted((d for d in deals if d.discount >= threshold and d.key not in seen),
                  key=lambda d: (-d.discount, d.cents, d.app))[:maximum]


def run():
    worker = os.environ["WORKER_URL"].rstrip("/")
    secret = os.environ["SCAN_SECRET"]
    token = os.environ["DISCORD_BOT_TOKEN"]
    if urlparse(worker).scheme != "https":
        raise RuntimeError("WORKER_URL must use HTTPS.")
    if not secret or not token:
        raise RuntimeError("SCAN_SECRET and DISCORD_BOT_TOKEN are required.")
    def internal(path, data=None):
        return request_json(worker + "/internal/" + path, data, {"Authorization":"Bearer " + secret})
    config = internal("config")
    if not config["enabled"] or not config["channel"]:
        print("Announcements paused or channel not selected.")
        return
    deals = scan_steam()
    if not deals:
        print("No valid INR offers parsed; verify Steam response/region if this persists.")
        return
    candidates = [d for d in deals if d.discount >= config["discount"]]
    seen = set(internal("seen", {"keys":[d.key for d in candidates]})["seen"])
    selected = select_deals(candidates, config["discount"], seen, config["max_posts"])
    # Recheck settings after fetching. Avoid posting to an outdated channel or threshold.
    if internal("config") != config:
        print("Settings changed during scan; run again.")
        return
    for d in selected:
        # Do not automatically retry ambiguous network failures (could duplicate a post).
        request_json("https://discord.com/api/v10/channels/" + config["channel"] + "/messages",
                     {"embeds":[d.embed()], "allowed_mentions":{"parse":[]}}, {"Authorization":"Bot "+token})
        internal("sent", {"key":d.key})
        time.sleep(0.5)
    print(f"Parsed {len(deals)} offers; posted {len(selected)} new qualifying deals.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Print Steam INR offers without Discord or Cloudflare")
    parser.add_argument("--discount", type=int, default=80, help="Dry-run minimum discount only")
    args = parser.parse_args()
    if not 1 <= args.discount <= 100:
        parser.error("--discount must be between 1 and 100")
    if args.dry_run:
        deals = scan_steam()
        print(f"Parsed {len(deals)} INR offers.")
        for deal in select_deals(deals, args.discount, set(), 10):
            print(f"{deal.title}: -{deal.discount}% | {deal.original} -> {deal.final}")
    else:
        run()
