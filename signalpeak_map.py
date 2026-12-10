"""OSM-compliant map widget with viewport-only loading and persistent HTTP caching."""

from __future__ import annotations

import io
import re
import sqlite3
import threading
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

import requests
from PIL import Image, ImageTk, UnidentifiedImageError
from tkintermapview import TkinterMapView

from viewshed_core import APP_VERSION, portable_data_root


USER_AGENT = f"SignalPeak/{APP_VERSION} (+https://github.com/HammerheadFistpunch/SignalPeak)"
DEFAULT_TTL = 7 * 24 * 60 * 60
_CACHE_LOCK = threading.RLock()
_REQUEST_SLOTS = threading.BoundedSemaphore(4)


def _cache_path():
    directory = portable_data_root() / "cache"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "map_tiles.sqlite"


def _read_tile(url: str):
    with _CACHE_LOCK, sqlite3.connect(_cache_path(), timeout=10) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS tiles (url TEXT PRIMARY KEY, image BLOB NOT NULL, "
            "expires REAL NOT NULL, etag TEXT, modified TEXT)"
        )
        return db.execute(
            "SELECT image, expires, etag, modified FROM tiles WHERE url = ?", (url,)
        ).fetchone()


def _store_tile(url: str, image: bytes, expires: float, etag: str | None, modified: str | None):
    with _CACHE_LOCK, sqlite3.connect(_cache_path(), timeout=10) as db:
        db.execute(
            "INSERT OR REPLACE INTO tiles (url, image, expires, etag, modified) VALUES (?, ?, ?, ?, ?)",
            (url, image, expires, etag, modified),
        )


def _expiry(headers, now: float) -> float | None:
    directives = headers.get("Cache-Control", "").lower()
    if "no-store" in directives:
        return None
    if "no-cache" in directives:
        return now
    match = re.search(r"(?:^|,)\s*max-age\s*=\s*(\d+)", directives)
    if match:
        try:
            age = int(headers.get("Age", "0"))
        except ValueError:
            age = 0
        return now + max(0, int(match.group(1)) - age)
    if headers.get("Expires"):
        try:
            expiry = parsedate_to_datetime(headers["Expires"])
            return expiry.astimezone(timezone.utc).timestamp()
        except (ValueError, TypeError, OverflowError):
            pass
    return now + DEFAULT_TTL


def _tile_bytes(url: str) -> bytes:
    cached = _read_tile(url)
    now = time.time()
    if cached and cached[1] > now:
        return cached[0]
    headers = {"User-Agent": USER_AGENT}
    if cached:
        if cached[2]:
            headers["If-None-Match"] = cached[2]
        if cached[3]:
            headers["If-Modified-Since"] = cached[3]
    with _REQUEST_SLOTS:
        response = requests.get(url, headers=headers, timeout=15)
    if response.status_code == 304 and cached:
        expires = _expiry(response.headers, now)
        if expires is not None:
            _store_tile(url, cached[0], expires, cached[2], cached[3])
        return cached[0]
    response.raise_for_status()
    data = response.content
    # Verify the image before storing it. OSM may respond with an error tile.
    with Image.open(io.BytesIO(data)) as image:
        image.verify()
    expires = _expiry(response.headers, now)
    if expires is not None:
        _store_tile(url, data, expires, response.headers.get("ETag"), response.headers.get("Last-Modified"))
    return data


class SignalPeakMapView(TkinterMapView):
    def pre_cache(self):
        # tkintermapview 1.30 otherwise loads an eight-tile ring around every map.
        # OSM's public tile service prohibits prefetching tiles outside the view.
        return

    def request_image(self, zoom: int, x: int, y: int, db_cursor=None):
        try:
            if self.use_database_only:
                return super().request_image(zoom, x, y, db_cursor=db_cursor)
            url = self.tile_server.format(z=zoom, x=x, y=y)
            with Image.open(io.BytesIO(_tile_bytes(url))) as source:
                image = source.copy()
            if self.overlay_tile_server:
                overlay_url = self.overlay_tile_server.format(z=zoom, x=x, y=y)
                with Image.open(io.BytesIO(_tile_bytes(overlay_url))) as source:
                    overlay = source.convert("RGBA")
                if overlay.size != (self.tile_size, self.tile_size):
                    overlay = overlay.resize((self.tile_size, self.tile_size))
                image = image.convert("RGBA")
                image.paste(overlay, (0, 0), overlay)
            if not self.running:
                return self.empty_tile_image
            tile = ImageTk.PhotoImage(image)
            self.tile_image_cache[f"{zoom}{x}{y}"] = tile
            return tile
        except (requests.RequestException, OSError, ValueError, sqlite3.Error, UnidentifiedImageError):
            return self.empty_tile_image
