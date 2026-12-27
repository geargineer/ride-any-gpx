"""Region-aware IP radio stations and playback (stdlib only).

Stations are found via the free Radio Browser API
(https://www.radio-browser.info) using the current map region (reverse geocoded
country/state plus nearby geo-tagged stations). Playback uses an installed
system audio player (mpv, ffplay, vlc, ...); no Python audio package required.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .gpx import haversine_m

USER_AGENT = "DaumErgometerGPX/1.0 (+https://www.radio-browser.info)"
RADIO_SERVERS = (
    "https://de1.api.radio-browser.info",
    "https://nl1.api.radio-browser.info",
    "https://at1.api.radio-browser.info",
    "https://fi1.api.radio-browser.info",
)
SERVER_LIST_URL = "https://all.api.radio-browser.info/json/servers"
GEOCODER_URL = "https://api.bigdatacloud.net/data/reverse-geocode-client"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"

# Preferred local audio players, in order.
PLAYERS = ("mpv", "ffplay", "vlc", "cvlc", "mplayer", "mpg123", "gst-launch-1.0", "xdg-open")


@dataclass
class RegionInfo:
    lat: float
    lon: float
    country_code: str = ""
    country: str = ""
    state: str = ""
    city: str = ""
    source: str = ""

    @property
    def label(self) -> str:
        parts = [p for p in (self.city, self.state, self.country) if p]
        if not parts:
            return f"{self.lat:.3f}, {self.lon:.3f}"
        return ", ".join(parts)


@dataclass
class Station:
    stationuuid: str
    name: str
    url: str
    url_resolved: str = ""
    codec: str = ""
    bitrate: int = 0
    countrycode: str = ""
    state: str = ""
    tags: str = ""
    homepage: str = ""
    votes: int = 0
    clickcount: int = 0
    geo_lat: Optional[float] = None
    geo_long: Optional[float] = None
    geo_distance: Optional[float] = None

    @classmethod
    def from_json(cls, raw: Dict[str, Any]) -> "Station":
        def _float(key: str) -> Optional[float]:
            try:
                val = raw.get(key)
                return float(val) if val not in (None, "") else None
            except (TypeError, ValueError):
                return None

        def _int(key: str) -> int:
            try:
                return int(raw.get(key) or 0)
            except (TypeError, ValueError):
                return 0

        return cls(
            stationuuid=str(raw.get("stationuuid") or ""),
            name=str(raw.get("name") or "Unnamed station").strip(),
            url=str(raw.get("url") or ""),
            url_resolved=str(raw.get("url_resolved") or ""),
            codec=str(raw.get("codec") or ""),
            bitrate=_int("bitrate"),
            countrycode=str(raw.get("countrycode") or ""),
            state=str(raw.get("state") or ""),
            tags=str(raw.get("tags") or ""),
            homepage=str(raw.get("homepage") or ""),
            votes=_int("votes"),
            clickcount=_int("clickcount"),
            geo_lat=_float("geo_lat"),
            geo_long=_float("geo_long"),
            geo_distance=_float("geo_distance"),
        )

    @property
    def stream_url(self) -> str:
        return self.url_resolved or self.url

    @property
    def location(self) -> str:
        parts = [p for p in (self.state, self.countrycode) if p]
        if self.geo_distance is not None and self.geo_distance <= 500_000:
            km = self.geo_distance / 1000.0
            parts.append(f"~{km:.0f} km" if km >= 1 else f"~{km * 1000:.0f} m")
        return " / ".join(parts)

    @property
    def format_info(self) -> str:
        kbps = f" {self.bitrate // 1000} kbps" if self.bitrate >= 1000 else ""
        return f"{self.codec}{kbps}".strip() or "-"


def _get_json(url: str, timeout: float = 12.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


_SERVER_CACHE: List[str] = []
_SERVER_CACHE_TS = 0.0


def _radio_server_urls() -> List[str]:
    """Discover active Radio Browser mirrors (cached), falling back to known hosts."""
    global _SERVER_CACHE, _SERVER_CACHE_TS
    if _SERVER_CACHE and time.time() - _SERVER_CACHE_TS < 3600.0:
        return list(_SERVER_CACHE)
    urls: List[str] = []
    try:
        servers = _get_json(SERVER_LIST_URL, timeout=6.0)
        if isinstance(servers, list):
            for item in servers:
                host = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
                if host and "." in host and not host.startswith("/"):
                    url = f"https://{host}"
                    if url not in urls:
                        urls.append(url)
    except Exception:
        pass
    for base in RADIO_SERVERS:
        if base not in urls:
            urls.append(base)
    _SERVER_CACHE = urls
    _SERVER_CACHE_TS = time.time()
    return list(urls)


def radio_api_get(path: str, params: Optional[Dict[str, Any]] = None,
                  timeout: float = 12.0) -> Any:
    """GET a Radio Browser API path, trying several mirrors."""
    query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None})
    errors: List[str] = []
    for base in _radio_server_urls():
        url = f"{base}{path}" + (f"?{query}" if query else "")
        try:
            return _get_json(url, timeout=timeout)
        except Exception as exc:
            errors.append(str(exc))
    raise RuntimeError("Radio Browser API unreachable (" + "; ".join(errors[:2]) + ")")


def region_for_coords(lat: float, lon: float) -> RegionInfo:
    """Reverse-geocode a map position to country / state / city."""
    params = urllib.parse.urlencode({
        "latitude": f"{lat:.5f}",
        "longitude": f"{lon:.5f}",
        "localityLanguage": "en",
    })
    try:
        data = _get_json(f"{GEOCODER_URL}?{params}", timeout=8.0)
        if isinstance(data, dict):
            return RegionInfo(
                lat=lat,
                lon=lon,
                country_code=str(data.get("countryCode") or "").upper(),
                country=str(data.get("countryName") or ""),
                state=str(data.get("principalSubdivision") or ""),
                city=str(data.get("city") or data.get("locality") or ""),
                source="BigDataCloud",
            )
    except Exception:
        pass
    try:
        params = urllib.parse.urlencode({
            "format": "jsonv2",
            "lat": f"{lat:.5f}",
            "lon": f"{lon:.5f}",
            "zoom": 10,
            "accept-language": "en",
        })
        data = _get_json(f"{NOMINATIM_URL}?{params}", timeout=8.0)
        if isinstance(data, dict):
            addr = data.get("address") or {}
            return RegionInfo(
                lat=lat,
                lon=lon,
                country_code=str(addr.get("country_code") or "").upper(),
                country=str(addr.get("country") or ""),
                state=str(addr.get("state") or addr.get("region") or ""),
                city=str(addr.get("city") or addr.get("town") or addr.get("village") or ""),
                source="Nominatim",
            )
    except Exception:
        pass
    return RegionInfo(lat=lat, lon=lon, source="coordinates only")


def search_radius_m(bounds: Optional[Tuple[float, float, float, float]],
                    lat: float, lon: float) -> float:
    """Derive a nearby-station radius from the visible map bounds."""
    if bounds:
        min_lat, min_lon, max_lat, max_lon = bounds  # (lat, lon, lat, lon)
        diag = haversine_m(min_lat, min_lon, max_lat, max_lon)
        return max(15_000.0, min(400_000.0, diag * 0.75))
    return 100_000.0


def search_stations(region: RegionInfo, radius_m: float = 100_000.0,
                    limit: int = 100) -> List[Station]:
    """Find working stations for the region: nearby geo + state + country."""
    if limit <= 0:
        return []
    queries: List[Dict[str, Any]] = []
    base: Dict[str, Any] = {
        "hidebroken": "true",
        "order": "clickcount",
        "reverse": "true",
        "limit": limit,
    }
    queries.append({
        **base,
        "geo_lat": f"{region.lat:.5f}",
        "geo_long": f"{region.lon:.5f}",
        "geo_distance": f"{max(1000.0, float(radius_m)):.0f}",
        "has_geo_info": "true",
    })
    if region.country_code:
        if region.state:
            queries.append({**base, "countrycode": region.country_code, "state": region.state})
        queries.append({**base, "countrycode": region.country_code})

    found: Dict[str, Station] = {}
    errors: List[str] = []
    for params in queries:
        try:
            rows = radio_api_get("/json/stations/search", params)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                st = Station.from_json(row)
                if not st.stream_url:
                    continue
                key = st.stationuuid or st.stream_url
                existing = found.get(key)
                if existing is None or (existing.geo_distance is None and st.geo_distance is not None):
                    found[key] = st
        except Exception as exc:
            errors.append(str(exc))
    if not found and errors:
        raise RuntimeError(errors[0])

    state_lower = region.state.casefold()
    cc_upper = region.country_code.upper()

    def sort_key(st: Station) -> tuple[int, int, int, int]:
        geo_local = (
            st.geo_distance is not None
            and st.geo_distance <= radius_m
            and region.country_code.upper() == st.countrycode.upper()
        ) if (region.country_code and st.countrycode) else (st.geo_distance is not None)
        group = 0 if geo_local else (1 if state_lower and state_lower in st.state.casefold() else 2)
        distance = int(st.geo_distance or 0) if group == 0 else 0
        return (group, distance, -st.clickcount, -st.votes)

    return sorted(found.values(), key=sort_key)[:limit]


def available_player() -> Optional[str]:
    """Return the first installed audio player command, if any."""
    for name in PLAYERS:
        if shutil.which(name):
            return name
    return None


def build_player_command(player: str, url: str) -> List[str]:
    if player == "mpv":
        return ["mpv", "--no-video", url]
    if player == "ffplay":
        return ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error", url]
    if player in ("vlc", "cvlc"):
        return ["cvlc", "--play-and-exit", url]
    if player == "mplayer":
        return ["mplayer", "-vo", "null", "-vc", "dummy", url]
    if player == "mpg123":
        return ["mpg123", url]
    if player == "gst-launch-1.0":
        return ["gst-launch-1.0", "playbin", f"uri={url}"]
    return [player, url]


class RadioPlayer:
    """Manage one external audio player process at a time."""

    def __init__(self) -> None:
        self._proc: Optional[subprocess.Popen] = None

    @property
    def is_playing(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> bool:
        proc = self._proc
        self._proc = None
        if proc is None:
            return False
        if proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:
                pass
        return True

    def play(self, url: str) -> Tuple[bool, str]:
        self.stop()
        player = available_player()
        if not player:
            return False, "No audio player found. Install mpv, ffplay, vlc or mpg123 to play streams."
        if not url:
            return False, "Station has no stream URL."
        try:
            self._proc = subprocess.Popen(
                build_player_command(player, url),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            return False, f"Could not start {player}: {exc}"
        return True, f"Playing via {player}"

    def close(self) -> None:
        self.stop()
