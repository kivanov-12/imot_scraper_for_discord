"""Zero-server Discord reply-to-watchlist synchronization via Discord REST API.

Allows the user to reply directly to any Listing Sniper alert in Discord:
- `watch` / `follow` / `track` / `+` / `yes`
- `watch 185000` or `watch 185k` (sets target price)
- `watch 185000 nice balcony` (sets target price + note)
- `watch nice balcony` (sets note only)
- `unwatch` / `unfollow` / `remove` / `stop` / `-`

Processed replies receive a ✅ reaction from the bot so they are never processed twice.
Runs inside GitHub Actions (no 24/7 bot host required) or locally via `--mode sync`.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import requests

from .config import load_watchlist, save_watchlist
from .models import WatchlistItem

logger = logging.getLogger(__name__)

DISCORD_API = "https://discord.com/api/v10"
ACK_EMOJI = "✅"

WATCH_COMMANDS = {"watch", "follow", "track", "add", "save", "+", "yes", "⭐"}
UNWATCH_COMMANDS = {"unwatch", "unfollow", "remove", "delete", "stop", "-"}

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
SOURCE_FOOTER_RE = re.compile(r"Source:\s*([a-z0-9_]+)", re.IGNORECASE)
TARGET_TOKEN_RE = re.compile(r"^[€$£]?(\d+(?:[.,]\d+)?)(k)?[€$£]?$", re.IGNORECASE)


@dataclass(slots=True)
class WatchCommand:
    action: str  # "watch" or "unwatch"
    url: str
    adapter: str
    target_price: Optional[float] = None
    note: str = ""
    message_id: str = ""
    channel_id: str = ""


def infer_adapter(url: str, embed_footer: str = "") -> str:
    """Infer the scraper adapter from an embed footer or listing URL domain."""
    match = SOURCE_FOOTER_RE.search(embed_footer)
    if match:
        return match.group(1).lower()
    lower = url.lower()
    if "imot.bg" in lower:
        return "imot_bg"
    if "homes.bg" in lower:
        return "homes_bg"
    return "json_ld"


def _parse_target_token(token: str) -> Optional[float]:
    cleaned = token.strip().replace(" ", "")
    match = TARGET_TOKEN_RE.match(cleaned)
    if not match:
        return None
    raw_num = match.group(1).replace(",", ".")
    try:
        value = float(raw_num)
    except ValueError:
        return None
    if match.group(2):  # 'k' suffix, e.g. 185k
        value *= 1000.0
    if value < 1000:
        return None
    return value


def extract_listing_url_from_message(msg: dict[str, Any]) -> tuple[Optional[str], str]:
    """Extract listing URL and optional embed footer text from a referenced Discord message."""
    for embed in msg.get("embeds") or []:
        url = embed.get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            footer = ""
            if isinstance(embed.get("footer"), dict):
                footer = str(embed["footer"].get("text") or "")
            return url.strip(), footer

    content = str(msg.get("content") or "")
    match = URL_RE.search(content)
    if match:
        return match.group(0).rstrip(".,)>]"), ""
    return None, ""


def parse_reply_command(message: dict[str, Any], *, channel_id: str = "") -> Optional[WatchCommand]:
    """Parse a Discord message into a WatchCommand if it is a valid watch/unwatch instruction."""
    # Ignore bot messages (including our own confirmations)
    author = message.get("author") or {}
    if author.get("bot"):
        return None

    # Skip if the bot already acknowledged this message with ✅
    for reaction in message.get("reactions") or []:
        emoji_name = (reaction.get("emoji") or {}).get("name")
        if emoji_name == ACK_EMOJI and reaction.get("me"):
            return None

    content = str(message.get("content") or "").strip()
    if not content:
        return None

    parts = content.split()
    cmd_word = parts[0].lower().lstrip("!/")
    if cmd_word in WATCH_COMMANDS:
        action = "watch"
    elif cmd_word in UNWATCH_COMMANDS:
        action = "unwatch"
    else:
        return None

    remaining = parts[1:]
    url: Optional[str] = None
    footer = ""

    # 1. Preferred: user replied directly to a bot listing alert
    ref = message.get("referenced_message")
    if isinstance(ref, dict):
        url, footer = extract_listing_url_from_message(ref)

    # 2. Fallback: user pasted a URL right after `watch <url> [target] [note]`
    if not url and remaining and remaining[0].startswith(("http://", "https://")):
        url = remaining.pop(0).rstrip(".,)>]")

    if not url:
        return None

    target_price: Optional[float] = None
    if action == "watch" and remaining:
        maybe_target = _parse_target_token(remaining[0])
        if maybe_target is not None:
            target_price = maybe_target
            remaining = remaining[1:]

    note = " ".join(remaining).strip()
    adapter = infer_adapter(url, embed_footer=footer)

    return WatchCommand(
        action=action,
        url=url,
        adapter=adapter,
        target_price=target_price,
        note=note,
        message_id=str(message.get("id") or ""),
        channel_id=channel_id or str(message.get("channel_id") or ""),
    )


def apply_watch_commands(
    watchlist_path: Path,
    commands: list[WatchCommand],
) -> tuple[list[WatchCommand], bool]:
    """Apply parsed WatchCommands to config/watchlist.toml.

    Returns (applied_commands, changed_file).
    """
    if not commands:
        return [], False

    items = load_watchlist(watchlist_path)
    by_url = {item.url: item for item in items}
    applied: list[WatchCommand] = []
    changed = False

    for cmd in commands:
        if cmd.action == "watch":
            existing = by_url.get(cmd.url)
            if existing is not None:
                existing.enabled = True
                existing.adapter = cmd.adapter
                if cmd.target_price is not None:
                    existing.target_price = cmd.target_price
                if cmd.note:
                    existing.note = cmd.note
                changed = True
            else:
                new_item = WatchlistItem(
                    url=cmd.url,
                    adapter=cmd.adapter,
                    note=cmd.note,
                    target_price=cmd.target_price,
                    enabled=True,
                )
                items.append(new_item)
                by_url[cmd.url] = new_item
                changed = True
            applied.append(cmd)
        elif cmd.action == "unwatch":
            if cmd.url in by_url:
                items = [item for item in items if item.url != cmd.url]
                by_url.pop(cmd.url, None)
                changed = True
            applied.append(cmd)

    if changed:
        save_watchlist(watchlist_path, items)

    return applied, changed


class DiscordWatchlistSync:
    """Polls Discord channel replies using a Bot Token (REST API only, no gateway)."""

    def __init__(self, bot_token: str, channel_ids: list[str], *, dry_run: bool = False) -> None:
        self.bot_token = bot_token.strip()
        self.channel_ids = [cid.strip() for cid in channel_ids if cid.strip()]
        self.dry_run = dry_run
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bot {self.bot_token}",
                "User-Agent": "ListingSniper/0.1",
            }
        )

    def fetch_recent_messages(self, channel_id: str, limit: int = 50) -> list[dict[str, Any]]:
        resp = self.session.get(
            f"{DISCORD_API}/channels/{channel_id}/messages",
            params={"limit": min(100, limit)},
            timeout=15,
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Discord API HTTP {resp.status_code} reading channel {channel_id}: {resp.text[:200]}"
            )
        messages = resp.json()
        # Process oldest -> newest so later replies override earlier ones cleanly
        return list(reversed(messages))

    def acknowledge(self, cmd: WatchCommand) -> None:
        if self.dry_run or not cmd.channel_id or not cmd.message_id:
            return

        # 1. React with ✅ on the user's reply so we never re-process it
        encoded_emoji = quote(ACK_EMOJI)
        react_url = (
            f"{DISCORD_API}/channels/{cmd.channel_id}/messages/{cmd.message_id}"
            f"/reactions/{encoded_emoji}/@me"
        )
        r = self.session.put(react_url, timeout=15)
        if r.status_code >= 400:
            logger.warning("Failed to add reaction on %s: HTTP %s", cmd.message_id, r.status_code)

        # 2. Send a concise confirmation reply
        if cmd.action == "watch":
            extras: list[str] = []
            if cmd.target_price is not None:
                extras.append(f"target: €{cmd.target_price:,.0f}")
            if cmd.note:
                extras.append(f"note: {cmd.note}")
            suffix = f" ({', '.join(extras)})" if extras else ""
            text = f"📌 Added to your watchlist{suffix}. I'll alert you on any price drop or removal!"
        else:
            text = "🗑️ Removed from your watchlist."

        reply_payload = {
            "content": text,
            "message_reference": {"message_id": cmd.message_id},
            "allowed_mentions": {"replied_user": False},
        }
        r2 = self.session.post(
            f"{DISCORD_API}/channels/{cmd.channel_id}/messages",
            json=reply_payload,
            timeout=15,
        )
        if r2.status_code >= 400:
            logger.warning("Failed to post confirmation reply: HTTP %s", r2.status_code)

    def sync(self, watchlist_path: Path, limit: int = 50) -> tuple[list[WatchCommand], list[str]]:
        commands: list[WatchCommand] = []
        errors: list[str] = []

        for channel_id in self.channel_ids:
            try:
                messages = self.fetch_recent_messages(channel_id, limit=limit)
            except Exception as exc:
                msg = f"Discord watchlist sync failed for channel {channel_id}: {exc}"
                logger.error(msg)
                errors.append(msg)
                continue

            for message in messages:
                cmd = parse_reply_command(message, channel_id=channel_id)
                if cmd is not None:
                    commands.append(cmd)

        if not commands:
            return [], errors

        if self.dry_run:
            for cmd in commands:
                logger.info(
                    "[DRY-RUN][sync] %s %s (target=%s, note=%r)",
                    cmd.action.upper(),
                    cmd.url,
                    cmd.target_price,
                    cmd.note,
                )
            return commands, errors

        applied, _ = apply_watch_commands(watchlist_path, commands)
        for cmd in applied:
            self.acknowledge(cmd)
        return applied, errors
