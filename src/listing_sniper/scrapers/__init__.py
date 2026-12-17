"""Scraper adapter registry."""

from __future__ import annotations

from typing import Optional

from .base import BaseScraper, HttpClient
from .example_portal import ExamplePortalScraper
from .homes_bg import HomesBgScraper
from .imot_bg import ImotBgScraper
from .json_ld import JsonLdScraper

ADAPTERS: dict[str, type[BaseScraper]] = {
    "homes_bg": HomesBgScraper,
    "imot_bg": ImotBgScraper,
    "json_ld": JsonLdScraper,
    "example_portal": ExamplePortalScraper,
}


def get_adapter(name: str, client: Optional[HttpClient] = None) -> BaseScraper:
    cls = ADAPTERS.get(name)
    if cls is None:
        available = ", ".join(sorted(ADAPTERS))
        raise ValueError(f"Unknown scraper adapter '{name}'. Available: {available}")
    return cls(client=client)


def list_adapters() -> list[str]:
    return sorted(ADAPTERS)
