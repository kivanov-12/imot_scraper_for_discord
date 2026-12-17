"""Configuration loading and search filtering."""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from .models import Listing, SearchConfig, WatchlistItem


def load_dotenv(path: Path = Path(".env")) -> None:
    """Minimal zero-dependency .env loader (does not overwrite existing env vars)."""
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_searches(path: Path) -> list[SearchConfig]:
    """Load saved discovery searches from a TOML file."""
    if not path.is_file():
        return []
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    searches: list[SearchConfig] = []
    for entry in data.get("searches", []):
        searches.append(
            SearchConfig(
                name=entry["name"],
                url=entry["url"],
                adapter=entry["adapter"],
                enabled=bool(entry.get("enabled", True)),
                min_price=entry.get("min_price"),
                max_price=entry.get("max_price"),
                min_area_sqm=entry.get("min_area_sqm"),
                keywords_include=[k.lower() for k in entry.get("keywords_include", [])],
                keywords_exclude=[k.lower() for k in entry.get("keywords_exclude", [])],
            )
        )
    return searches


def load_watchlist(path: Path) -> list[WatchlistItem]:
    """Load hand-picked watchlist URLs from a TOML file."""
    if not path.is_file():
        return []
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    items: list[WatchlistItem] = []
    for entry in data.get("watchlist", []):
        items.append(
            WatchlistItem(
                url=entry["url"],
                adapter=entry["adapter"],
                note=str(entry.get("note", "")),
                target_price=entry.get("target_price"),
                enabled=bool(entry.get("enabled", True)),
            )
        )
    return items


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{escaped}"'


def save_watchlist(path: Path, items: list[WatchlistItem]) -> None:
    """Write watchlist items back to a human-readable TOML file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Personal watchlist of specific listings followed for price drops and removals.",
        "# Managed automatically via Discord replies (`watch`, `watch 185000 note`, `unwatch`)",
        "# or edited manually in GitHub.",
        "",
    ]
    for item in items:
        lines.append("[[watchlist]]")
        lines.append(f"url = {_toml_quote(item.url)}")
        lines.append(f"adapter = {_toml_quote(item.adapter)}")
        if item.note:
            lines.append(f"note = {_toml_quote(item.note)}")
        if item.target_price is not None:
            price_val = int(item.target_price) if float(item.target_price).is_integer() else item.target_price
            lines.append(f"target_price = {price_val}")
        lines.append(f"enabled = {'true' if item.enabled else 'false'}")
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")


def matches_search_filters(listing: Listing, search: SearchConfig) -> bool:
    """Return True if a scraped listing satisfies all configured search filters."""
    if search.min_price is not None and listing.price < search.min_price:
        return False
    if search.max_price is not None and listing.price > search.max_price:
        return False
    if search.min_area_sqm is not None:
        if listing.area_sqm is None or listing.area_sqm < search.min_area_sqm:
            return False

    haystack = f"{listing.title} {listing.location or ''}".lower()
    if search.keywords_include and not any(kw in haystack for kw in search.keywords_include):
        return False
    if search.keywords_exclude and any(kw in haystack for kw in search.keywords_exclude):
        return False
    return True
