"""Base scraper interface, polite HTTP client, and parsing helpers."""

from __future__ import annotations

import hashlib
import logging
import os
import random
import re
import time
from abc import ABC, abstractmethod
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests

from ..models import Listing

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class ScraperError(RuntimeError):
    """Raised when a target site cannot be fetched or parsed."""


class ListingNotFoundError(ScraperError):
    """Raised when an individual listing URL returns 404/410 or is clearly delisted."""


def parse_number(value: object) -> Optional[float]:
    """Parse human-formatted prices and areas (EU or US separators) into a float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    match = re.search(r"(\d[\d\s.,\u00a0]*\d|\d)", text)
    if not match:
        return None

    num = re.sub(r"[\s\u00a0]+", "", match.group(1))
    has_dot = "." in num
    has_comma = "," in num

    if has_dot and has_comma:
        # Whichever separator appears last is the decimal separator.
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif has_comma:
        parts = num.split(",")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            num = f"{parts[0]}.{parts[1]}"
        else:
            num = num.replace(",", "")
    elif has_dot:
        parts = num.split(".")
        if len(parts) == 2 and len(parts[1]) in (1, 2):
            pass
        else:
            num = num.replace(".", "")

    try:
        return float(num)
    except ValueError:
        return None


def detect_currency(text: str, default: str = "EUR") -> str:
    """Detect currency code from a price string."""
    upper = text.upper()
    if "€" in text or "EUR" in upper or "ЕВРО" in upper:
        return "EUR"
    if "ЛВ" in upper or "BGN" in upper:
        return "BGN"
    if "$" in text or "USD" in upper:
        return "USD"
    if "£" in text or "GBP" in upper:
        return "GBP"
    if "RON" in upper or "LEI" in upper:
        return "RON"
    if "PLN" in upper or "ZŁ" in upper:
        return "PLN"
    if "CHF" in upper:
        return "CHF"
    return default


def stable_id_from_url(url: str) -> str:
    """Derive a stable external ID from a listing URL when no native ID is exposed."""
    parsed = urlparse(url)
    path_slug = parsed.path.rstrip("/").split("/")[-1]
    digits = re.findall(r"\d{4,}", path_slug)
    if digits:
        return digits[-1]
    return hashlib.sha1(f"{parsed.netloc}{parsed.path}".encode("utf-8")).hexdigest()[:12]


def resolve_url(base_url: str, href: Optional[str]) -> Optional[str]:
    if not href:
        return None
    return urljoin(base_url, href.strip())


class HttpClient:
    """Polite HTTP client with retry/backoff and optional curl_cffi TLS impersonation."""

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        min_delay: float = 0.8,
        max_delay: float = 2.0,
        max_retries: int = 3,
        use_stealth: Optional[bool] = None,
    ) -> None:
        self.timeout = timeout
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.max_retries = max_retries
        self._has_requested = False

        if use_stealth is None:
            use_stealth = os.environ.get("SNIPER_USE_STEALTH", "0") == "1"
        self.use_stealth = use_stealth

        self._session: requests.Session | None = None
        self._stealth_session = None

        if self.use_stealth:
            try:
                from curl_cffi import requests as cffi_requests  # type: ignore

                self._stealth_session = cffi_requests.Session(impersonate="chrome")
            except ImportError:
                logger.warning(
                    "SNIPER_USE_STEALTH=1 requested, but curl-cffi is not installed; "
                    "falling back to standard requests."
                )
                self.use_stealth = False

        if not self.use_stealth:
            self._session = requests.Session()
            self._session.headers.update(DEFAULT_HEADERS)

    def _polite_sleep(self) -> None:
        if self._has_requested and self.max_delay > 0:
            time.sleep(random.uniform(self.min_delay, self.max_delay))
        self._has_requested = True

    @staticmethod
    def _decode_response(resp, explicit_encoding: Optional[str] = None) -> str:
        raw: bytes = resp.content
        content_type = str(resp.headers.get("content-type", "")).lower()

        if explicit_encoding:
            if "charset=utf-8" in content_type:
                try:
                    return raw.decode("utf-8")
                except UnicodeDecodeError:
                    pass
            return raw.decode(explicit_encoding, errors="replace")

        if "charset=" in content_type:
            return resp.text

        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            fallback = getattr(resp, "apparent_encoding", None) or "utf-8"
            return raw.decode(fallback, errors="replace")

    def get_text(self, url: str, *, encoding: Optional[str] = None) -> str:
        """Fetch a URL and return its decoded HTML/JSON body."""
        last_error: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            self._polite_sleep()
            try:
                if self.use_stealth and self._stealth_session is not None:
                    resp = self._stealth_session.get(url, timeout=self.timeout)
                else:
                    assert self._session is not None
                    resp = self._session.get(url, timeout=self.timeout)

                if resp.status_code in (404, 410):
                    raise ListingNotFoundError(f"HTTP {resp.status_code} for {url}")
                if resp.status_code in (429, 500, 502, 503, 504):
                    wait = min(30.0, (2 ** attempt) + random.uniform(0.5, 1.5))
                    logger.warning(
                        "HTTP %s on %s (attempt %d/%d); retrying in %.1fs",
                        resp.status_code,
                        url,
                        attempt,
                        self.max_retries,
                        wait,
                    )
                    time.sleep(wait)
                    continue
                if resp.status_code >= 400:
                    raise ScraperError(f"HTTP {resp.status_code} fetching {url}")
                return self._decode_response(resp, explicit_encoding=encoding)
            except ListingNotFoundError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt < self.max_retries:
                    time.sleep(2 ** attempt)

        raise ScraperError(f"Failed to fetch {url} after {self.max_retries} attempts: {last_error}")


class BaseScraper(ABC):
    """Abstract adapter interface. Implement one subclass per real estate portal."""

    source: str = "generic"
    encoding: Optional[str] = None

    def __init__(self, client: Optional[HttpClient] = None) -> None:
        self.client = client or HttpClient()

    def fetch_search(self, search_url: str) -> list[Listing]:
        """Fetch and parse a search results page."""
        html = self.client.get_text(search_url, encoding=self.encoding)
        return self.parse_search(html, base_url=search_url)

    def fetch_listing(self, listing_url: str) -> Optional[Listing]:
        """Fetch and parse a single listing page. Returns None if delisted/404."""
        try:
            html = self.client.get_text(listing_url, encoding=self.encoding)
        except ListingNotFoundError:
            return None
        return self.parse_listing(html, url=listing_url)

    @abstractmethod
    def parse_search(self, html: str, *, base_url: str) -> list[Listing]:
        """Parse raw HTML/JSON from a search page into normalized Listings."""

    @abstractmethod
    def parse_listing(self, html: str, *, url: str) -> Optional[Listing]:
        """Parse raw HTML/JSON from a single listing page into a normalized Listing."""
