"""CLI entrypoint for the Local Listing & Price-Drop Sniper."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Optional

from .config import load_dotenv, load_searches, load_watchlist, matches_search_filters
from .discord_sync import DiscordWatchlistSync
from .models import ChangeEvent
from .notifiers import DiscordNotifier
from .scrapers import get_adapter
from .scrapers.base import HttpClient
from .storage import ListingStore

logger = logging.getLogger("listing_sniper")


def run_discovery(
    store: ListingStore,
    searches_path: Path,
    client: HttpClient,
    *,
    seed_mode: bool = False,
) -> tuple[list[ChangeEvent], list[str]]:
    events: list[ChangeEvent] = []
    errors: list[str] = []

    searches = [s for s in load_searches(searches_path) if s.enabled]
    if not searches:
        logger.info("No enabled searches found in %s", searches_path)
        return events, errors

    for search in searches:
        logger.info("Polling search '%s' (%s)", search.name, search.url)
        try:
            adapter = get_adapter(search.adapter, client=client)
            listings = adapter.fetch_search(search.url)
        except Exception as exc:
            msg = f"Search '{search.name}' failed: {exc}"
            logger.error(msg)
            errors.append(msg)
            continue

        if not listings:
            msg = f"Search '{search.name}' returned 0 listings (layout changed or blocked?)"
            logger.warning(msg)
            errors.append(msg)
            continue

        matched = [item for item in listings if matches_search_filters(item, search)]
        logger.info(
            "Search '%s': %d scraped, %d matched filters",
            search.name,
            len(listings),
            len(matched),
        )
        for listing in matched:
            emitted = store.upsert_listing(
                listing,
                is_watched=False,
                search_name=search.name,
                seed_mode=seed_mode,
            )
            events.extend(emitted)

    return events, errors


def run_watchlist(
    store: ListingStore,
    watchlist_path: Path,
    client: HttpClient,
    *,
    seed_mode: bool = False,
    missing_threshold: int = 2,
) -> tuple[list[ChangeEvent], list[str]]:
    events: list[ChangeEvent] = []
    errors: list[str] = []

    items = [w for w in load_watchlist(watchlist_path) if w.enabled]
    if not items:
        logger.info("No enabled watchlist items found in %s", watchlist_path)
        return events, errors

    for item in items:
        logger.info("Checking watchlist item: %s", item.url)
        try:
            adapter = get_adapter(item.adapter, client=client)
            listing = adapter.fetch_listing(item.url)
        except Exception as exc:
            msg = f"Watchlist URL {item.url} failed: {exc}"
            logger.error(msg)
            errors.append(msg)
            continue

        if listing is None:
            removed_event = store.mark_missing_by_url(
                item.url,
                missing_threshold=missing_threshold,
                note=item.note,
                target_price=item.target_price,
                seed_mode=seed_mode,
            )
            if removed_event is not None:
                events.append(removed_event)
            else:
                logger.info("Watchlist URL appears missing/sold (debouncing): %s", item.url)
            continue

        emitted = store.upsert_listing(
            listing,
            is_watched=True,
            note=item.note,
            target_price=item.target_price,
            seed_mode=seed_mode,
        )
        events.extend(emitted)

    return events, errors


def run_demo(notifier: DiscordNotifier) -> int:
    """Run an offline 3-step simulation using bundled HTML fixtures."""
    fixtures_dir = Path(__file__).resolve().parents[2] / "tests" / "fixtures"
    search_html = (fixtures_dir / "sample_search.html").read_text(encoding="utf-8")
    listing_v1 = (fixtures_dir / "sample_listing.html").read_text(encoding="utf-8")
    listing_v2 = (fixtures_dir / "sample_listing_dropped.html").read_text(encoding="utf-8")

    adapter = get_adapter("json_ld")
    demo_db = Path("data/demo.db")
    if demo_db.exists():
        demo_db.unlink()

    with ListingStore(demo_db) as store:
        logger.info("=== Demo Run 1: Discovery & Watchlist Baseline ===")
        for listing in adapter.parse_search(search_html, base_url="https://example-realestate.invalid/search"):
            for ev in store.upsert_listing(listing, search_name="Demo 2BR Search"):
                notifier.send_event(ev)

        watched = adapter.parse_listing(listing_v1, url="https://example-realestate.invalid/listing/apt-1001")
        assert watched is not None
        for ev in store.upsert_listing(
            watched,
            is_watched=True,
            note="Sunny 2BR near park — wait for drop under 140k",
            target_price=140000,
        ):
            notifier.send_event(ev)

        logger.info("=== Demo Run 2: Repeat Run (Zero Duplicate Alerts) ===")
        repeat_events = store.upsert_listing(
            watched,
            is_watched=True,
            note="Sunny 2BR near park — wait for drop under 140k",
            target_price=140000,
        )
        logger.info("Repeat run emitted %d events", len(repeat_events))

        logger.info("=== Demo Run 3: Price Drop Crossing Target Price! ===")
        dropped = adapter.parse_listing(listing_v2, url="https://example-realestate.invalid/listing/apt-1001")
        assert dropped is not None
        for ev in store.upsert_listing(
            dropped,
            is_watched=True,
            note="Sunny 2BR near park — wait for drop under 140k",
            target_price=140000,
        ):
            notifier.send_event(ev)

        logger.info("Demo DB summary: %s", store.get_summary_stats())

    if demo_db.exists():
        demo_db.unlink()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="listing-sniper",
        description="Scrape new real estate listings and track watchlist price drops.",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "discovery", "watchlist", "sync"),
        default="all",
        help="Run discovery searches, watchlist checks, Discord reply sync, or all (default: all).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not send Discord webhooks; print events to logs instead.",
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help="Record baseline listings into SQLite without emitting Discord alerts.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("data/sniper.db"),
        help="Path to SQLite state database (default: data/sniper.db).",
    )
    parser.add_argument(
        "--searches",
        type=Path,
        default=Path("config/searches.toml"),
        help="Path to searches TOML config (default: config/searches.toml).",
    )
    parser.add_argument(
        "--watchlist",
        type=Path,
        default=Path("config/watchlist.toml"),
        help="Path to watchlist TOML config (default: config/watchlist.toml).",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Run an offline end-to-end simulation against sample HTML fixtures.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s | %(levelname)-7s | %(message)s",
        datefmt="%H:%M:%S",
    )

    notifier = DiscordNotifier(
        discovery_webhook=os.environ.get("DISCORD_WEBHOOK_DISCOVERY"),
        watchlist_webhook=os.environ.get("DISCORD_WEBHOOK_WATCHLIST"),
        health_webhook=os.environ.get("DISCORD_WEBHOOK_HEALTH"),
        dry_run=args.dry_run,
    )

    if args.demo:
        return run_demo(notifier)

    client = HttpClient()
    all_events: list[ChangeEvent] = []
    all_errors: list[str] = []

    # Sync any watch/unwatch replies from Discord before running watchlist checks
    bot_token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    channel_ids = [
        cid.strip()
        for cid in os.environ.get("DISCORD_CHANNEL_ID", "").split(",")
        if cid.strip()
    ]
    if args.mode in ("all", "watchlist", "sync"):
        if bot_token and channel_ids:
            syncer = DiscordWatchlistSync(bot_token, channel_ids, dry_run=args.dry_run)
            synced, sync_errors = syncer.sync(args.watchlist)
            all_errors.extend(sync_errors)
            if synced:
                logger.info("Synced %d watchlist command(s) from Discord replies", len(synced))
        elif args.mode == "sync":
            logger.warning(
                "DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID must be set to sync Discord replies."
            )

    if args.mode == "sync":
        if all_errors:
            notifier.send_health_alert(all_errors)
        return 0

    with ListingStore(args.db) as store:
        if args.mode in ("all", "discovery"):
            ev, err = run_discovery(store, args.searches, client, seed_mode=args.seed)
            all_events.extend(ev)
            all_errors.extend(err)

        if args.mode in ("all", "watchlist"):
            ev, err = run_watchlist(store, args.watchlist, client, seed_mode=args.seed)
            all_events.extend(ev)
            all_errors.extend(err)

        stats = store.get_summary_stats()

    sent = 0
    for event in all_events:
        if notifier.send_event(event):
            sent += 1

    if all_errors:
        notifier.send_health_alert(all_errors)

    logger.info(
        "Run complete | events=%d sent=%d warnings=%d | db=%s",
        len(all_events),
        sent,
        len(all_errors),
        stats,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
