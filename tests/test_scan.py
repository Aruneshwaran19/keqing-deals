import unittest
import io
import json
import os
from contextlib import redirect_stdout
from email.message import Message
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from scripts import scan
from scripts.scan import parse_deals, select_deals, inr


def row(app, discount, original, final, title="A &amp; B", url=None):
    return f'''
      <a href="{url or 'https://store.steampowered.com/app/'+app+'/Game/'}" class="search_result_row ds_collapse_flag">
        <img src="https://cdn.akamai.steamstatic.com/test.jpg">
        <span class="title">{title}</span>
        <div class="discount_pct">-{discount}%</div>
        <div class="discount_original_price">{original}</div>
        <div class="discount_final_price">{final}</div>
      </a>'''


class Tests(unittest.TestCase):
    def test_inr(self):
        self.assertEqual(inr("₹ 1,299.50"),129950)
        self.assertIsNone(inr("$19.99"))

    def test_parse(self):
        d, = parse_deals(row("123",80,"₹ 1,000","₹ 200"))
        self.assertEqual((d.title,d.discount,d.cents,d.key),("A & B",80,20000,"123:80:20000"))
        self.assertEqual(d.embed()["url"],"https://store.steampowered.com/app/123/")

    def test_foreign_and_invalid(self):
        self.assertEqual(parse_deals(row("123",80,"$10","$2")+row("456",90,"₹10","₹10")),[])
        self.assertEqual(parse_deals(row("123",80,"₹100","₹20",url="https://store.steampowered.com/sub/123/")),[])

    def test_free(self):
        d, = parse_deals(row("123",100,"₹500","Free"))
        self.assertEqual(d.cents,0)
        self.assertEqual(d.final,"₹0")

    def test_threshold_and_dedupe(self):
        deals=parse_deals(row("1",80,"₹100","₹20")+row("2",90,"₹100","₹10")+row("3",50,"₹100","₹50"))
        self.assertEqual([d.app for d in select_deals(deals,80,set(),1,0)],["2"])
        self.assertEqual([d.app for d in select_deals(deals,80,{deals[1].key},10,0)],["1"])
        self.assertEqual([d.app for d in select_deals(deals,50,set(),10,0)],["2","1","3"])


class Response(io.BytesIO):
    def __init__(self, body, headers=None, status=200):
        super().__init__(body)
        self.headers = Message()
        for name, value in (headers or {}).items():
            self.headers[name] = value
        self.status = status


class HttpTests(unittest.TestCase):
    def http_error(self, status, body, headers):
        response = Response(body, headers, status)
        return HTTPError("https://example.test/private-url", status, "request failed", response.headers, response)

    @patch("scripts.scan.urllib.request.build_opener")
    def test_json_requests_use_explicit_methods_and_headers(self, opener):
        client = opener.return_value
        client.open.side_effect = [
            Response(b'{"ok":true}', {"Content-Type": "application/json; charset=utf-8"}),
            Response(b'{"ok":true}', {"Content-Type": "application/problem+json"}),
        ]
        self.assertEqual(scan.request_json("https://example.test", endpoint="test"), {"ok": True})
        scan.request_json("https://example.test", endpoint="test", data={"a": 1}, headers={"Authorization": "Bearer secret"})
        get, post = (call.args[0] for call in client.open.call_args_list)
        self.assertEqual((get.get_method(), get.get_header("Accept")), ("GET", "application/json"))
        self.assertEqual((post.get_method(), post.get_header("Content-type")), ("POST", "application/json"))
        self.assertEqual(post.get_header("Authorization"), "Bearer secret")
        self.assertIsInstance(opener.call_args.args[0], scan.NoRedirect)

    @patch("scripts.scan.urllib.request.build_opener")
    def test_bad_response_diagnostics_exclude_body_url_and_credentials(self, opener):
        cases = [
            (b"", "application/json", "empty response"),
            (b"{sensitive", "application/json", "malformed"),
            (b'{"price":NaN}', "application/json", "malformed"),
            (b'{"secret":"sensitive"}', "text/plain", "malformed"),
            (b"<!doctype html><p>sensitive</p>", "text/html", "HTML response"),
            (b"null", "application/json", "expected a JSON object"),
            (b'<html>sensitive</html>', "application/json", "HTML response"),
        ]
        for body, media, expected in cases:
            with self.subTest(body=body):
                opener.return_value.open.return_value = Response(body, {"Content-Type": media})
                with self.assertRaisesRegex(scan.ResponseError, expected) as error:
                    scan.request_json(
                        "https://example.test/private-url", endpoint="Worker /internal/config",
                        headers={"Authorization": "Bearer sensitive"},
                    )
                diagnostic = str(error.exception)
                self.assertIn(f"HTTP 200 ({media})", diagnostic)
                self.assertNotIn("sensitive", diagnostic)
                self.assertNotIn("private-url", diagnostic)

    @patch("scripts.scan.urllib.request.build_opener")
    def test_redirects_access_challenges_and_forbidden_json(self, opener):
        cases = [
            (302, b"", {"Location": "https://team.cloudflareaccess.com/cdn-cgi/access/login?token=secret"},
             "Cloudflare Access login redirect"),
            (302, b"", {"Location": "https://different.example/secret"}, "redirect blocked"),
            (403, b"<html>secret</html>", {"cf-mitigated": "challenge", "Content-Type": "text/html"},
             "Cloudflare challenge"),
            (403, b'{"error":"forbidden"}', {"Content-Type": "application/json"}, "rejected authentication"),
        ]
        for status, body, headers, message in cases:
            with self.subTest(message=message):
                opener.return_value.open.reset_mock()
                opener.return_value.open.side_effect = self.http_error(status, body, headers)
                with self.assertRaisesRegex(scan.ResponseError, message) as error:
                    scan.request_json("https://example.test/private-url", endpoint="Worker /internal/config")
                self.assertNotIn("team.cloudflareaccess.com", str(error.exception))
                self.assertNotIn("token=secret", str(error.exception))
                self.assertEqual(opener.return_value.open.call_count, 1)
        self.assertIsNone(scan.NoRedirect().redirect_request(None, None, 302, "", {}, "https://elsewhere.test"))

    @patch("scripts.scan.time.sleep")
    @patch("scripts.scan.urllib.request.build_opener")
    def test_retries_use_discord_headers_or_payload_and_honor_long_delays(self, opener, sleep):
        client = opener.return_value
        client.open.side_effect = [
            self.http_error(429, b'{"retry_after":5}', {"Retry-After": "0.75"}),
            self.http_error(429, b'{"retry_after":1.5}', {}),
            Response(b'{"id":"sent"}', {"Content-Type": "application/json"}),
        ]
        with redirect_stdout(io.StringIO()):
            scan.request_json("https://example.test", endpoint="Discord create message", data={}, retry_safe=False)
        self.assertEqual(sleep.call_args_list, [call(0.75), call(1.5)])

        sleep.reset_mock()
        client.open.side_effect = self.http_error(429, b'{"retry_after":180}', {})
        with self.assertRaisesRegex(scan.ResponseError, "Rate limited"):
            scan.request_json("https://example.test", endpoint="Discord create message", data={}, retry_safe=False)
        sleep.assert_not_called()

    @patch("scripts.scan.time.sleep")
    @patch("scripts.scan.urllib.request.build_opener")
    def test_read_network_failures_retry_but_ambiguous_discord_mutations_do_not(self, opener, sleep):
        client = opener.return_value
        client.open.side_effect = [URLError("secret"), Response(b"{}", {"Content-Type": "application/json"})]
        with redirect_stdout(io.StringIO()):
            scan.request_json("https://example.test", endpoint="Steam")
        sleep.assert_called_once_with(0.5)
        client.open.reset_mock()
        client.open.side_effect = TimeoutError("secret")
        with self.assertRaisesRegex(scan.ResponseError, "network request failed") as error:
            scan.request_json("https://example.test", endpoint="Discord", data={}, retry_safe=False)
        self.assertNotIn("secret", str(error.exception))
        self.assertEqual(client.open.call_count, 1)

    @patch("scripts.scan.request_json")
    def test_worker_origin_is_validated_and_joined_once(self, request):
        with patch.dict(os.environ, {"WORKER_URL": " https://worker.example/ ", "SCAN_SECRET": "existing"}):
            scan.worker_client()("config")
        request.assert_called_once_with(
            "https://worker.example/internal/config", endpoint="Worker /internal/config", data=None,
            headers={"Authorization": "Bearer existing"},
        )
        for url in ("https://worker.example/interactions", "http://worker.example", "https://user:pw@worker.example",
                    "https://worker.example?secret=pw", "https://worker.example:invalid", "https://[broken"):
            with self.subTest(url=url), patch.dict(os.environ, {"WORKER_URL": url}):
                with self.assertRaisesRegex(scan.ScanError, "HTTPS origin") as error:
                    scan.worker_client()
                self.assertNotIn("pw", str(error.exception))


def steam_item(app, until=1_900_000_000, discount=80, original="₹1,000", final="₹200"):
    return {
        "appid": int(app), "type": 0, "success": 1, "visible": True,
        "reviews": {"summary_filtered": {
            "review_count": 12345, "percent_positive": 93, "review_score": 8, "review_score_label": "Very Positive",
        }},
        "best_purchase_option": {
            "packageid": 100, "formatted_original_price": original, "formatted_final_price": final,
            "discount_pct": discount, "active_discounts": [{"discount_end_date": until}],
        },
    }


class SteamTests(unittest.TestCase):
    def test_indian_grouping_and_minor_units(self):
        self.assertEqual(scan.format_inr(12_345_678), "₹1,23,456.78")
        self.assertEqual(scan.format_inr(100_000), "₹1,000")
        self.assertEqual(scan.format_inr(0), "₹0")
        self.assertEqual(scan.inr("₹1,23,456.78"), 12_345_678)
        self.assertIsNone(scan.inr("EUR 100"))
        self.assertIsNone(scan.inr("₹1,,234"))

    def test_sale_details_detect_expiry_and_keep_legacy_key(self):
        base, = parse_deals(row("123", 80, "₹1,000", "₹200"))
        confirmed = scan.confirm_steam(base, steam_item("123"), 1_800_000_000)
        self.assertEqual(confirmed.key, "123:1900000000")
        self.assertEqual(confirmed.legacy, "123:80:20000")
        self.assertEqual(confirmed.embed()["image"]["url"], "https://cdn.akamai.steamstatic.com/test.jpg")
        self.assertFalse("footer" in confirmed.embed())
        self.assertIsNone(scan.confirm_steam(base, steam_item("123"), confirmed.ends))
        self.assertIsNone(scan.confirm_steam(base, steam_item("123", original="$10", final="$2"), 1))
        self.assertIsNone(scan.confirm_steam(base, steam_item("123", final="unavailable"), 1))
        self.assertIsNone(scan.confirm_steam(base, {"success": 1, "best_purchase_option": []}, 1))

    @patch("scripts.scan.time.sleep")
    @patch("scripts.scan.request_json")
    def test_pagination_and_regional_detail_validation(self, request, _sleep):
        request.side_effect = [
            {"results_html": row("123", 80, "₹1,000", "₹200"), "start": 0, "total_count": 100},
            {"results_html": row("124", 90, "₹500", "₹50") + row("125", 90, "$10", "$1"),
             "start": 50, "total_count": 100},
            {"response": {"store_items": [steam_item("123"), steam_item("124", discount=90, final="₹100"), None]}},
        ]
        with redirect_stdout(io.StringIO()):
            self.assertEqual([deal.app for deal in scan.scan_steam()], ["123", "124"])
        first, second, details = [item.args[0] for item in request.call_args_list]
        self.assertIn("start=0", first)
        self.assertIn("start=50", second)
        self.assertIn("cc=in", second)
        self.assertIn('"country_code":"IN"', parse_qs(urlsplit(details).query)["input_json"][0])
        self.assertTrue(json.loads(parse_qs(urlsplit(details).query)["input_json"][0])["data_request"]["include_reviews"])

    def test_review_filter_uses_overall_classification_and_filters_before_limit(self):
        specs = [
            ("1", 99, None, ""),
            ("2", 95, 6, "Mostly Positive"),
            ("3", 90, 7, "Positive"),
            ("4", 40, 9, "Overwhelmingly Positive"),
            ("5", 80, 8, "Very Positive"),
        ]
        deals = []
        for app, discount, score, label in specs:
            base, = parse_deals(row(app, discount, "₹1,000", "₹200"))
            item = steam_item(app, discount=discount)
            item["reviews"]["summary_filtered"].update(review_score=score, review_score_label=label)
            item["reviews"]["summary_language_specific"] = {"review_score": 9}
            deals.append(scan.confirm_steam(base, item, 1))
        self.assertEqual([deal.app for deal in select_deals(deals, 50, set(), 1)], ["3"])
        self.assertEqual([deal.app for deal in select_deals(deals, 50, set(), 5, 6)], ["2", "3", "5"])
        self.assertEqual([deal.app for deal in select_deals(deals, 50, set(), 5, 8)], ["5"])
        self.assertEqual(select_deals(deals, 50, set(), 5, 9), [])
        self.assertEqual([deal.app for deal in select_deals(deals, 50, set(), 1, 0)], ["1"])
        self.assertEqual(deals[2].embed()["fields"][2]["value"], "Positive · 93% positive · 12,345 reviews")

    def test_no_overall_reviews_and_partial_summary(self):
        self.assertIsNone(scan.steam_reviews({"reviews": {"summary_language_specific": {"review_score": 9}}}))
        self.assertIsNone(scan.steam_reviews({"reviews": {"summary_filtered": {"review_count": 0}}}))
        partial = scan.steam_reviews({"reviews": {"summary_filtered": {"review_count": 1, "percent_positive": 0}}})
        self.assertIsNone(partial.score)
        self.assertEqual(partial.display(), "0% positive · 1 review")
        self.assertEqual(scan.steam_reviews({"reviews": {"summary_filtered": {"review_score": 7}}}).display(), "Positive")
        self.assertEqual(scan.steam_reviews({"reviews": {"summary_filtered": {"review_score_label": "Mixed"}}}).score, 5)

    @patch("scripts.scan.steam_items")
    def test_us_price_matches_indian_package_and_uses_distinct_discount(self, items):
        base, = parse_deals(row("123", 80, "₹1,000", "₹200"))
        indian = steam_item("123")
        indian["assets"] = {"main_capsule": "capsule_616x353.jpg"}
        deal = scan.confirm_steam(base, indian, 1)
        us = steam_item("123", until=1_900_003_600, discount=50, original="$49.98", final="$24.99")
        us["purchase_options"] = [us["best_purchase_option"]]
        us["best_purchase_option"] = {**us["best_purchase_option"], "packageid": 999}
        items.return_value = {"123": us}
        enriched, = scan.with_steam_us_prices([deal])
        items.assert_called_once_with(["123"], "US", include_all_purchase_options=True)
        embed = enriched.embed()
        self.assertEqual(embed["description"], "**-80%**")
        self.assertEqual(embed["fields"][0]["value"], "~~₹1,000~~ → **₹200** (80% off)")
        self.assertEqual(embed["fields"][1]["value"], "~~$49.98~~ → **$24.99** (50% off)")
        self.assertEqual(embed["fields"][3]["value"],
                         "India · <t:1900000000:F> (<t:1900000000:R>)\n"
                         "United States · <t:1900003600:F> (<t:1900003600:R>)")
        self.assertTrue(embed["image"]["url"].endswith("/123/capsule_616x353.jpg"))
        self.assertEqual(enriched.key, deal.key)
        us["purchase_options"][0]["formatted_final_price"] = "€24.99"
        self.assertIsNone(scan.steam_us_price(deal, us, 1))
        regular = steam_item("123", discount=0, original="", final="$49.99")
        self.assertEqual(scan.steam_us_price(deal, regular, 1).display(), "**$49.99**")
        items.side_effect = scan.ScanError("US unavailable")
        with redirect_stdout(io.StringIO()):
            unavailable, = scan.with_steam_us_prices([deal])
        self.assertEqual(unavailable.embed()["fields"][1]["value"], "Unavailable")

    @patch("scripts.scan.request_json", return_value={"results_html": "<html></html>", "start": 50})
    def test_malformed_offset_rejected(self, request):
        with self.assertRaisesRegex(scan.ScanError, "pagination offset"):
            scan.scan_steam()


START = "2026-12-24T16:00:00.000Z"
END = "2026-12-25T16:00:00.000Z"
ACTIVE = scan.epic_timestamp(START) + 3600


def epic_game():
    return {
        "title": "A real game", "offerType": "BASE_GAME", "namespace": "studio", "id": "promotion-1",
        "productSlug": "example-game", "categories": [{"path": "games"}, {"path": "freegames"}],
        "price": {"totalPrice": {"discountPrice": 0, "originalPrice": 129950, "currencyCode": "INR"}},
        "promotions": {"promotionalOffers": [{"promotionalOffers": [{
            "startDate": START, "endDate": END,
            "discountSetting": {"discountType": "PERCENTAGE", "discountPercentage": 0},
        }]}]},
        "keyImages": [{"type": "OfferImageWide", "url": "https://cdn1.epicgames.com/example.jpg"}],
    }


def epic_catalog_game():
    game = epic_game()
    rules = game.pop("promotions")["promotionalOffers"][0]["promotionalOffers"]
    game["categories"] = [{"path": "games/edition/base"}]
    game["price"]["totalPrice"]["originalPrice"] = 35900
    game["price"]["lineOffers"] = [{"appliedRules": rules}]
    return game


def epic_search_response(entries, total=None):
    search = {"elements": entries}
    if total is not None:
        search["paging"] = {"total": total}
    return {"data": {"Catalog": {"searchStore": search}}}


class EpicTests(unittest.TestCase):
    def test_claimable_game_and_embed(self):
        offer = scan.parse_epic(epic_game(), ACTIVE)
        self.assertEqual(offer.url, "https://store.epicgames.com/en-US/p/example-game")
        embed = offer.embed()
        self.assertEqual(embed["description"], "**FREE TO KEEP**")
        self.assertEqual(embed["fields"][0], {"name": "Price", "value": "~~₹1,299.50~~ **FREE**", "inline": False})
        self.assertIn(f"<t:{offer.ends}:F>", embed["fields"][1]["value"])
        self.assertIn(f"<t:{offer.ends}:R>", embed["fields"][1]["value"])
        self.assertNotIn("footer", embed)
        self.assertEqual(embed["image"]["url"], "https://cdn1.epicgames.com/example.jpg")

    @patch("scripts.scan.time.time", return_value=ACTIVE)
    @patch("scripts.scan.request_json")
    def test_epic_us_verifies_active_matching_offer_and_currency(self, request, _time):
        indian = scan.parse_epic(epic_game(), ACTIVE)
        us_game = epic_game()
        us_game["price"]["totalPrice"].update(currencyCode="USD", originalPrice=2999)
        wrong_offer = {**us_game, "id": "other"}
        request.return_value = {"data": {"Catalog": {"searchStore": {"elements": [wrong_offer, us_game]}}}}
        with redirect_stdout(io.StringIO()):
            enriched, = scan.with_epic_us_prices([indian])
        self.assertIn("country=US&allowCountries=US", request.call_args_list[0].args[0])
        self.assertEqual((enriched.us_price.original, enriched.us_price.current), ("$29.99", "$0"))
        self.assertEqual(enriched.embed()["fields"][0]["value"], "~~₹1,299.50~~ **FREE**")
        self.assertEqual(enriched.key, indian.key)
        us_game["price"]["totalPrice"]["currencyCode"] = "EUR"
        with redirect_stdout(io.StringIO()):
            unavailable, = scan.with_epic_us_prices([indian])
        self.assertIsNone(unavailable.us_price)
        request.reset_mock()
        self.assertEqual(scan.with_epic_us_prices([]), [])
        request.assert_not_called()

    def test_steam_retains_dual_prices_and_epic_has_one_price_field(self):
        base, = parse_deals(row("123", 80, "₹1,000", "₹200"))
        steam = scan.confirm_steam(base, steam_item("123"), 1).embed()
        epic = scan.parse_epic(epic_game(), ACTIVE).embed()
        self.assertEqual(set(steam), set(epic))
        self.assertEqual((steam["color"], epic["color"]), (0x1B9BF0, 0x673AB7))
        self.assertEqual([field["name"] for field in steam["fields"]],
                         ["India (INR)", "United States (USD)", "Steam reviews", "Offer ends", "Official store"])
        self.assertEqual([field["inline"] for field in steam["fields"]], [True, True, False, False, False])
        self.assertEqual([field["name"] for field in epic["fields"]], ["Price", "Offer ends", "Official store"])
        self.assertTrue(all(not field["inline"] for field in epic["fields"]))
        for embed in (steam, epic):
            self.assertIn(embed["url"], embed["fields"][-1]["value"])
            self.assertNotIn("thumbnail", embed)

    def test_only_active_promotion_includes_start_and_excludes_end(self):
        game = epic_game()
        self.assertIsNone(scan.parse_epic(game, scan.epic_timestamp(START) - 1))
        self.assertIsNotNone(scan.parse_epic(game, scan.epic_timestamp(START)))
        self.assertIsNotNone(scan.parse_epic(game, scan.epic_timestamp(END) - 1))
        self.assertIsNone(scan.parse_epic(game, scan.epic_timestamp(END)))
        promotions = game["promotions"]
        promotions["upcomingPromotionalOffers"] = promotions.pop("promotionalOffers")
        self.assertIsNone(scan.parse_epic(game, ACTIVE))
        self.assertEqual(scan.epic_timestamp("2026-12-25T16:00:00"), 0)

    def test_excludes_unclaimable_and_non_game_items(self):
        for changes in (
            {"offerType": "DEMO"}, {"offerType": "ADD_ON"}, {"title": "The Game Free Weekend"},
            {"title": "Another Game Trial"}, {"categories": [{"path": "games"}, {"path": "freegames"}, {"path": "games/demo"}]},
            {"promotions": None}, {"price": {"totalPrice": {"discountPrice": 100}}},
            {"price": {"totalPrice": {"discountPrice": 0, "originalPrice": 0}}},
            {"title": "Mystery Game 2 - Holiday Sale"}, {"productSlug": "https://different.example/evil"},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(scan.parse_epic({**epic_game(), **changes}, ACTIVE))

    def test_revealed_mystery_and_missing_prices_or_images(self):
        game = epic_game()
        game["offerType"] = "OTHERS"
        game["categories"].append({"path": "freegames/vaulted"})
        game["price"]["totalPrice"]["originalPrice"] = 0
        game["keyImages"] = [{"type": "OfferImageWide", "url": "https://untrusted.test/image.png"}]
        offer = scan.parse_epic(game, ACTIVE)
        self.assertEqual(offer.price.original, "")
        self.assertEqual(offer.embed()["fields"][0]["value"], "**FREE**")
        self.assertNotIn("image", offer.embed())
        self.assertIsNotNone(scan.parse_epic({**game, "price": None}, ACTIVE))
        self.assertIsNone(scan.parse_epic({**game, "productSlug": "[]", "urlSlug": "holidaysale-mysterygame1"}, ACTIVE))

    @patch("scripts.scan.time.time", return_value=ACTIVE)
    @patch("scripts.scan.request_json")
    def test_multiple_simultaneous_giveaways_and_malformed_api(self, request, _time):
        first = epic_game()
        second = {**first, "id": "promotion-2", "productSlug": "another-game", "title": "Another game"}
        request.return_value = {"data": {"Catalog": {"searchStore": {"elements": [first, first, None, second]}}}}
        with redirect_stdout(io.StringIO()):
            offers = scan.scan_epic()
        self.assertEqual(len(offers), 2)
        self.assertNotEqual(offers[0].key, offers[1].key)
        self.assertIn("country=IN&allowCountries=IN", request.call_args_list[0].args[0])
        request.return_value = {"errors": [{"message": "invalid"}]}
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(scan.ScanError, "both discovery sources failed"):
            scan.scan_epic()

    def test_catalog_requires_a_current_free_rule_paid_base_game_and_verified_price(self):
        game = epic_catalog_game()
        self.assertIsNone(scan.parse_epic(game, ACTIVE))
        offer = scan.parse_epic(game, ACTIVE, catalog=True)
        self.assertEqual(offer.embed()["fields"][0]["value"], "~~₹359~~ **FREE**")
        self.assertIsNone(scan.parse_epic(game, scan.epic_timestamp(START) - 1, catalog=True))
        self.assertIsNone(scan.parse_epic(game, scan.epic_timestamp(END), catalog=True))
        for changes in (
            {"offerType": "EDITION"}, {"offerType": "ADD_ON"}, {"offerType": "DEMO"}, {"offerType": "TRIAL"},
            {"title": "Example Free Weekend"}, {"effectiveDate": END},
            {"categories": game["categories"] + [{"path": "games/demo"}]},
            {"categories": game["categories"] + [{"path": "addons/dlc"}]},
            {"price": {**game["price"], "lineOffers": []}},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(scan.parse_epic({**game, **changes}, ACTIVE, catalog=True))
        for field, value in (("originalPrice", 0), ("discountPrice", 100), ("currencyCode", "USD"), ("voucherDiscount", 35900)):
            price = {**game["price"], "totalPrice": {**game["price"]["totalPrice"], field: value}}
            self.assertIsNone(scan.parse_epic({**game, "price": price}, ACTIVE, catalog=True))

    @patch("scripts.scan.time.time", return_value=ACTIVE)
    @patch("scripts.scan.EPIC_CATALOG_PAGE_SIZE", 1)
    @patch("scripts.scan.request_json")
    def test_paginated_catalog_and_featured_feed_merge_without_duplicate(self, request, _time):
        featured = epic_game()
        featured["price"] = None
        catalog = epic_catalog_game()
        catalog["price"]["lineOffers"][0]["appliedRules"][0]["startDate"] = "2026-12-24T15:00:00Z"
        second = {**catalog, "id": "catalog-only", "productSlug": "the-seven-enchantments-374db8",
                  "title": "The Seven Enchantments"}
        request.side_effect = [epic_search_response([featured]), epic_search_response([catalog], 2),
                               epic_search_response([second], 2)]
        with redirect_stdout(io.StringIO()):
            first_offer, second_offer = scan.scan_epic()
        self.assertEqual(second_offer.title, "The Seven Enchantments")
        self.assertEqual(first_offer.key, scan.parse_epic(featured, ACTIVE).key)
        self.assertEqual(first_offer.price.original, "₹359")
        urls = [call.args[0] for call in request.call_args_list]
        self.assertEqual(len(urls), 3)
        for start, url in enumerate(urls[1:]):
            query = parse_qs(urlsplit(url).query)
            self.assertIn("freeGame: true, onSale: true", query["query"][0])
            self.assertEqual(json.loads(query["variables"][0]), {"country": "IN", "start": start, "count": 1})

    @patch("scripts.scan.time.time", return_value=ACTIVE)
    @patch("scripts.scan.request_json")
    def test_epic_sources_can_fail_independently(self, request, _time):
        request.side_effect = [scan.ScanError("featured unavailable"), epic_search_response([epic_catalog_game()], 1)]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(len(scan.scan_epic()), 1)
        request.side_effect = [epic_search_response([epic_game()]), scan.ScanError("catalog unavailable")]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(len(scan.scan_epic()), 1)


class ScannerTests(unittest.TestCase):
    @patch("scripts.scan.post_offer")
    @patch("scripts.scan.scan_steam")
    @patch("scripts.scan.scan_epic")
    @patch("scripts.scan.worker_client")
    @patch("scripts.scan.steam_items", return_value={})
    @patch("scripts.scan.discover_epic", return_value=[])
    def test_dry_run_uses_read_only_history_even_when_paused(self, _us_epic, us_steam, client, epic, steam, post):
        internal = client.return_value
        internal.side_effect = lambda path, data=None: (
            {"channel": None, "enabled": 0, "discount": 70, "max_posts": 1, "epic": {"channel": None, "enabled": 0}}
            if path == "config" else {"seen": []}
        )
        base, = parse_deals(row("123", 80, "₹1,000", "₹200"))
        other, = parse_deals(row("124", 50, "₹1,000", "₹500"))
        steam.return_value = [
            scan.confirm_steam(base, steam_item("123"), 1),
            scan.confirm_steam(other, steam_item("124", discount=50), 1),
        ]
        epic.return_value = [scan.parse_epic(epic_game(), ACTIVE)]
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(scan.run(dry_run=True, use_worker=True), 0)
        steam.assert_called_once()
        epic.assert_called_once()
        post.assert_not_called()
        us_steam.assert_called_once_with(["123"], "US", include_all_purchase_options=True)
        self.assertIn("Steam dry run", output.getvalue())
        self.assertIn("Very Positive · 93% positive · 12,345 reviews", output.getvalue())
        self.assertIn("Epic Games dry run", output.getvalue())
        observations = [(path, details["observe"]) for path, details in (c.args for c in internal.call_args_list if len(c.args) == 2)]
        self.assertEqual(observations, [("offers/seen", False)] * 2)

    @patch("scripts.scan.scan_steam", side_effect=scan.ScanError("upstream temporarily unavailable"))
    @patch("scripts.scan.scan_epic", return_value=[])
    @patch("scripts.scan.worker_client")
    def test_standalone_scan_attempts_both_stores_when_one_fails(self, client, epic, steam):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(scan.run(dry_run=True), 1)
        self.assertIn("Steam scan failed", output.getvalue())
        self.assertIn("Epic Games: 0 eligible", output.getvalue())
        steam.assert_called_once()
        epic.assert_called_once()
        client.assert_not_called()

    @patch("scripts.scan.request_json")
    def test_delivery_reserves_and_releases_only_definite_rejections(self, request):
        base, = parse_deals(row("123", 80, "₹1,000", "₹200"))
        deal = scan.confirm_steam(base, steam_item("123", until=int(scan.time.time()) + 10000), 1)
        internal = Mock(return_value={"claimed": True, "released": True})
        channel = "140100000000000002"
        request.side_effect = scan.ResponseError("Discord rejected request", 403)
        with self.assertRaises(scan.ResponseError):
            scan.post_offer(internal, "steam", deal, channel, "synthetic")
        self.assertEqual([entry.args[0] for entry in internal.call_args_list], ["offers/claim", "offers/release"])
        self.assertEqual(internal.call_args_list[0].args[1], internal.call_args_list[1].args[1])

        internal.reset_mock()
        request.side_effect = scan.ResponseError("ambiguous error", None)
        with self.assertRaisesRegex(scan.ScanError, "remains reserved"):
            scan.post_offer(internal, "steam", deal, channel, "synthetic")
        self.assertEqual([entry.args[0] for entry in internal.call_args_list], ["offers/claim"])
        self.assertTrue(request.call_args.kwargs["data"]["enforce_nonce"])
        self.assertEqual(len(request.call_args.kwargs["data"]["nonce"]), 24)
        self.assertFalse(request.call_args.kwargs["retry_safe"])


if __name__ == "__main__":
    unittest.main()
