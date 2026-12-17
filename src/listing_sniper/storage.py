"""SQLite state persistence and change-detection engine."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .models import ChangeEvent, EventType, Listing

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS listings (
    listing_key    TEXT PRIMARY KEY,
    external_id    TEXT NOT NULL,
    source         TEXT NOT NULL,
    url            TEXT NOT NULL,
    title          TEXT NOT NULL,
    current_price  REAL NOT NULL,
    first_price    REAL NOT NULL,
    currency       TEXT NOT NULL DEFAULT 'EUR',
    area_sqm       REAL,
    rooms          REAL,
    location       TEXT,
    image_url      TEXT,
    is_watched     INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'active',
    missing_count  INTEGER NOT NULL DEFAULT 0,
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_listings_url ON listings(url);

CREATE TABLE IF NOT EXISTS price_history (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_key    TEXT NOT NULL,
    price          REAL NOT NULL,
    currency       TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    FOREIGN KEY (listing_key) REFERENCES listings(listing_key)
);

CREATE INDEX IF NOT EXISTS idx_price_history_key ON price_history(listing_key);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class ListingStore:
    """Stores scraped listings and price history in SQLite and emits ChangeEvents."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "ListingStore":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _find_existing(self, listing_key: str, url: str) -> Optional[sqlite3.Row]:
        row = self.conn.execute(
            "SELECT * FROM listings WHERE listing_key = ?",
            (listing_key,),
        ).fetchone()
        if row is not None:
            return row
        return self.conn.execute(
            "SELECT * FROM listings WHERE url = ?",
            (url,),
        ).fetchone()

    def upsert_listing(
        self,
        listing: Listing,
        *,
        is_watched: bool = False,
        note: str = "",
        target_price: Optional[float] = None,
        search_name: Optional[str] = None,
        seed_mode: bool = False,
    ) -> list[ChangeEvent]:
        """Insert or update a listing and return any resulting change events."""
        now = _utc_now_iso()
        events: list[ChangeEvent] = []
        existing = self._find_existing(listing.listing_key, listing.url)

        if existing is None:
            self.conn.execute(
                """
                INSERT INTO listings (
                    listing_key, external_id, source, url, title,
                    current_price, first_price, currency, area_sqm, rooms,
                    location, image_url, is_watched, status, missing_count,
                    first_seen_at, last_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 0, ?, ?, ?)
                """,
                (
                    listing.listing_key,
                    listing.external_id,
                    listing.source,
                    listing.url,
                    listing.title,
                    listing.price,
                    listing.price,
                    listing.currency,
                    listing.area_sqm,
                    listing.rooms,
                    listing.location,
                    listing.image_url,
                    1 if is_watched else 0,
                    now,
                    now,
                    now,
                ),
            )
            self.conn.execute(
                """
                INSERT INTO price_history (listing_key, price, currency, recorded_at)
                VALUES (?, ?, ?, ?)
                """,
                (listing.listing_key, listing.price, listing.currency, now),
            )
            self.conn.commit()

            if not seed_mode:
                events.append(
                    ChangeEvent(
                        event_type=EventType.NEW_LISTING,
                        listing=listing,
                        is_watched=is_watched,
                        first_price=listing.price,
                        note=note,
                        target_price=target_price,
                        first_seen_at=now,
                        search_name=search_name,
                    )
                )
            return events

        # Existing record found
        db_key = existing["listing_key"]
        old_price = float(existing["current_price"])
        first_price = float(existing["first_price"])
        effective_watched = bool(existing["is_watched"]) or is_watched
        was_removed = existing["status"] == "removed"
        first_seen_at = existing["first_seen_at"]

        price_changed = abs(listing.price - old_price) >= 1.0

        self.conn.execute(
            """
            UPDATE listings
            SET url = ?,
                title = ?,
                current_price = ?,
                currency = ?,
                area_sqm = COALESCE(?, area_sqm),
                rooms = COALESCE(?, rooms),
                location = COALESCE(?, location),
                image_url = COALESCE(?, image_url),
                is_watched = ?,
                status = 'active',
                missing_count = 0,
                last_seen_at = ?,
                updated_at = ?
            WHERE listing_key = ?
            """,
            (
                listing.url,
                listing.title,
                listing.price,
                listing.currency,
                listing.area_sqm,
                listing.rooms,
                listing.location,
                listing.image_url,
                1 if effective_watched else 0,
                now,
                now,
                db_key,
            ),
        )

        if price_changed:
            self.conn.execute(
                """
                INSERT INTO price_history (listing_key, price, currency, recorded_at)
                VALUES (?, ?, ?, ?)
                """,
                (db_key, listing.price, listing.currency, now),
            )

        self.conn.commit()

        if seed_mode:
            return events

        if was_removed:
            events.append(
                ChangeEvent(
                    event_type=EventType.RELISTED,
                    listing=listing,
                    is_watched=effective_watched,
                    old_price=old_price,
                    first_price=first_price,
                    note=note,
                    target_price=target_price,
                    first_seen_at=first_seen_at,
                    search_name=search_name,
                )
            )

        if price_changed:
            event_type = (
                EventType.PRICE_DROP
                if listing.price < old_price
                else EventType.PRICE_INCREASE
            )
            events.append(
                ChangeEvent(
                    event_type=event_type,
                    listing=listing,
                    is_watched=effective_watched,
                    old_price=old_price,
                    first_price=first_price,
                    note=note,
                    target_price=target_price,
                    first_seen_at=first_seen_at,
                    search_name=search_name,
                )
            )

        return events

    def mark_missing_by_url(
        self,
        url: str,
        *,
        missing_threshold: int = 2,
        note: str = "",
        target_price: Optional[float] = None,
        seed_mode: bool = False,
    ) -> Optional[ChangeEvent]:
        """Track consecutive 404/sold checks for a watched URL and emit REMOVED once confirmed."""
        row = self.conn.execute(
            "SELECT * FROM listings WHERE url = ?",
            (url,),
        ).fetchone()
        if row is None or row["status"] == "removed":
            return None

        now = _utc_now_iso()
        new_missing = int(row["missing_count"]) + 1
        reached_threshold = new_missing >= missing_threshold
        new_status = "removed" if reached_threshold else row["status"]

        self.conn.execute(
            """
            UPDATE listings
            SET missing_count = ?, status = ?, updated_at = ?
            WHERE listing_key = ?
            """,
            (new_missing, new_status, now, row["listing_key"]),
        )
        self.conn.commit()

        if not reached_threshold or seed_mode:
            return None

        listing = Listing(
            external_id=row["external_id"],
            source=row["source"],
            url=row["url"],
            title=row["title"],
            price=float(row["current_price"]),
            currency=row["currency"],
            area_sqm=row["area_sqm"],
            rooms=row["rooms"],
            location=row["location"],
            image_url=row["image_url"],
        )
        return ChangeEvent(
            event_type=EventType.REMOVED,
            listing=listing,
            is_watched=bool(row["is_watched"]),
            old_price=float(row["current_price"]),
            first_price=float(row["first_price"]),
            note=note,
            target_price=target_price,
            first_seen_at=row["first_seen_at"],
        )

    def get_price_history(self, listing_key: str) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT price, currency, recorded_at
            FROM price_history
            WHERE listing_key = ?
            ORDER BY id ASC
            """,
            (listing_key,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_summary_stats(self) -> dict[str, int]:
        row = self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active,
                SUM(CASE WHEN is_watched = 1 THEN 1 ELSE 0 END) AS watched,
                SUM(CASE WHEN status = 'removed' THEN 1 ELSE 0 END) AS removed
            FROM listings
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "active": int(row["active"] or 0),
            "watched": int(row["watched"] or 0),
            "removed": int(row["removed"] or 0),
        }
