"""Generic JSON-LD & OpenGraph real estate scraper.

Works out-of-the-box on portals that embed schema.org JSON-LD (`RealEstateListing`,
`Apartment`, `House`, `Residence`, `Product`, `ItemList`) or OpenGraph price tags,
and serves as a clean reference implementation for custom site adapters.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from bs4 import BeautifulSoup

from ..models import Listing
from .base import (
    BaseScraper,
    detect_currency,
    parse_number,
    resolve_url,
    stable_id_from_url,
)

logger = logging.getLogger(__name__)

LISTING_SCHEMA_TYPES = {
    "RealEstateListing",
    "Apartment",
    "House",
    "SingleFamilyResidence",
    "Residence",
    "Accommodation",
    "Product",
    "Offer",
}


def _extract_json_ld_objects(soup: BeautifulSoup) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = []
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = tag.string or tag.get_text()
        if not raw or not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue

        def _collect(node: Any) -> None:
            if isinstance(node, list):
                for item in node:
                    _collect(item)
            elif isinstance(node, dict):
                if "@graph" in node and isinstance(node["@graph"], list):
                    _collect(node["@graph"])
                objects.append(node)

        _collect(parsed)
    return objects


def _schema_types(obj: dict[str, Any]) -> set[str]:
    raw_type = obj.get("@type")
    if isinstance(raw_type, str):
        return {raw_type}
    if isinstance(raw_type, list):
        return {str(t) for t in raw_type}
    return set()


def _extract_location(obj: dict[str, Any]) -> Optional[str]:
    addr = obj.get("address")
    if isinstance(addr, str):
        return addr.strip() or None
    if isinstance(addr, dict):
        parts = [
            addr.get("streetAddress"),
            addr.get("addressLocality"),
            addr.get("addressRegion"),
        ]
        joined = ", ".join(str(p).strip() for p in parts if p)
        return joined or None
    return None


def _extract_image(obj: dict[str, Any], base_url: str) -> Optional[str]:
    img = obj.get("image")
    if isinstance(img, list) and img:
        img = img[0]
    if isinstance(img, dict):
        img = img.get("url")
    if isinstance(img, str):
        return resolve_url(base_url, img)
    return None


def _extract_area(obj: dict[str, Any]) -> Optional[float]:
    floor_size = obj.get("floorSize")
    if isinstance(floor_size, dict):
        return parse_number(floor_size.get("value"))
    return parse_number(floor_size)


def _listing_from_schema(
    obj: dict[str, Any],
    *,
    source: str,
    fallback_url: str,
) -> Optional[Listing]:
    offers = obj.get("offers")
    if isinstance(offers, list) and offers:
        offers = offers[0]
    offer_dict = offers if isinstance(offers, dict) else {}

    # Check if marked sold/out-of-stock in schema.org availability
    availability = str(offer_dict.get("availability") or obj.get("availability") or "")
    if any(token in availability.lower() for token in ("soldout", "outofstock", "discontinued")):
        return None

    raw_price = offer_dict.get("price") if offer_dict else None
    if raw_price is None:
        raw_price = obj.get("price")
    price = parse_number(raw_price)
    if price is None or price <= 0:
        return None

    currency = str(
        offer_dict.get("priceCurrency")
        or obj.get("priceCurrency")
        or detect_currency(str(raw_price))
    ).upper()

    url = resolve_url(fallback_url, obj.get("url") or offer_dict.get("url")) or fallback_url
    title = str(obj.get("name") or obj.get("headline") or "").strip()
    if not title:
        return None

    external_id = str(obj.get("identifier") or obj.get("sku") or stable_id_from_url(url))
    rooms = parse_number(obj.get("numberOfRooms") or obj.get("numberOfBedrooms"))

    return Listing(
        external_id=external_id,
        source=source,
        url=url,
        title=title,
        price=price,
        currency=currency,
        area_sqm=_extract_area(obj),
        rooms=rooms,
        location=_extract_location(obj),
        image_url=_extract_image(obj, fallback_url),
    )


class JsonLdScraper(BaseScraper):
    """Extracts listings from schema.org JSON-LD blocks or OpenGraph meta tags."""

    source = "json_ld"

    def parse_search(self, html: str, *, base_url: str) -> list[Listing]:
        soup = BeautifulSoup(html, "html.parser")
        objects = _extract_json_ld_objects(soup)
        listings: list[Listing] = []
        seen_ids: set[str] = set()

        candidates: list[dict[str, Any]] = []
        for obj in objects:
            types = _schema_types(obj)
            if "ItemList" in types and isinstance(obj.get("itemListElement"), list):
                for element in obj["itemListElement"]:
                    if isinstance(element, dict):
                        item = element.get("item", element)
                        if isinstance(item, dict):
                            candidates.append(item)
            elif types & LISTING_SCHEMA_TYPES:
                candidates.append(obj)

        for candidate in candidates:
            listing = _listing_from_schema(candidate, source=self.source, fallback_url=base_url)
            if listing and listing.external_id not in seen_ids:
                seen_ids.add(listing.external_id)
                listings.append(listing)

        return listings

    def parse_listing(self, html: str, *, url: str) -> Optional[Listing]:
        soup = BeautifulSoup(html, "html.parser")
        for obj in _extract_json_ld_objects(soup):
            if _schema_types(obj) & LISTING_SCHEMA_TYPES:
                parsed = _listing_from_schema(obj, source=self.source, fallback_url=url)
                if parsed is not None:
                    return parsed
                # If availability explicitly signaled sold/out-of-stock, treat as removed
                offers = obj.get("offers")
                if isinstance(offers, dict) and "soldout" in str(offers.get("availability", "")).lower():
                    return None

        # OpenGraph / meta fallback
        def _meta(prop: str) -> Optional[str]:
            tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
            if tag and tag.get("content"):
                return str(tag["content"]).strip()
            return None

        title = _meta("og:title") or (soup.title.get_text(strip=True) if soup.title else None)
        raw_price = _meta("product:price:amount") or _meta("og:price:amount")
        price = parse_number(raw_price)
        if not title or price is None or price <= 0:
            return None

        currency = (_meta("product:price:currency") or _meta("og:price:currency") or "EUR").upper()
        return Listing(
            external_id=stable_id_from_url(url),
            source=self.source,
            url=url,
            title=title,
            price=price,
            currency=currency,
            image_url=resolve_url(url, _meta("og:image")),
        )
