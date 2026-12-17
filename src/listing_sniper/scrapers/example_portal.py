"""Starter template for adding a custom CSS-selector scraper for your local portal.

How to adapt this for your target website (e.g. Idealista, Rightmove, Imobiliare, OLX, Storia):
1. Copy this file to `src/listing_sniper/scrapers/<portal_name>.py`.
2. Save one real search HTML page and one listing HTML page into `tests/fixtures/`.
3. Update the CSS selectors below (or parse `<script id="__NEXT_DATA__">` JSON!).
4. Register your new class in `src/listing_sniper/scrapers/__init__.py`.
"""

from __future__ import annotations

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


class ExamplePortalScraper(BaseScraper):
    """Example CSS-selector adapter demonstrating how to scrape a custom HTML portal."""

    source = "example_portal"

    def parse_search(self, html: str, *, base_url: str) -> list[Listing]:
        soup = BeautifulSoup(html, "html.parser")
        listings: list[Listing] = []

        for card in soup.select("article.listing-card"):
            link = card.select_one("a.listing-link")
            price_el = card.select_one(".listing-price")
            if not link or not price_el:
                continue

            url = resolve_url(base_url, link.get("href"))
            price_text = price_el.get_text(" ", strip=True)
            price = parse_number(price_text)
            if not url or price is None or price <= 0:
                continue

            area_el = card.select_one(".listing-area")
            loc_el = card.select_one(".listing-location")
            img_el = card.select_one("img")

            listings.append(
                Listing(
                    external_id=str(card.get("data-id") or stable_id_from_url(url)),
                    source=self.source,
                    url=url,
                    title=link.get_text(" ", strip=True),
                    price=price,
                    currency=detect_currency(price_text),
                    area_sqm=parse_number(area_el.get_text(" ", strip=True)) if area_el else None,
                    location=loc_el.get_text(" ", strip=True) if loc_el else None,
                    image_url=resolve_url(base_url, img_el.get("src")) if img_el else None,
                )
            )
        return listings

    def parse_listing(self, html: str, *, url: str) -> Optional[Listing]:
        soup = BeautifulSoup(html, "html.parser")
        if soup.select_one(".listing-sold-banner"):
            return None

        title_el = soup.select_one("h1.listing-title")
        price_el = soup.select_one(".listing-price")
        if not title_el or not price_el:
            return None

        price_text = price_el.get_text(" ", strip=True)
        price = parse_number(price_text)
        if price is None or price <= 0:
            return None

        area_el = soup.select_one(".listing-area")
        loc_el = soup.select_one(".listing-location")
        img_el = soup.select_one("img.listing-hero")

        return Listing(
            external_id=stable_id_from_url(url),
            source=self.source,
            url=url,
            title=title_el.get_text(" ", strip=True),
            price=price,
            currency=detect_currency(price_text),
            area_sqm=parse_number(area_el.get_text(" ", strip=True)) if area_el else None,
            location=loc_el.get_text(" ", strip=True) if loc_el else None,
            image_url=resolve_url(url, img_el.get("src")) if img_el else None,
        )
