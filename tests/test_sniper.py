"""Unit tests for scrapers, filtering, SQLite state diffs, and Discord embeds."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from listing_sniper.config import load_watchlist, matches_search_filters
from listing_sniper.discord_sync import apply_watch_commands, parse_reply_command
from listing_sniper.models import EventType, Listing, SearchConfig
from listing_sniper.notifiers.discord import TARGET_HIT_COLOR, build_event_embed
from listing_sniper.scrapers import get_adapter
from listing_sniper.scrapers.base import detect_currency, parse_number
from listing_sniper.storage import ListingStore

FIXTURES = Path(__file__).parent / "fixtures"


class TestParsingHelpers(unittest.TestCase):
    def test_parse_number_eu_and_us_formats(self) -> None:
        self.assertEqual(parse_number("145.000 €"), 145000.0)
        self.assertEqual(parse_number("$250,000"), 250000.0)
        self.assertEqual(parse_number("145 500,50 EUR"), 145500.5)
        self.assertEqual(parse_number("145,500.50"), 145500.5)
        self.assertEqual(parse_number("68,5 m²"), 68.5)
        self.assertIsNone(parse_number("Price on request"))

    def test_detect_currency(self) -> None:
        self.assertEqual(detect_currency("145.000 €"), "EUR")
        self.assertEqual(detect_currency("$320,000"), "USD")
        self.assertEqual(detect_currency("£450,000"), "GBP")
        self.assertEqual(detect_currency("520.000 RON"), "RON")


class TestJsonLdScraper(unittest.TestCase):
    def setUp(self) -> None:
        self.scraper = get_adapter("json_ld")

    def test_parse_search_fixture(self) -> None:
        html = (FIXTURES / "sample_search.html").read_text(encoding="utf-8")
        listings = self.scraper.parse_search(html, base_url="https://example-realestate.invalid/search")
        self.assertEqual(len(listings), 3)
        self.assertEqual(listings[0].external_id, "apt-1001")
        self.assertEqual(listings[0].price, 148000.0)
        self.assertEqual(listings[0].area_sqm, 64.0)
        self.assertEqual(listings[0].url, "https://example-realestate.invalid/listing/apt-1001")
        self.assertAlmostEqual(listings[0].price_per_sqm or 0, 2312.5)

    def test_parse_listing_and_price_drop_fixtures(self) -> None:
        html_v1 = (FIXTURES / "sample_listing.html").read_text(encoding="utf-8")
        html_v2 = (FIXTURES / "sample_listing_dropped.html").read_text(encoding="utf-8")

        v1 = self.scraper.parse_listing(html_v1, url="https://example-realestate.invalid/listing/apt-1001")
        v2 = self.scraper.parse_listing(html_v2, url="https://example-realestate.invalid/listing/apt-1001")
        self.assertIsNotNone(v1)
        self.assertIsNotNone(v2)
        assert v1 and v2
        self.assertEqual(v1.price, 148000.0)
        self.assertEqual(v2.price, 137500.0)


class TestSearchFilters(unittest.TestCase):
    def test_filters_apply_price_area_and_keywords(self) -> None:
        search = SearchConfig(
            name="2BR",
            url="https://example.invalid/s",
            adapter="json_ld",
            max_price=160000,
            min_area_sqm=50,
            keywords_exclude=["basement", "auction"],
        )
        good = Listing("1", "json_ld", "https://e.invalid/1", "Sunny 2BR", 148000, area_sqm=64)
        too_small = Listing("2", "json_ld", "https://e.invalid/2", "Tiny 2BR", 90000, area_sqm=35)
        excluded = Listing("3", "json_ld", "https://e.invalid/3", "Basement Auction", 65000, area_sqm=60)
        too_expensive = Listing("4", "json_ld", "https://e.invalid/4", "Luxury 2BR", 210000, area_sqm=90)

        self.assertTrue(matches_search_filters(good, search))
        self.assertFalse(matches_search_filters(too_small, search))
        self.assertFalse(matches_search_filters(excluded, search))
        self.assertFalse(matches_search_filters(too_expensive, search))


class TestStorageAndDiffEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.store = ListingStore(":memory:")

    def tearDown(self) -> None:
        self.store.close()

    def _sample(self, price: float = 150000.0) -> Listing:
        return Listing(
            external_id="apt-1001",
            source="json_ld",
            url="https://example-realestate.invalid/listing/apt-1001",
            title="Sunny 2BR",
            price=price,
            currency="EUR",
            area_sqm=60.0,
            location="Downtown",
        )

    def test_seed_mode_suppresses_initial_alerts(self) -> None:
        events = self.store.upsert_listing(self._sample(150000), seed_mode=True)
        self.assertEqual(events, [])
        self.assertEqual(self.store.get_summary_stats()["total"], 1)

    def test_idempotency_and_price_drop_lifecycle(self) -> None:
        # 1. New listing
        ev1 = self.store.upsert_listing(self._sample(150000), is_watched=True, target_price=140000)
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0].event_type, EventType.NEW_LISTING)

        # 2. Repeat unchanged -> 0 events
        ev2 = self.store.upsert_listing(self._sample(150000), is_watched=True, target_price=140000)
        self.assertEqual(ev2, [])

        # 3. Price drop crossing target price
        ev3 = self.store.upsert_listing(
            self._sample(138000),
            is_watched=True,
            note="Call agent",
            target_price=140000,
        )
        self.assertEqual(len(ev3), 1)
        drop = ev3[0]
        self.assertEqual(drop.event_type, EventType.PRICE_DROP)
        self.assertEqual(drop.old_price, 150000.0)
        self.assertEqual(drop.price_delta, -12000.0)
        self.assertTrue(drop.hit_target_price)

        # Verify price history persisted both prices
        history = self.store.get_price_history("json_ld:apt-1001")
        self.assertEqual([h["price"] for h in history], [150000.0, 138000.0])

        # Verify Discord embed uses crimson target-hit color
        embed = build_event_embed(drop)
        self.assertEqual(embed["color"], TARGET_HIT_COLOR)
        self.assertIn("TARGET PRICE HIT", embed["title"])

    def test_debounced_removal_and_relisting(self) -> None:
        url = "https://example-realestate.invalid/listing/apt-1001"
        self.store.upsert_listing(self._sample(150000), is_watched=True, seed_mode=True)

        # First miss is debounced (no event yet)
        self.assertIsNone(self.store.mark_missing_by_url(url, missing_threshold=2))

        # Second consecutive miss confirms removal
        removed = self.store.mark_missing_by_url(url, missing_threshold=2)
        self.assertIsNotNone(removed)
        assert removed is not None
        self.assertEqual(removed.event_type, EventType.REMOVED)

        # Third miss does not duplicate REMOVED event
        self.assertIsNone(self.store.mark_missing_by_url(url, missing_threshold=2))

        # Reappearing emits RELISTED (+ PRICE_DROP if cheaper)
        relisted = self.store.upsert_listing(self._sample(145000), is_watched=True)
        self.assertEqual(
            [e.event_type for e in relisted],
            [EventType.RELISTED, EventType.PRICE_DROP],
        )


class TestImotBgScraper(unittest.TestCase):
    def setUp(self) -> None:
        self.scraper = get_adapter("imot_bg")

    def test_parse_imot_search_fixture(self) -> None:
        html = (FIXTURES / "imot_bg_search.html").read_text(encoding="utf-8")
        listings = self.scraper.parse_search(
            html,
            base_url="https://www.imot.bg/obiavi/prodazhbi/grad-sofiya",
        )
        # Should parse the 2 real listings and skip the div.item.fakti card
        self.assertEqual(len(listings), 2)

        first = listings[0]
        self.assertEqual(first.external_id, "1b178411519043054")
        self.assertEqual(first.source, "imot_bg")
        self.assertEqual(first.price, 188400.0)
        self.assertEqual(first.currency, "EUR")
        self.assertEqual(first.area_sqm, 67.0)
        self.assertEqual(first.rooms, 2.0)
        self.assertEqual(first.location, "град София, Оборище")
        self.assertEqual(
            first.url,
            "https://www.imot.bg/obiava-1b178411519043054-prodava-dvustaen-apartament-grad-sofiya-oborishte",
        )
        self.assertEqual(
            first.image_url,
            "https://cdn3.focus.bg/imot/photosimotbg/1/054/1b178411519043054_FR.jpg",
        )

        # Second listing has VAT remark in a sibling div; price must still parse cleanly
        second = listings[1]
        self.assertEqual(second.price, 98700.0)
        self.assertEqual(second.area_sqm, 35.0)
        self.assertEqual(second.rooms, 1.0)

    def test_parse_imot_listing_detail_fixture(self) -> None:
        html = (FIXTURES / "imot_bg_listing.html").read_text(encoding="utf-8")
        url = "https://www.imot.bg/obiava-1b178411519043054-prodava-dvustaen-apartament-grad-sofiya-oborishte"
        listing = self.scraper.parse_listing(html, url=url)
        self.assertIsNotNone(listing)
        assert listing is not None
        self.assertEqual(listing.external_id, "1b178411519043054")
        self.assertEqual(listing.price, 188400.0)
        self.assertEqual(listing.area_sqm, 67.0)
        self.assertEqual(listing.rooms, 2.0)
        self.assertEqual(listing.location, "град София, Оборище")
        self.assertEqual(
            listing.image_url,
            "https://cdn3.focus.bg/imot/photosimotbg/1/054/big/1b178411519043054_FR.jpg",
        )

    def test_deleted_imot_listing_redirect_returns_none(self) -> None:
        # When an ad is removed, imot.bg returns HTTP 200 with a search page (div.ads2023)
        search_html = (FIXTURES / "imot_bg_search.html").read_text(encoding="utf-8")
        result = self.scraper.parse_listing(
            search_html,
            url="https://www.imot.bg/obiava-1b000000000000000-deleted",
        )
        self.assertIsNone(result)


class TestDiscordReplyWatchlistSync(unittest.TestCase):
    def _reply_msg(self, content: str, *, acked: bool = False, is_bot: bool = False) -> dict:
        reactions = [{"emoji": {"name": "✅"}, "me": True}] if acked else []
        return {
            "id": "9001",
            "channel_id": "5001",
            "content": content,
            "author": {"id": "123", "bot": is_bot},
            "reactions": reactions,
            "referenced_message": {
                "id": "8001",
                "embeds": [
                    {
                        "title": "🏠 New Listing — Продава 2-СТАЕН — град София, Гео Милев",
                        "url": "https://www.imot.bg/obiava-1b177562070737058-prodava-dvustaen-apartament-grad-sofiya-geo-milev",
                        "footer": {"text": "Search: Sofia | Source: imot_bg | ID: 1b177562070737058"},
                    }
                ],
            },
        }

    def test_parse_watch_with_target_and_note(self) -> None:
        cmd = parse_reply_command(self._reply_msg("watch 185k sunny balcony near park"))
        self.assertIsNotNone(cmd)
        assert cmd is not None
        self.assertEqual(cmd.action, "watch")
        self.assertEqual(cmd.adapter, "imot_bg")
        self.assertEqual(cmd.target_price, 185000.0)
        self.assertEqual(cmd.note, "sunny balcony near park")

    def test_parse_skips_already_acked_or_bot_messages(self) -> None:
        self.assertIsNone(parse_reply_command(self._reply_msg("watch", acked=True)))
        self.assertIsNone(parse_reply_command(self._reply_msg("watch", is_bot=True)))
        self.assertIsNone(parse_reply_command(self._reply_msg("looks nice")))

    def test_apply_watch_and_unwatch_persists_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wl_path = Path(tmp) / "watchlist.toml"

            watch_cmd = parse_reply_command(self._reply_msg("follow 190000 great floor"))
            assert watch_cmd is not None
            applied, changed = apply_watch_commands(wl_path, [watch_cmd])
            self.assertTrue(changed)
            self.assertEqual(len(applied), 1)

            loaded = load_watchlist(wl_path)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].adapter, "imot_bg")
            self.assertEqual(loaded[0].target_price, 190000.0)
            self.assertEqual(loaded[0].note, "great floor")
            self.assertTrue(loaded[0].enabled)

            unwatch_cmd = parse_reply_command(self._reply_msg("unwatch"))
            assert unwatch_cmd is not None
            _, changed2 = apply_watch_commands(wl_path, [unwatch_cmd])
            self.assertTrue(changed2)
            self.assertEqual(load_watchlist(wl_path), [])


class TestHomesBgScraper(unittest.TestCase):
    def setUp(self) -> None:
        self.scraper = get_adapter("homes_bg")

    def test_parse_homes_search_fixture(self) -> None:
        html = (FIXTURES / "homes_bg_search.html").read_text(encoding="utf-8")
        listings = self.scraper.parse_search(html, base_url="https://www.homes.bg/")
        # Should parse the 2 active listings and skip the status=0 inactive one
        self.assertEqual(len(listings), 2)

        first = listings[0]
        self.assertEqual(first.external_id, "as1716631")
        self.assertEqual(first.source, "homes_bg")
        self.assertEqual(first.price, 219900.0)
        self.assertEqual(first.currency, "EUR")
        self.assertEqual(first.area_sqm, 73.0)
        self.assertEqual(first.rooms, 2.0)
        self.assertEqual(first.location, "жк. Младост 4, София")
        self.assertEqual(
            first.url,
            "https://www.homes.bg/offer/apartament-za-prodazhba/dvustaen-73m2-sofiya-zhk.-mladost-4/as1716631",
        )
        self.assertEqual(first.image_url, "https://g1.homes.bg/2026-12-17_2/122153930b.jpg")

        second = listings[1]
        self.assertEqual(second.external_id, "as1706822")
        self.assertEqual(second.rooms, 3.0)
        self.assertEqual(second.area_sqm, 92.0)

    def test_parse_homes_listing_detail_fixture(self) -> None:
        html = (FIXTURES / "homes_bg_listing.html").read_text(encoding="utf-8")
        url = "https://www.homes.bg/offer/apartament-za-prodazhba/dvustaen-73m2-sofiya-zhk.-mladost-4/as1716631"
        listing = self.scraper.parse_listing(html, url=url)
        self.assertIsNotNone(listing)
        assert listing is not None
        self.assertEqual(listing.external_id, "as1716631")
        self.assertEqual(listing.price, 219900.0)
        self.assertEqual(listing.area_sqm, 73.0)
        self.assertEqual(listing.rooms, 2.0)
        self.assertEqual(listing.location, "жк. Младост 4, София")
        self.assertEqual(listing.image_url, "https://g1.homes.bg/2026-12-17_2/122153930o.jpg")

    def test_inactive_homes_listing_returns_none(self) -> None:
        html = (FIXTURES / "homes_bg_listing.html").read_text(encoding="utf-8").replace('"status": 1', '"status": 0')
        result = self.scraper.parse_listing(html, url="https://www.homes.bg/offer/x/as1716631")
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
