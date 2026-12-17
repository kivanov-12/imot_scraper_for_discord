"""Scraper adapter for homes.bg (Bulgarian real estate portal).

Extracts structured listing data directly from `window.__PRELOADED_STATE__`
on both search pages (`data.offers.result`) and listing detail pages (`data.offer`).
"""

from __future__ import annotations

import json
import re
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

AREA_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:m²|m2|кв\.?\s*м)", re.IGNORECASE)
OFFER_ID_RE = re.compile(r"/([a-z]{1,4}\d+)(?:[/?#]|$)", re.IGNORECASE)
PHOTO_BASE_URL = "https://g1.homes.bg/"


def _extract_preloaded_state(html: str) -> Optional[dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script"):
        text = script.string or script.get_text()
        if not text or "__PRELOADED_STATE__" not in text:
            continue
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            continue
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def _extract_rooms(title: str) -> Optional[float]:
    upper = title.upper()
    if "ЕДНОСТАЕН" in upper or "1-СТАЕН" in upper:
        return 1.0
    if "ДВУСТАЕН" in upper or "2-СТАЕН" in upper:
        return 2.0
    if "ТРИСТАЕН" in upper or "3-СТАЕН" in upper:
        return 3.0
    if "ЧЕТИРИСТАЕН" in upper or "4-СТАЕН" in upper:
        return 4.0
    if "МНОГОСТАЕН" in upper:
        return 5.0
    return None


def _extract_area(text: str) -> Optional[float]:
    match = AREA_RE.search(text)
    if not match:
        return None
    return parse_number(match.group(1))


def _compose_title(heading: str, location: Optional[str]) -> str:
    clean = " ".join(heading.split())
    if location and location.lower() not in clean.lower():
        return f"{clean} — {location}"
    return clean


def _build_photo_url(photo: Any, suffix: str = "b") -> Optional[str]:
    if not isinstance(photo, dict):
        return None
    path = str(photo.get("path") or "").lstrip("/")
    name = str(photo.get("name") or "").strip()
    if not path or not name:
        return None
    if not path.endswith("/"):
        path += "/"
    return f"{PHOTO_BASE_URL}{path}{name}{suffix}.jpg"


def _external_id(offer: dict[str, Any], url: str) -> str:
    raw_id = offer.get("id")
    offer_type = str(offer.get("type") or "").strip()
    if raw_id is not None:
        return f"{offer_type}{raw_id}"
    match = OFFER_ID_RE.search(url)
    if match:
        return match.group(1)
    return stable_id_from_url(url)


class HomesBgScraper(BaseScraper):
    """Adapter for https://www.homes.bg search results and individual offers."""

    source = "homes_bg"
    encoding = "utf-8"

    def parse_search(self, html: str, *, base_url: str) -> list[Listing]:
        state = _extract_preloaded_state(html)
        if not state:
            return []

        offers = (
            state.get("data", {})
            .get("offers", {})
            .get("result", [])
        )
        if not isinstance(offers, list):
            return []

        listings: list[Listing] = []
        seen_ids: set[str] = set()

        for item in offers:
            if not isinstance(item, dict):
                continue
            status = item.get("status")
            if status is not None and status != 1:
                continue

            url = resolve_url(base_url, item.get("viewHref"))
            if not url:
                continue

            price_obj = item.get("price") if isinstance(item.get("price"), dict) else {}
            raw_price = price_obj.get("value")
            price = parse_number(raw_price)
            if price is None or price <= 0:
                continue

            currency = str(
                price_obj.get("currency") or detect_currency(str(raw_price), default="EUR")
            ).upper()

            ext_id = _external_id(item, url)
            if ext_id in seen_ids:
                continue
            seen_ids.add(ext_id)

            heading = str(item.get("title") or "").strip()
            location = str(item.get("location") or "").strip() or None
            if not heading:
                continue

            photo = item.get("photo")
            if not photo and isinstance(item.get("photos"), list) and item["photos"]:
                photo = item["photos"][0]

            listings.append(
                Listing(
                    external_id=ext_id,
                    source=self.source,
                    url=url,
                    title=_compose_title(heading, location),
                    price=price,
                    currency=currency,
                    area_sqm=_extract_area(heading),
                    rooms=_extract_rooms(heading),
                    location=location,
                    image_url=_build_photo_url(photo, suffix="b"),
                )
            )

        return listings

    def parse_listing(self, html: str, *, url: str) -> Optional[Listing]:
        state = _extract_preloaded_state(html)
        if not state:
            return None

        offer = state.get("data", {}).get("offer")
        if not isinstance(offer, dict):
            return None

        status = offer.get("status")
        if status is not None and status != 1:
            return None

        price_obj = offer.get("price") if isinstance(offer.get("price"), dict) else {}
        raw_price = price_obj.get("value")
        price = parse_number(raw_price)
        if price is None or price <= 0:
            return None

        currency = str(
            price_obj.get("currency") or detect_currency(str(raw_price), default="EUR")
        ).upper()

        heading = str(offer.get("title") or "").strip()
        if not heading:
            return None

        address = offer.get("address") if isinstance(offer.get("address"), dict) else {}
        location = str(address.get("city") or offer.get("location") or "").strip() or None

        soup = BeautifulSoup(html, "html.parser")
        og_img = soup.find("meta", attrs={"property": "og:image"})
        image_url: Optional[str] = None
        if og_img and og_img.get("content"):
            image_url = resolve_url(url, str(og_img["content"]))
        elif isinstance(offer.get("photos"), list) and offer["photos"]:
            image_url = _build_photo_url(offer["photos"][0], suffix="o")

        return Listing(
            external_id=_external_id(offer, url),
            source=self.source,
            url=url,
            title=_compose_title(heading, location),
            price=price,
            currency=currency,
            area_sqm=_extract_area(heading),
            rooms=_extract_rooms(heading),
            location=location,
            image_url=image_url,
        )
