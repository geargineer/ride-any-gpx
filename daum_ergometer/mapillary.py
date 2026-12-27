"""Minimal Mapillary API helpers (stdlib only).

Live imagery fetch uses Mapillary Graph API. A user-provided access token is
required (set in the GUI or via MAPILLARY_ACCESS_TOKEN env var).

Notes on the Graph API:
- Authenticate with ``Authorization: OAuth <token>`` for entity API calls
  (recommended over putting user tokens in query strings).
- ``bbox`` queries must cover less than 0.01 x 0.01 degrees.
- Thumbnail URLs are signed CDN URLs and expire; fetch them fresh via the API.
"""

from __future__ import annotations

import io
import json
import math
import os
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

API_BASE = "https://graph.mapillary.com"
USER_AGENT = "DaumErgometerGPX/1.0"
SEARCH_FIELDS = (
    "id,geometry,computed_geometry,compass_angle,captured_at,"
    "thumb_1024_url,thumb_512_url,thumb_256_url,is_pano"
)


@dataclass
class MapillaryImage:
    id: str
    lat: float
    lon: float
    compass_angle: Optional[float] = None
    captured_at: Optional[int] = None
    thumb_url: str = ""
    is_pano: bool = False
    thumb_urls: List[str] = field(default_factory=list)


def get_access_token(configured: str = "") -> str:
    token = (configured or "").strip()
    if token:
        return token
    return (os.environ.get("MAPILLARY_ACCESS_TOKEN") or "").strip()


def _auth_headers(access_token: str = "") -> Dict[str, str]:
    headers = {"User-Agent": USER_AGENT}
    token = (access_token or "").strip()
    if token:
        headers["Authorization"] = "OAuth " + token
    return headers


def _friendly_http_error(exc: urllib.error.HTTPError) -> str:
    detail = ""
    try:
        detail = exc.read().decode("utf-8", errors="replace").strip()
    except Exception:
        pass
    if len(detail) > 300:
        detail = detail[:300] + "..."
    code = getattr(exc, "code", "?")
    hint = ""
    if code in (401, 403) and "client secret" in detail.lower():
        hint = " (use the Client Token, not the Client Secret, from the Mapillary developer dashboard)"
    elif code == 400 and "bbox" in detail.lower():
        hint = " (try a smaller search radius)"
    return f"HTTP {code}{hint}: {detail or exc.reason}"


def _http_get_json(
    url: str,
    timeout: float = 10.0,
    access_token: str = "",
) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers=_auth_headers(access_token))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(_friendly_http_error(exc)) from exc
    try:
        return json.loads(data.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise RuntimeError("Mapillary returned an invalid JSON response.") from exc


def _bbox_for_point(lat: float, lon: float, radius_m: float) -> tuple[float, float, float, float]:
    # Small-distance approximation; Graph API requires bbox < 0.01 deg square.
    dlat = min(0.0049, radius_m / 111_320.0)
    dlon = min(0.0049, radius_m / (111_320.0 * max(0.2, math.cos(math.radians(lat)))))
    return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)  # minLon,minLat,maxLon,maxLat


def _coords_from_item(item: Dict[str, Any]) -> Optional[tuple[float, float]]:
    for key in ("computed_geometry", "geometry"):
        geom = item.get(key) or {}
        if not isinstance(geom, dict):
            continue
        coords = geom.get("coordinates") or []
        if len(coords) >= 2:
            try:
                return float(coords[0]), float(coords[1])
            except (TypeError, ValueError):
                continue
    return None


def _thumb_urls_from_item(item: Dict[str, Any]) -> List[str]:
    urls: List[str] = []
    for key in ("thumb_1024_url", "thumb_512_url", "thumb_256_url"):
        value = item.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in urls:
            urls.append(value.strip())
    return urls


def search_images_near(
    lat: float,
    lon: float,
    *,
    access_token: str,
    radius_m: float = 60.0,
    limit: int = 20,
    timeout: float = 10.0,
) -> List[MapillaryImage]:
    token = (access_token or "").strip()
    if not token:
        raise ValueError("Mapillary access token is missing.")
    min_lon, min_lat, max_lon, max_lat = _bbox_for_point(lat, lon, radius_m)
    params = {
        "fields": SEARCH_FIELDS,
        "bbox": f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}",
        "limit": str(max(1, min(50, int(limit)))),
    }
    url = API_BASE + "/images?" + urllib.parse.urlencode(params)
    payload = _http_get_json(url, timeout=timeout, access_token=token)
    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(f"Mapillary API error: {payload.get('error')}")
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    out: List[MapillaryImage] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        coords = _coords_from_item(item)
        if coords is None:
            continue
        ilon, ilat = coords
        urls = _thumb_urls_from_item(item)
        try:
            out.append(
                MapillaryImage(
                    id=str(item.get("id") or ""),
                    lat=ilat,
                    lon=ilon,
                    compass_angle=(float(item["compass_angle"]) if item.get("compass_angle") is not None else None),
                    captured_at=(int(item["captured_at"]) if item.get("captured_at") is not None else None),
                    thumb_url=urls[0] if urls else "",
                    is_pano=bool(item.get("is_pano", False)),
                    thumb_urls=urls,
                )
            )
        except Exception:
            continue
    return out


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    # initial bearing from point 1 to point 2
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlon)
    brng = math.degrees(math.atan2(x, y))
    return (brng + 360.0) % 360.0


def _angle_diff(a: float, b: float) -> float:
    d = abs((a - b) % 360.0)
    return min(d, 360.0 - d)


def _image_score(img: MapillaryImage, lat: float, lon: float, heading_deg: Optional[float]) -> tuple:
    dlat = (img.lat - lat) * 111_320.0
    dlon = (img.lon - lon) * 111_320.0 * max(0.2, math.cos(math.radians(lat)))
    dist = math.hypot(dlat, dlon)
    angle_penalty = 0.0
    if heading_deg is not None and img.compass_angle is not None:
        angle_penalty = _angle_diff(heading_deg, img.compass_angle) / 180.0  # 0..1
    return (dist + angle_penalty * 30.0, dist)


def pick_best_image(
    images: List[MapillaryImage],
    *,
    lat: float,
    lon: float,
    heading_deg: Optional[float] = None,
) -> Optional[MapillaryImage]:
    if not images:
        return None
    return min(images, key=lambda img: _image_score(img, lat, lon, heading_deg))


def download_image_bytes(url: str, timeout: float = 15.0, access_token: str = "") -> bytes:
    """Download a thumbnail. Signed CDN URLs are used as-is; graph URLs get auth."""
    token = (access_token or "").strip()
    headers = _auth_headers(token)
    host = urllib.parse.urlparse(url).netloc.lower()
    if token and "access_token=" not in url and host.endswith("graph.mapillary.com"):
        sep = "&" if "?" in url else "?"
        url = url + sep + urllib.parse.urlencode({"access_token": token})
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(_friendly_http_error(exc)) from exc


def fetch_entity_thumb_urls(image_id: str, *, access_token: str, timeout: float = 10.0) -> List[str]:
    """Query a single image entity for thumbnail URLs (bbox search can omit them)."""
    if not image_id:
        return []
    url = API_BASE + "/" + urllib.parse.quote(image_id) + "?" + urllib.parse.urlencode(
        {"fields": "id,thumb_1024_url,thumb_512_url,thumb_256_url"}
    )
    payload = _http_get_json(url, timeout=timeout, access_token=access_token)
    if not isinstance(payload, dict):
        return []
    return _thumb_urls_from_item(payload)


def fetch_best_image(
    lat: float,
    lon: float,
    *,
    access_token: str,
    radius_m: float = 60.0,
    limit: int = 20,
    heading_deg: Optional[float] = None,
    timeout: float = 15.0,
) -> tuple[bytes, MapillaryImage]:
    """Find the best nearby image and download its thumbnail bytes.

    Tries several nearby images/thumb sizes so one stale CDN URL or missing
    thumbnail field does not leave the Mapillary tab blank.
    """
    token = (access_token or "").strip()
    images = search_images_near(lat, lon, access_token=token, radius_m=radius_m, limit=limit)
    if not images:
        raise RuntimeError("No Mapillary images found near this position (no coverage).")
    ranked = sorted(images, key=lambda im: _image_score(im, lat, lon, heading_deg))
    errors: List[str] = []
    for img in ranked[:8]:
        urls = list(img.thumb_urls) or ([img.thumb_url] if img.thumb_url else [])
        if not urls:
            try:
                urls = fetch_entity_thumb_urls(img.id, access_token=token, timeout=timeout)
            except Exception as exc:
                errors.append(str(exc))
                continue
        for url in urls:
            try:
                data = download_image_bytes(url, timeout=timeout, access_token=token)
                if data:
                    return data, img
            except Exception as exc:
                errors.append(str(exc))
    summary = "; ".join(errors[:3]) if errors else "no thumbnail URLs available"
    raise RuntimeError(f"Found {len(images)} nearby image(s) but could not download a thumbnail: {summary}")


def jpeg_to_tk_compatible_bytes(image_bytes: bytes) -> tuple[Optional[bytes], str]:
    """Convert JPEG (including progressive JPEGs) into Tk-readable image bytes.

    Tk PhotoImage reads PNG, PPM/PGM and GIF natively, but not JPEG. Pillow is
    used if installed; otherwise common Linux image tools (ffmpeg, ImageMagick,
    libjpeg's djpeg) are tried. Returns ``(bytes, converter_name)`` or
    ``(None, reason)``.
    """
    if image_bytes.startswith((b"\x89PNG", b"P6\n", b"P5\n", b"GIF87a", b"GIF89a")):
        return image_bytes, "native"
    try:
        from PIL import Image  # optional, never required
        with Image.open(io.BytesIO(image_bytes)) as im:
            im = im.convert("RGB")
            out = io.BytesIO()
            im.save(out, format="PNG")
            return out.getvalue(), "Pillow"
    except ImportError:
        pass
    except Exception:
        pass

    converters = (
        (["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-f", "image2", "-vcodec", "png", "pipe:1"], b"\x89PNG"),
        (["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-f", "image2", "-vcodec", "ppm", "pipe:1"], b"P6\n"),
        (["magick", "jpg:-", "png:-"], b"\x89PNG"),
        (["convert", "jpg:-", "png:-"], b"\x89PNG"),
        (["gm", "convert", "jpg:-", "png:-"], b"\x89PNG"),
        (["djpeg", "-ppm"], b"P6\n"),
    )
    for cmd, magic in converters:
        try:
            if not shutil.which(cmd[0]):
                continue
            p = subprocess.run(cmd, input=image_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
            if p.returncode == 0 and p.stdout.startswith(magic):
                return p.stdout, cmd[0]
        except Exception:
            continue
    return None, "no JPEG converter available (install ffmpeg, ImageMagick, libjpeg djpeg, or Pillow)"
