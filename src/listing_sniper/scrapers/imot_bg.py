"""Scraper adapter for imot.bg (Bulgarian real estate portal).

Handles imot.bg specifics:
- Serves raw windows-1251 bytes even though the HTML meta tag declares utf-8.
- Search cards live under `div.ads2023 div.item[id^="ida"]` (skips news/promo cards).
- Deleted/expired listing URLs redirect (HTTP 200) to a category search page instead
  of returning HTTP 404, so `parse_listing` explicitly checks for `div.advHeader`.
"""

from __future__ import annotations

import json
import re
from typing import Optional

from bs4 import BeautifulSoup

from ..models import Listing
from .base import (
    BaseScraper,
    detect_currency,
    parse_number,
    resolve_url,
    stable_id_from_url,
)

AREA_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:кв\.?\s*м|m\s*2|m²)", re.IGNORECASE)
OBIAVA_ID_RE = re.compile(r"obiava-([a-z0-9]+)-", re.IGNORECASE)
ROOMS_RE = re.compile(r"(\d+)\s*-\s*СТАЕН", re.IGNORECASE)


def _extract_imot_id(url: str, card_id: Optional[str] = None) -> str:
    if card_id and card_id.startswith("ida") and len(card_id) > 3:
        return card_id[3:]
    match = OBIAVA_ID_RE.search(url)
    if match:
        return match.group(1)
    return stable_id_from_url(url)


def _extract_rooms(title: str) -> Optional[float]:
    match = ROOMS_RE.search(title)
    if match:
        return float(match.group(1))
    upper = title.upper()
    if "ЕДНОСТАЕН" in upper:
        return 1.0
    if "ДВУСТАЕН" in upper:
        return 2.0
    if "ТРИСТАЕН" in upper:
        return 3.0
    if "ЧЕТИРИСТАЕН" in upper:
        return 4.0
    return None


def _extract_area_from_text(text: str) -> Optional[float]:
    match = AREA_RE.search(text)
    if not match:
        return None
    return parse_number(match.group(1))


def _compose_title(heading: str, location: Optional[str]) -> str:
    clean_heading = " ".join(heading.split())
    if location and location.lower() not in clean_heading.lower():
        return f"{clean_heading} — {location}"
    return clean_heading


def _json_ld_offer_price(soup: BeautifulSoup) -> tuple[Optional[float], Optional[str]]:
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and data.get("@type") == "Offer":
            price = parse_number(data.get("price"))
            currency = str(data.get("priceCurrency") or "").upper() or None
            if price and price > 0:
                return price, currency
    return None, None


class ImotBgScraper(BaseScraper):
    """Adapter for https://www.imot.bg search results and individual listings."""

    source = "imot_bg"
    encoding = "windows-1251"

    def parse_search(self, html: str, *, base_url: str) -> list[Listing]:
        soup = BeautifulSoup(html, "html.parser")
        listings: list[Listing] = []
        seen_ids: set[str] = set()

        for card in soup.select("div.ads2023 div.item"):
            card_id = card.get("id")
            if not isinstance(card_id, str) or not card_id.startswith("ida"):
                continue

            title_link = card.select_one("a.title[href]")
            if not title_link:
                continue

            url = resolve_url(base_url, title_link.get("href"))
            if not url:
                continue

            # Extract location child without mutating the parsed tree unexpectedly
            loc_tag = title_link.find("location")
            location = " ".join(loc_tag.get_text(" ", strip=True).split()) if loc_tag else None
            heading_parts = [
                str(node).strip()
                for node in title_link.children
                if getattr(node, "name", None) != "location"
            ]
            heading = " ".join(part for part in heading_parts if part)
            if not heading:
                heading = title_link.get_text(" ", strip=True)

            # Price lives in the first <div> inside div.price (before VAT remarks)
            price_container = card.select_one("div.price")
            if not price_container:
                continue
            primary_price_el = price_container.find("div") or price_container
            price_text = primary_price_el.get_text(" ", strip=True)
            price = parse_number(price_text)
            if price is None or price <= 0:
                continue

            external_id = _extract_imot_id(url, card_id)
            if external_id in seen_ids:
                continue
            seen_ids.add(external_id)

            info_el = card.select_one("div.info")
            area_sqm = _extract_area_from_text(info_el.get_text(" ", strip=True)) if info_el else None

            img_el = card.select_one("div.photo img.pic")
            image_url = resolve_url(base_url, img_el.get("src")) if img_el else None

            listings.append(
                Listing(
                    external_id=external_id,
                    source=self.source,
                    url=url,
                    title=_compose_title(heading, location),
                    price=price,
                    currency=detect_currency(price_text, default="EUR"),
                    area_sqm=area_sqm,
                    rooms=_extract_rooms(heading),
                    location=location,
                    image_url=image_url,
                )
            )

        return listings

    def parse_listing(self, html: str, *, url: str) -> Optional[Listing]:
        soup = BeautifulSoup(html, "html.parser")

        # Deleted/expired imot.bg ads redirect to a category search page (HTTP 200)
        # that contains div.ads2023 and lacks div.advHeader.
        header = soup.select_one("div.advHeader")
        if header is None or soup.select_one("div.ads2023") is not None:
            return None

        title_el = header.select_one("div.title")
        heading = title_el.get_text(" ", strip=True) if title_el else ""
        if not heading:
            h1 = soup.select_one("h1")
            if h1:
                heading = next(h1.stripped_strings, "")
        if not heading:
            return None

        loc_el = soup.select_one("div.location")
        location = " ".join(loc_el.get_text(" ", strip=True).split()) if loc_el else None

        price: Optional[float] = None
        currency = "EUR"
        cena_el = soup.select_one("div.price div.cena")
        if cena_el:
            price_text = cena_el.get_text(" ", strip=True)
            price = parse_number(price_text)
            currency = detect_currency(price_text, default="EUR")

        if price is None or price <= 0:
            ld_price, ld_currency = _json_ld_offer_price(soup)
            if ld_price is not None:
                price = ld_price
                if ld_currency:
                    currency = ld_currency

        if price is None or price <= 0:
            return None

        area_sqm: Optional[float] = None
        for param_div in soup.select("div.adParams > div"):
            text = param_div.get_text(" ", strip=True)
            if "площ" in text.lower():
                area_sqm = _extract_area_from_text(text) or parse_number(text)
                break

        og_img = soup.find("meta", attrs={"property": "og:image"})
        image_url = resolve_url(url, og_img.get("content")) if og_img and og_img.get("content") else None

        return Listing(
            external_id=_extract_imot_id(url),
            source=self.source,
            url=url,
            title=_compose_title(heading, location),
            price=price,
            currency=currency,
            area_sqm=area_sqm,
            rooms=_extract_rooms(heading),
            location=location,
            image_url=image_url,
        )
