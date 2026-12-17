"""Core data models for listings, configs, and change events."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class EventType(str, Enum):
    NEW_LISTING = "new_listing"
    PRICE_DROP = "price_drop"
    PRICE_INCREASE = "price_increase"
    REMOVED = "removed"
    RELISTED = "relisted"


@dataclass(slots=True)
class Listing:
    """Normalized representation of a real estate listing across any portal."""

    external_id: str
    source: str
    url: str
    title: str
    price: float
    currency: str = "EUR"
    area_sqm: Optional[float] = None
    rooms: Optional[float] = None
    location: Optional[str] = None
    image_url: Optional[str] = None

    @property
    def listing_key(self) -> str:
        return f"{self.source}:{self.external_id}"

    @property
    def price_per_sqm(self) -> Optional[float]:
        if self.area_sqm and self.area_sqm > 0 and self.price > 0:
            return round(self.price / self.area_sqm, 2)
        return None


@dataclass(slots=True)
class SearchConfig:
    """Configuration for a saved search query."""

    name: str
    url: str
    adapter: str
    enabled: bool = True
    min_price: Optional[float] = None
    max_price: Optional[float] = None
    min_area_sqm: Optional[float] = None
    keywords_include: list[str] = field(default_factory=list)
    keywords_exclude: list[str] = field(default_factory=list)


@dataclass(slots=True)
class WatchlistItem:
    """Configuration for a specific property followed for price updates."""

    url: str
    adapter: str
    note: str = ""
    target_price: Optional[float] = None
    enabled: bool = True


@dataclass(slots=True)
class ChangeEvent:
    """Represents a meaningful state transition that should trigger an alert."""

    event_type: EventType
    listing: Listing
    is_watched: bool = False
    old_price: Optional[float] = None
    first_price: Optional[float] = None
    note: str = ""
    target_price: Optional[float] = None
    first_seen_at: Optional[str] = None
    search_name: Optional[str] = None

    @property
    def price_delta(self) -> Optional[float]:
        if self.old_price is None:
            return None
        return self.listing.price - self.old_price

    @property
    def price_delta_pct(self) -> Optional[float]:
        if self.old_price is None or self.old_price == 0:
            return None
        return ((self.listing.price - self.old_price) / self.old_price) * 100.0

    @property
    def total_drop_pct(self) -> Optional[float]:
        if self.first_price is None or self.first_price == 0:
            return None
        return ((self.listing.price - self.first_price) / self.first_price) * 100.0

    @property
    def hit_target_price(self) -> bool:
        return (
            self.target_price is not None
            and self.listing.price > 0
            and self.listing.price <= self.target_price
        )
