"""Discord Webhook notifier with rich embeds and rate-limit handling."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

import requests

from ..models import ChangeEvent, EventType

logger = logging.getLogger(__name__)

EMBED_COLORS = {
    EventType.NEW_LISTING: 0x2ECC71,     # Green
    EventType.PRICE_DROP: 0xF1C40F,      # Gold
    EventType.PRICE_INCREASE: 0xE67E22,  # Orange
    EventType.REMOVED: 0x95A5A6,         # Slate gray
    EventType.RELISTED: 0x3498DB,        # Blue
}
TARGET_HIT_COLOR = 0xE74C3C              # Red-alert crimson when target_price is hit


def _fmt_price(amount: float, currency: str) -> str:
    symbols = {"EUR": "€", "USD": "$", "GBP": "£"}
    rounded = f"{amount:,.0f}"
    if currency in symbols:
        return f"{symbols[currency]}{rounded}"
    if currency == "BGN":
        return f"{rounded} лв."
    return f"{rounded} {currency}"


def _days_tracked(first_seen_at: Optional[str]) -> Optional[int]:
    if not first_seen_at:
        return None
    try:
        dt = datetime.fromisoformat(first_seen_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - dt
        return max(0, delta.days)
    except ValueError:
        return None


def build_event_embed(event: ChangeEvent) -> dict[str, Any]:
    """Build a Discord Embed payload for a listing change event."""
    listing = event.listing
    color = EMBED_COLORS[event.event_type]

    if event.event_type == EventType.NEW_LISTING:
        prefix = "⭐ New Watchlist Baseline" if event.is_watched else "🏠 New Listing"
    elif event.event_type == EventType.PRICE_DROP:
        if event.hit_target_price:
            prefix = "🎯 TARGET PRICE HIT!"
            color = TARGET_HIT_COLOR
        else:
            prefix = "📉 Price Drop!"
    elif event.event_type == EventType.PRICE_INCREASE:
        prefix = "📈 Price Increased"
    elif event.event_type == EventType.REMOVED:
        prefix = "🚫 Listing Removed / Sold"
    else:
        prefix = "🔄 Listing Relisted"

    fields: list[dict[str, Any]] = []

    if event.event_type in (EventType.PRICE_DROP, EventType.PRICE_INCREASE) and event.old_price is not None:
        delta = event.price_delta or 0.0
        pct = event.price_delta_pct or 0.0
        sign = "+" if delta > 0 else ""
        fields.append(
            {
                "name": "Price Change",
                "value": (
                    f"~~{_fmt_price(event.old_price, listing.currency)}~~ → "
                    f"**{_fmt_price(listing.price, listing.currency)}** "
                    f"({sign}{_fmt_price(delta, listing.currency)} / {sign}{pct:.1f}%)"
                ),
                "inline": False,
            }
        )
        if event.first_price is not None and abs(event.first_price - event.old_price) >= 1.0:
            total_pct = event.total_drop_pct or 0.0
            total_sign = "+" if total_pct > 0 else ""
            fields.append(
                {
                    "name": "Since First Seen",
                    "value": (
                        f"Started at {_fmt_price(event.first_price, listing.currency)} "
                        f"({total_sign}{total_pct:.1f}%)"
                    ),
                    "inline": True,
                }
            )
    else:
        fields.append(
            {
                "name": "Price",
                "value": f"**{_fmt_price(listing.price, listing.currency)}**",
                "inline": True,
            }
        )

    if listing.price_per_sqm is not None:
        fields.append(
            {
                "name": "Price / m²",
                "value": f"{_fmt_price(listing.price_per_sqm, listing.currency)}/m²",
                "inline": True,
            }
        )

    if listing.area_sqm is not None:
        fields.append({"name": "Area", "value": f"{listing.area_sqm:g} m²", "inline": True})

    if listing.rooms is not None:
        fields.append({"name": "Rooms", "value": f"{listing.rooms:g}", "inline": True})

    if listing.location:
        fields.append({"name": "Location", "value": listing.location, "inline": False})

    if event.target_price is not None:
        status_badge = "✅ Target reached" if event.hit_target_price else "⏳ Waiting"
        fields.append(
            {
                "name": "Your Target",
                "value": f"{_fmt_price(event.target_price, listing.currency)} ({status_badge})",
                "inline": True,
            }
        )

    days = _days_tracked(event.first_seen_at)
    if days is not None and event.event_type != EventType.NEW_LISTING:
        fields.append({"name": "Tracked For", "value": f"{days}d", "inline": True})

    if event.note:
        fields.append({"name": "Your Note", "value": event.note, "inline": False})

    footer_parts = [f"Source: {listing.source}", f"ID: {listing.external_id}"]
    if event.search_name:
        footer_parts.insert(0, f"Search: {event.search_name}")

    embed: dict[str, Any] = {
        "title": f"{prefix} — {listing.title}"[:256],
        "url": listing.url,
        "color": color,
        "fields": fields,
        "footer": {"text": " | ".join(footer_parts)},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    if listing.image_url:
        embed["thumbnail"] = {"url": listing.image_url}

    return embed


class DiscordNotifier:
    """Routes events to Discord discovery/watchlist webhooks with retry on 429."""

    def __init__(
        self,
        *,
        discovery_webhook: Optional[str] = None,
        watchlist_webhook: Optional[str] = None,
        health_webhook: Optional[str] = None,
        dry_run: bool = False,
        delay_seconds: float = 0.5,
    ) -> None:
        self.discovery_webhook = (discovery_webhook or "").strip()
        self.watchlist_webhook = (watchlist_webhook or discovery_webhook or "").strip()
        self.health_webhook = (health_webhook or "").strip()
        self.dry_run = dry_run
        self.delay_seconds = delay_seconds

    def _route_event(self, event: ChangeEvent) -> tuple[str, str]:
        if event.is_watched or event.event_type in (
            EventType.PRICE_DROP,
            EventType.PRICE_INCREASE,
            EventType.REMOVED,
            EventType.RELISTED,
        ):
            return ("watchlist", self.watchlist_webhook)
        return ("discovery", self.discovery_webhook)

    def send_event(self, event: ChangeEvent) -> bool:
        embed = build_event_embed(event)
        channel, webhook_url = self._route_event(event)

        if self.dry_run:
            logger.info("[DRY-RUN][%s] %s (%s)", channel, embed["title"], event.listing.url)
            return True

        if not webhook_url:
            logger.warning("No Discord webhook configured for event: %s", embed["title"])
            return False

        return self._post_payload(webhook_url, {"username": "Listing Sniper", "embeds": [embed]})

    def send_health_alert(self, errors: list[str]) -> bool:
        if not errors:
            return True

        body = "\n".join(f"• {err}" for err in errors[:15])
        embed = {
            "title": f"⚠️ Listing Sniper Run Warnings ({len(errors)})",
            "description": body[:4000],
            "color": 0xE74C3C,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if self.dry_run:
            logger.warning("[DRY-RUN][health] %s", body)
            return True

        if not self.health_webhook:
            logger.warning("No DISCORD_WEBHOOK_HEALTH configured; skipping health alert.")
            return False

        return self._post_payload(
            self.health_webhook,
            {"username": "Listing Sniper Health", "embeds": [embed]},
        )

    def _post_payload(self, webhook_url: str, payload: dict[str, Any]) -> bool:
        for attempt in range(1, 4):
            resp = requests.post(webhook_url, json=payload, timeout=15)
            if resp.status_code in (200, 204):
                if self.delay_seconds > 0:
                    time.sleep(self.delay_seconds)
                return True
            if resp.status_code == 429:
                retry_after = float(resp.json().get("retry_after", 2.0))
                logger.warning("Discord rate limited; sleeping %.1fs (attempt %d/3)", retry_after, attempt)
                time.sleep(retry_after + 0.25)
                continue
            logger.error("Discord webhook error HTTP %s: %s", resp.status_code, resp.text[:300])
            return False
        return False
