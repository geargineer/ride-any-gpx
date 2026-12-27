"""OpenStreetMap/OpenTopoMap tile helpers (stdlib only).

Tiles are cached locally so a GPX route section can be downloaded once and
then displayed offline.
"""

from __future__ import annotations

import math
import os
import time
import urllib.request
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple

TILE_SIZE = 256
# OpenTopoMap style (OSM-based). Keep attribution visible in UI.
OPENTOPO_URL = "https://tile.opentopomap.org/{z}/{x}/{y}.png"
USER_AGENT = "DaumErgometerGPX/1.0 (+https://opentopomap.org)"


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def latlon_to_tile(lat: float, lon: float, zoom: int) -> Tuple[float, float]:
    lat = clamp(lat, -85.05112878, 85.05112878)
    n = 2 ** zoom
    x = (lon + 180.0) / 360.0 * n
    lat_rad = math.radians(lat)
    y = (1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n
    return x, y


def tile_to_latlon(x: float, y: float, zoom: int) -> Tuple[float, float]:
    n = 2 ** zoom
    lon = x / n * 360.0 - 180.0
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * y / n)))
    return math.degrees(lat_rad), lon


def latlon_to_pixel(lat: float, lon: float, zoom: int) -> Tuple[float, float]:
    tx, ty = latlon_to_tile(lat, lon, zoom)
    return tx * TILE_SIZE, ty * TILE_SIZE


def is_off_center(
    lat: float,
    lon: float,
    zoom: int,
    view_min_px: float,
    view_min_py: float,
    width: float,
    height: float,
    threshold: float = 0.10,
) -> bool:
    """True when a map point is more than ``threshold`` of the view off center.

    The check is made in canvas pixels against the currently visible area, so
    it works at any zoom level and canvas size.
    """
    px, py = latlon_to_pixel(lat, lon, zoom)
    offset_x = (px - view_min_px) - width / 2.0
    offset_y = (py - view_min_py) - height / 2.0
    return abs(offset_x) > threshold * width or abs(offset_y) > threshold * height


def choose_zoom(bounds: Tuple[float, float, float, float], width_px: int, height_px: int, pad_px: int = 40) -> int:
    min_lat, min_lon, max_lat, max_lon = bounds
    width_px = max(100, width_px - 2 * pad_px)
    height_px = max(100, height_px - 2 * pad_px)
    for zoom in range(16, 1, -1):
        x1, y1 = latlon_to_pixel(max_lat, min_lon, zoom)  # north-west
        x2, y2 = latlon_to_pixel(min_lat, max_lon, zoom)  # south-east
        if abs(x2 - x1) <= width_px and abs(y2 - y1) <= height_px:
            return zoom
    return 2


def bounds_for_points(points: Iterable[Tuple[float, float]], margin: float = 0.01) -> Optional[Tuple[float, float, float, float]]:
    pts = list(points)
    if not pts:
        return None
    lats = [p[0] for p in pts]
    lons = [p[1] for p in pts]
    min_lat, max_lat = min(lats), max(lats)
    min_lon, max_lon = min(lons), max(lons)
    # add margin; ensure non-zero span
    lat_margin = max((max_lat - min_lat) * margin, 0.002)
    lon_margin = max((max_lon - min_lon) * margin, 0.002)
    return (min_lat - lat_margin, min_lon - lon_margin, max_lat + lat_margin, max_lon + lon_margin)


def tiles_for_bounds(bounds: Tuple[float, float, float, float], zoom: int, padding_tiles: int = 1) -> List[Tuple[int, int]]:
    min_lat, min_lon, max_lat, max_lon = bounds
    x1, y1 = latlon_to_tile(max_lat, min_lon, zoom)
    x2, y2 = latlon_to_tile(min_lat, max_lon, zoom)
    min_x = int(math.floor(min(x1, x2))) - padding_tiles
    max_x = int(math.floor(max(x1, x2))) + padding_tiles
    min_y = int(math.floor(min(y1, y2))) - padding_tiles
    max_y = int(math.floor(max(y1, y2))) + padding_tiles
    n = 2 ** zoom
    tiles = []
    for x in range(min_x, max_x + 1):
        xx = x % n
        for y in range(min_y, max_y + 1):
            if 0 <= y < n:
                tiles.append((xx, y))
    return tiles


def bounds_for_canvas_view(
    route_bounds: Tuple[float, float, float, float],
    width_px: int,
    height_px: int,
    zoom: int,
    pad_px: int = 40,  # kept for API compatibility; view uses native 1:1 tile pixels
) -> Tuple[float, float, float, float]:
    """Return lat/lon bounds covering the full canvas view.

    The view is centered on the route bounds and rendered at native tile scale
    (1 screen px = 1 tile px) to avoid tile seams/gaps in Tk. This returns the
    bounds needed to fill the whole visible canvas area.
    """
    min_lat, min_lon, max_lat, max_lon = route_bounds
    x1, y1 = latlon_to_pixel(max_lat, min_lon, zoom)
    x2, y2 = latlon_to_pixel(min_lat, max_lon, zoom)
    route_min_px, route_max_px = min(x1, x2), max(x1, x2)
    route_min_py, route_max_py = min(y1, y2), max(y1, y2)
    cx = (route_min_px + route_max_px) / 2.0
    cy = (route_min_py + route_max_py) / 2.0
    center_lat, center_lon = tile_to_latlon(cx / TILE_SIZE, cy / TILE_SIZE, zoom)
    return bounds_for_center_view(center_lat, center_lon, width_px, height_px, zoom)


def bounds_for_center_view(
    center_lat: float,
    center_lon: float,
    width_px: int,
    height_px: int,
    zoom: int,
) -> Tuple[float, float, float, float]:
    """Return lat/lon bounds for a canvas-sized view centered on a point."""
    width_px = max(100, int(width_px))
    height_px = max(100, int(height_px))
    cx, cy = latlon_to_pixel(center_lat, center_lon, zoom)
    view_min_px = cx - width_px / 2.0
    view_max_px = cx + width_px / 2.0
    view_min_py = cy - height_px / 2.0
    view_max_py = cy + height_px / 2.0
    north_lat, west_lon = tile_to_latlon(view_min_px / TILE_SIZE, view_min_py / TILE_SIZE, zoom)
    south_lat, east_lon = tile_to_latlon(view_max_px / TILE_SIZE, view_max_py / TILE_SIZE, zoom)
    return (min(south_lat, north_lat), min(west_lon, east_lon), max(south_lat, north_lat), max(west_lon, east_lon))


def default_cache_dir() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "daum_ergometer", "tiles")


def tile_path(cache_dir: str, provider: str, zoom: int, x: int, y: int) -> str:
    return os.path.join(cache_dir, provider, str(zoom), str(x), f"{y}.png")


@dataclass
class DownloadResult:
    downloaded: int = 0
    cached: int = 0
    failed: int = 0
    total: int = 0
    bytes_downloaded: int = 0


def download_tiles(
    bounds: Tuple[float, float, float, float],
    zoom: int,
    cache_dir: Optional[str] = None,
    provider: str = "opentopomap",
    url_template: str = OPENTOPO_URL,
    max_tiles: int = 400,
    timeout: float = 10.0,
    delay_s: float = 0.05,
) -> DownloadResult:
    cache_dir = cache_dir or default_cache_dir()
    tiles = tiles_for_bounds(bounds, zoom, padding_tiles=1)
    result = DownloadResult(total=len(tiles))
    if len(tiles) > max_tiles:
        raise ValueError(
            f"Refusing to download {len(tiles)} tiles at zoom {zoom} (limit {max_tiles}). "
            "Zoom out / use a smaller section."
        )
    opener = urllib.request.build_opener()
    opener.addheaders = [("User-Agent", USER_AGENT)]
    for i, (x, y) in enumerate(tiles, 1):
        path = tile_path(cache_dir, provider, zoom, x, y)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            result.cached += 1
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        url = url_template.format(z=zoom, x=x, y=y)
        tmp = path + ".tmp"
        try:
            with opener.open(url, timeout=timeout) as resp:
                data = resp.read()
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)
            result.downloaded += 1
            result.bytes_downloaded += len(data)
        except Exception:
            result.failed += 1
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass
        if delay_s:
            time.sleep(delay_s)
    return result


def load_tile_image(cache_dir: str, provider: str, zoom: int, x: int, y: int) -> Optional[bytes]:
    path = tile_path(cache_dir, provider, zoom, x, y)
    if not os.path.exists(path) or os.path.getsize(path) <= 0:
        return None
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except Exception:
        return None
