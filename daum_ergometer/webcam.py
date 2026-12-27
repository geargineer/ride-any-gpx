"""Nearest public webcam lookup and live image fetching (stdlib only).

Primary catalog: foto-webcam.eu public metadata (live JPEG URLs, Alps / central
Europe). Fallback: OpenStreetMap webcam POIs via Overpass API, with direct
image URLs extracted from the operator's webcam page.
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .gpx import haversine_m

USER_AGENT = "DaumErgometerGPX/1.0 (+https://www.foto-webcam.eu/)"
FOTO_WEBCAM_METADATA_URL = "https://foto-webcam.eu/webcam/include/metadata.php?center=&wc="
OVERPASS_MIRRORS = (
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
)
_IMAGE_EXT = re.compile(r"\.(?:jpe?g|mjpg|png)(?:\?|$)", re.I)
_META_IMAGE = re.compile(
    r"""<meta[^>]+(?:property|name)\s*=\s*["'](?:og:image|twitter:image)["']"""
    r"""[^>]+content\s*=\s*["']([^"']+)["']""",
    re.I,
)
_IMG_SRC = re.compile(r"""<img[^>]+(?:data-src|src)\s*=\s*["']([^"']+)["']""", re.I)
_CAM_META_CACHE: Tuple[float, List["Webcam"]] = (0.0, [])


@dataclass
class Webcam:
    id: str
    name: str
    lat: float
    lon: float
    image_url: str
    page_url: str = ""
    title: str = ""
    source: str = "foto-webcam.eu"
    distance_m: float = 0.0

    @property
    def label(self) -> str:
        km = self.distance_m / 1000.0
        dist = f"{km:.1f} km" if km >= 1.0 else f"{km * 1000:.0f} m"
        return f"{self.name} ({dist})"


def _get_bytes(url: str, timeout: float = 12.0, max_bytes: int = 2_000_000) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(max_bytes)


def _get_json(url: str, timeout: float = 12.0) -> Any:
    return json.loads(_get_bytes(url, timeout=timeout).decode("utf-8"))


def _as_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch_foto_webcams(cache_s: float = 120.0) -> List[Webcam]:
    """Return all online cameras from the public foto-webcam.eu metadata feed."""
    global _CAM_META_CACHE
    now = time.monotonic()
    if _CAM_META_CACHE[1] and now - _CAM_META_CACHE[0] < cache_s:
        return list(_CAM_META_CACHE[1])
    data = _get_json(FOTO_WEBCAM_METADATA_URL, timeout=15.0)
    cams: List[Webcam] = []
    for raw in data.get("cams", []) if isinstance(data, dict) else []:
        if not isinstance(raw, dict) or raw.get("offline") or raw.get("hidden"):
            continue
        lat = _as_float(raw.get("latitude"))
        lon = _as_float(raw.get("longitude"))
        if lat is None or lon is None:
            continue
        local = str(raw.get("localLink") or "")
        img = str(raw.get("imgurl") or "")
        if not img and local:
            img = "https://www.foto-webcam.eu" + local.rstrip("/") + "/current/400.jpg"
        if not img:
            continue
        page = str(raw.get("link") or "")
        if not page and local:
            page = "https://www.foto-webcam.eu" + local
        cams.append(Webcam(
            id=str(raw.get("id") or img),
            name=str(raw.get("name") or raw.get("id") or "Webcam"),
            title=str(raw.get("title") or ""),
            lat=lat,
            lon=lon,
            image_url=img,
            page_url=page,
            source="foto-webcam.eu",
        ))
    _CAM_META_CACHE = (now, cams)
    return list(cams)


def _direct_image_url(url: str) -> Optional[str]:
    """Return URL if it already points to a JPEG/PNG image."""
    path = urllib.parse.urlparse(url).path.lower()
    if path.endswith((".jpg", ".jpeg", ".mjpg", ".png")):
        return url
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-63"})
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            head = resp.read(16)
        if ctype.startswith("image/") and ctype != "image/svg+xml":
            return url
        if head.startswith((b"\xff\xd8\xff", b"\x89PNG")):
            return url
    except Exception:
        pass
    return None


def _resolve_image_from_page(page_url: str) -> Optional[str]:
    """Extract a live JPEG/PNG image URL from a webcam operator's web page."""
    direct = _direct_image_url(page_url)
    if direct:
        return direct
    try:
        html = _get_bytes(page_url, timeout=10.0, max_bytes=400_000).decode("utf-8", "replace")
    except Exception:
        return None
    candidates: List[str] = []
    for pattern in (_META_IMAGE, _IMG_SRC):
        for raw in pattern.findall(html):
            url = urllib.parse.urljoin(page_url, raw.replace("&amp;", "&").strip())
            if url.startswith(("http://", "https://")) and url not in candidates:
                candidates.append(url)
    # Prefer image-looking URLs and camera feeds over logos/icons.
    candidates.sort(key=lambda u: (0 if _IMAGE_EXT.search(u) or "/cams/" in u.lower() else 1))
    for cand in candidates[:8]:
        if any(bad in cand.lower() for bad in ("logo", "icon", "sprite", ".svg", ".gif")):
            continue
        verified = _direct_image_url(cand)
        if verified:
            return verified
    return None


def fetch_osm_webcams(lat: float, lon: float, radius_m: float = 30_000.0) -> List[Webcam]:
    """Fallback: OSM webcam POIs with a resolvable direct image URL."""
    query = (
        "[out:json][timeout:15];"
        f'(node["contact:webcam"](around:{int(radius_m)},{lat:.5f},{lon:.5f});'
        f'node["amenity"="webcam"](around:{int(radius_m)},{lat:.5f},{lon:.5f}););'
        "out body;"
    )
    data: Optional[Dict[str, Any]] = None
    for mirror in OVERPASS_MIRRORS:
        try:
            url = mirror + "?" + urllib.parse.urlencode({"data": query})
            data = _get_json(url, timeout=20.0)
            break
        except Exception:
            continue
    if not isinstance(data, dict):
        return []
    candidates: List[Webcam] = []
    for elem in data.get("elements", []):
        if elem.get("type") != "node" or "lat" not in elem:
            continue
        tags = elem.get("tags") or {}
        page = str(tags.get("contact:webcam") or tags.get("url") or tags.get("website") or "")
        if not page:
            continue
        clat, clon = float(elem["lat"]), float(elem["lon"])
        candidates.append(Webcam(
            id=f"osm-{elem.get('id')}",
            name=str(tags.get("name") or tags.get("operator") or "OSM webcam"),
            title=str(tags.get("description") or ""),
            lat=clat,
            lon=clon,
            image_url="",
            page_url=page,
            source="OpenStreetMap",
            distance_m=haversine_m(lat, lon, clat, clon),
        ))
    candidates.sort(key=lambda c: c.distance_m)
    result: List[Webcam] = []
    for cam in candidates[:8]:
        img = _resolve_image_from_page(cam.page_url)
        if img:
            cam.image_url = img
            result.append(cam)
    return result


def nearest_webcam(lat: float, lon: float, osm_fallback: bool = True) -> Tuple[Optional[Webcam], List[Webcam]]:
    """Return (nearest_webcam, sorted_candidates) for the given position."""
    candidates: List[Webcam] = []
    try:
        for cam in fetch_foto_webcams():
            cam.distance_m = haversine_m(lat, lon, cam.lat, cam.lon)
            candidates.append(cam)
    except Exception:
        pass
    candidates.sort(key=lambda c: c.distance_m)
    # Only consider cameras in a realistic range; otherwise try OSM nearby.
    if not candidates or candidates[0].distance_m > 150_000:
        if osm_fallback:
            try:
                osm = fetch_osm_webcams(lat, lon)
                for cam in osm:
                    cam.distance_m = haversine_m(lat, lon, cam.lat, cam.lon)
                if osm:
                    merged = {c.id: c for c in candidates}
                    for cam in osm:
                        merged[cam.id] = cam
                    candidates = sorted(merged.values(), key=lambda c: c.distance_m)
            except Exception:
                pass
    return (candidates[0] if candidates else None), candidates


def scale_ratio(target: float, max_factor: int = 12) -> Tuple[int, int]:
    """Return integer (zoom, subsample) factors approximating a float scale."""
    if target <= 0 or max_factor < 1:
        return (1, 1)
    best = min(
        ((abs(num / den - target), num + den, num, den)
         for num in range(1, max_factor + 1)
         for den in range(1, max_factor + 1)),
        default=(float("inf"), 2, 1, 1),
    )
    return (best[2], best[3])


def fetch_image(url: str) -> bytes:
    """Download a webcam JPEG/PNG; raise on empty or non-image response."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=12.0) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        data = resp.read(2_000_000)
    if not data:
        raise ValueError("empty image")
    if not (data.startswith((b"\xff\xd8\xff", b"\x89PNG")) or "image/" in ctype):
        raise ValueError(f"not an image (Content-Type: {ctype or 'unknown'})")
    return data
