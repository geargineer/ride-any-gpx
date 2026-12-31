"""Interactive free-roaming on OpenStreetMap ways.

This module is stdlib-only.  It loads ridable OSM ``highway`` ways around a
starting coordinate (Overpass API with an on-disk cache), keeps a lightweight
node/way graph, finds junctions and clockwise continuation options, computes
grade from the same Gaussian averaging used by GPX routes, and exports the
ridden path as a GPX 1.1 file containing power, cadence, heart rate and the OSM
map data used.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
import threading
import time
import urllib.parse
import urllib.request
import xml.sax.saxutils as saxutils
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .dem import HeightGrid, get_glo30_dem
from .gpx import GpxPoint, gaussian_grade_pct, haversine_m
from .resistance import DEFAULT_GRADE_WINDOW_M

HIGHWAY_TYPES: Tuple[str, ...] = (
    "motorway", "trunk", "primary", "secondary",
    "tertiary", "unclassified", "service", "cycleway",
)
DEFAULT_ALLOWED_HIGHWAYS: Tuple[str, ...] = (
    "primary", "secondary", "tertiary", "unclassified", "service", "cycleway",
)
DEFAULT_ROUTE_COLOR = "#8fd3ff"  # light blue: highlighted Free-Roam OSM ways
DEFAULT_GPX_ROUTE_COLOR = "#2f6fb5"  # darker blue: GPX route line (GPX + Free-Roam tabs)

OVERPASS_URLS: Tuple[str, ...] = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
OVERPASS_USER_AGENT = "DaumErgometerFreeRoam/1.0 (+https://openstreetmap.org)"
OSM_AREA_RADIUS_DEG = 0.009  # ~1 km north/south, ~0.7-1 km east/west
CACHE_MAX_AGE_S = 7 * 24 * 3600
# Version of the Overpass query/cache layout.  Version 2 also fetches highway
# ways connected to the boundary nodes of the selected area, so junctions at
# the area edge are not truncated into false dead ends.
CACHE_VERSION = 2
APPROACH_M = 40.0  # show numbered options when this close to a junction
# Free-Roam grade artefact filter: a short elevation bump that returns to the
# local trend before the next junction is treated as DEM/GPX-noise and ignored.
# The look-ahead is at least 100 m and grows with speed to cover 20 seconds
# (bounded by the next junction and the available forward grade profile).
GRADE_ARTEFACT_LOOKAHEAD_M = 100.0
GRADE_LOOKAHEAD_SECONDS = 20.0
GRADE_ARTEFACT_SPIKE_M = 5.0
GRADE_ARTEFACT_RETURN_M = 2.0
GRADE_ARTEFACT_GRID_M = 8.0
# Dense polyline sampling for DEM-derived Free-Roam sections (GLO-30 has ~30 m
# cells, so 20 m sampling captures the road curvature without wasting CPU).
PROFILE_DEM_STEP_M = 20.0
FREE_ROAM_DEM_PAD_M = 600.0  # crop pad around the loaded OSM ways
MAX_DEM_GRIDS = 64  # bounded list of small crops kept on OsmNetwork


def default_osm_cache_dir() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "daum_ergometer", "osm_ways")


def route_project_point(
    lat: float, lon: float, points: Sequence[GpxPoint]
) -> Tuple[float, float, float, float]:
    """Project a point onto a GPX polyline.

    Returns ``(proj_lat, proj_lon, distance_m, distance_along_route_m)`` where
    the projected point lies on the nearest segment of the track.
    """
    if not points:
        return lat, lon, float("inf"), 0.0
    m_per_lat = 111320.0
    m_per_lon = 111320.0 * max(0.2, math.cos(math.radians(lat)))
    first = points[0]
    best_d2 = float("inf")
    best_lat, best_lon = first.lat, first.lon
    best_along = float(getattr(first, "distance_m", 0.0))
    prev = None
    for p in points:
        if prev is None:
            dx = (p.lon - lon) * m_per_lon
            dy = (p.lat - lat) * m_per_lat
            best_d2 = dx * dx + dy * dy
            prev = p
            continue
        ax = (prev.lon - lon) * m_per_lon
        ay = (prev.lat - lat) * m_per_lat
        bx = (p.lon - lon) * m_per_lon
        by = (p.lat - lat) * m_per_lat
        dx = bx - ax
        dy = by - ay
        den = dx * dx + dy * dy
        t = 0.0 if den <= 1e-9 else max(0.0, min(1.0, -(ax * dx + ay * dy) / den))
        qx = ax + dx * t
        qy = ay + dy * t
        d2 = qx * qx + qy * qy
        if d2 < best_d2:
            best_d2 = d2
            best_lat = prev.lat + (p.lat - prev.lat) * t
            best_lon = prev.lon + (p.lon - prev.lon) * t
            seg_len = haversine_m(prev.lat, prev.lon, p.lat, p.lon)
            best_along = float(getattr(prev, "distance_m", 0.0)) + t * seg_len
        prev = p
    return best_lat, best_lon, math.sqrt(max(0.0, best_d2)), best_along


def route_point_metrics(lat: float, lon: float, points: Sequence[GpxPoint]) -> Tuple[float, float]:
    """Return (distance_m to polyline, distance_along_route_m of the projection).

    Used to keep the GPX reference line visible only while the rider is still
    on/near the loaded GPX route, and to hide it as soon as they leave it.
    """
    _plat, _plon, dist, along = route_project_point(lat, lon, points)
    return dist, along


def route_tolerance_m(baseline_dist_m: float) -> float:
    """How far from the GPX track the rider may stray before it is left."""
    return max(30.0, float(baseline_dist_m) + 15.0)


def apply_gpx_elevations(
    nodes: Dict[int, "OsmNode"],
    gpx_points: Optional[Sequence[Tuple[float, float, float, float]]],
    max_dist_m: float = 30.0,
) -> int:
    """Use the loaded GPX track's elevations for OSM nodes close to the track.

    ``gpx_points`` contains ``(lat, lon, ele, distance_m)`` tuples.  Free-Roam
    otherwise relies on the Open-Meteo / Copernicus DEM which is noticeably
    noisier than a recorded GPX elevation (especially in narrow valleys).  For
    nodes within ``max_dist_m`` of the GPX polyline the interpolated GPX
    elevation is therefore substituted before the OSM network is used for
    grade calculation.  Returns the number of updated nodes.
    """
    if not nodes or not gpx_points or len(gpx_points) < 2:
        return 0
    pts = [(float(p[0]), float(p[1]), float(p[2])) for p in gpx_points]
    cell = 0.0012  # ~133 m north/south, ~90 m east/west at lat 47
    grid: Dict[Tuple[int, int], List[int]] = {}
    for i, (lat, lon, _ele) in enumerate(pts):
        key = (int(math.floor(lat / cell)), int(math.floor(lon / cell)))
        grid.setdefault(key, []).append(i)
    max_d2 = float(max_dist_m) ** 2
    updated = 0
    for node in nodes.values():
        cos_lat = max(0.2, math.cos(math.radians(node.lat)))
        m_per_lat = 111320.0
        m_per_lon = 111320.0 * cos_lat
        gx = int(math.floor(node.lat / cell))
        gy = int(math.floor(node.lon / cell))
        candidates: set[int] = set()
        for dx in (-2, -1, 0, 1, 2):
            for dy in (-2, -1, 0, 1, 2):
                candidates.update(grid.get((gx + dx, gy + dy), ()))
        if not candidates:
            continue
        seg_indices: set[int] = set()
        for i in candidates:
            if i > 0:
                seg_indices.add(i - 1)
            if i + 1 < len(pts):
                seg_indices.add(i)
        if not seg_indices:
            continue
        best_d2 = max_d2
        best_i = -1
        best_t = 0.0
        for j in seg_indices:
            a = pts[j]
            b = pts[j + 1]
            ax = (a[1] - node.lon) * m_per_lon
            ay = (a[0] - node.lat) * m_per_lat
            bx = (b[1] - node.lon) * m_per_lon
            by = (b[0] - node.lat) * m_per_lat
            dx = bx - ax
            dy = by - ay
            den = dx * dx + dy * dy
            t = 0.0 if den <= 1e-9 else max(0.0, min(1.0, -(ax * dx + ay * dy) / den))
            qx = ax + dx * t
            qy = ay + dy * t
            d2 = qx * qx + qy * qy
            if d2 <= best_d2:
                best_d2 = d2
                best_i = j
                best_t = t
        if best_i >= 0:
            a = pts[best_i]
            b = pts[best_i + 1]
            node.ele = a[2] + (b[2] - a[2]) * best_t
            node.ele_source = "gpx"
            updated += 1
    return updated


def _bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    x = math.sin(dlon) * math.cos(phi2)
    y = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlon)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def _cw_delta(from_deg: float, to_deg: float) -> float:
    d = (float(to_deg) - float(from_deg)) % 360.0
    return 0.0 if d >= 359.9 else d


def _angle_diff(a: float, b: float) -> float:
    d = _cw_delta(a, b)
    return min(d, 360.0 - d)


def _normalize_highways(values: Iterable[str]) -> set[str]:
    return {str(v).strip().lower() for v in values if str(v).strip()}


def _way_highways(tag: str) -> set[str]:
    return {part.strip().lower() for part in str(tag or "").split(";") if part.strip()}


@dataclass
class OsmNode:
    id: int
    lat: float
    lon: float
    ele: Optional[float] = None
    ele_source: str = ""  # "gpx", "glo30", "osm", "interpolated", ...


@dataclass
class OsmWay:
    id: int
    highway: str
    nodes: List[int]
    name: str = ""
    oneway: bool = False

    def to_dict(self) -> dict:
        return {
            "id": self.id, "highway": self.highway, "nodes": list(self.nodes),
            "name": self.name, "oneway": bool(self.oneway),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "OsmWay":
        return cls(
            id=int(data["id"]), highway=str(data.get("highway", "")),
            nodes=[int(n) for n in data.get("nodes", [])],
            name=str(data.get("name") or ""),
            oneway=bool(data.get("oneway", False)),
        )


def build_overpass_query(lat: float, lon: float, radius_deg: float = OSM_AREA_RADIUS_DEG) -> str:
    s = max(-85.0, lat - radius_deg)
    n = min(85.0, lat + radius_deg)
    lon_pad = radius_deg / max(0.2, math.cos(math.radians(lat)))
    w = max(-180.0, lon - lon_pad)
    e = min(180.0, lon + lon_pad)
    return (
        "[out:json][timeout:35];\n"
        f"way[highway]({s:.6f},{w:.6f},{n:.6f},{e:.6f})->.a;\n"
        "node(w.a)->.n;\n"
        "way[highway](bn.n)->.b;\n"
        "(.a; .b;);\n"
        "(._;>;);\nout body;"
    )


def parse_overpass(payload: dict) -> Tuple[Dict[int, OsmNode], Dict[int, OsmWay]]:
    """Parse an Overpass ``[out:json]`` response into nodes and ways."""
    nodes: Dict[int, OsmNode] = {}
    ways: Dict[int, OsmWay] = {}
    for elem in payload.get("elements", []):
        if not isinstance(elem, dict):
            continue
        kind = elem.get("type")
        try:
            eid = int(elem["id"])
        except (KeyError, TypeError, ValueError):
            continue
        if kind == "node":
            try:
                lat, lon = float(elem["lat"]), float(elem["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            tags = elem.get("tags") or {}
            ele = None
            try:
                ele = float(tags.get("ele"))
            except (TypeError, ValueError):
                pass
            nodes[eid] = OsmNode(
                id=eid, lat=lat, lon=lon, ele=ele,
                ele_source="osm" if ele is not None else "",
            )
        elif kind == "way":
            tags = elem.get("tags") or {}
            highway = str(tags.get("highway") or "")
            raw_nodes = elem.get("nodes") or []
            if not highway or len(raw_nodes) < 2:
                continue
            try:
                node_ids = [int(n) for n in raw_nodes]
            except (TypeError, ValueError):
                continue
            ways[eid] = OsmWay(
                id=eid, highway=highway, nodes=node_ids,
                name=str(tags.get("name") or ""),
                oneway=str(tags.get("oneway", "")).lower() in ("yes", "true", "1"),
            )
    return nodes, ways


def fetch_osm_area(
    lat: float, lon: float, radius_deg: float = OSM_AREA_RADIUS_DEG,
    cache_dir: Optional[str] = None, force: bool = False,
    timeout: float = 25.0,
) -> Tuple[Dict[int, OsmNode], Dict[int, OsmWay], str]:
    """Fetch OSM nodes/ways around a point, with an on-disk JSON cache."""
    cache_dir = cache_dir or default_osm_cache_dir()
    os.makedirs(cache_dir, exist_ok=True)
    # Bucket by ~2 km grid so nearby positions share the cached area.
    gx, gy = int(math.floor(lon / 0.018)), int(math.floor(lat / 0.018))
    path = os.path.join(cache_dir, f"area_{gx}_{gy}.json")
    if not force and os.path.exists(path):
        try:
            if time.time() - os.path.getmtime(path) < CACHE_MAX_AGE_S:
                with open(path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if int(data.get("query_version", 1)) < CACHE_VERSION:
                    raise ValueError("outdated OSM area cache layout")
                nodes = {int(k): OsmNode(
                    id=int(k), lat=float(v["lat"]), lon=float(v["lon"]),
                    ele=v.get("ele"),
                    ele_source="osm" if v.get("ele") is not None else "",
                ) for k, v in data.get("nodes", {}).items()}
                ways = {int(k): OsmWay.from_dict(v) for k, v in data.get("ways", {}).items()}
                if nodes and ways:
                    return nodes, ways, path
        except Exception:
            pass

    query = build_overpass_query(lat, lon, radius_deg)
    body = urllib.parse.urlencode({"data": query}).encode("utf-8")
    errors: List[str] = []
    payload = None
    for url in OVERPASS_URLS:
        try:
            req = urllib.request.Request(
                url, data=body,
                headers={"User-Agent": OVERPASS_USER_AGENT,
                         "Content-Type": "application/x-www-form-urlencoded"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    if payload is None:
        raise RuntimeError("Overpass API unavailable (" + "; ".join(errors) + ")")

    nodes, ways = parse_overpass(payload)
    data = {
        "fetched_at": time.time(),
        "query_version": CACHE_VERSION,
        "nodes": {str(n.id): {"lat": n.lat, "lon": n.lon, "ele": n.ele}
                  for n in nodes.values()},
        "ways": {str(w.id): w.to_dict() for w in ways.values()},
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, separators=(",", ":"))
    os.replace(tmp, path)
    return nodes, ways, path


def build_dem_grid(
    nodes: Dict[int, OsmNode],
    pad_m: float = FREE_ROAM_DEM_PAD_M,
    dem=None,
) -> Optional[HeightGrid]:
    """Read a small Copernicus GLO-30 crop covering all ``nodes``.

    The returned grid is native-resolution (~30 m), padded so nearby forward
    look-ahead remains covered.  Raises ``DemUnavailable`` (or any network
    error) if GLO-30 cannot be read; callers fall back to Open-Meteo.
    """
    if not nodes:
        return None
    lats = [float(n.lat) for n in nodes.values()]
    lons = [float(n.lon) for n in nodes.values()]
    reader = dem if dem is not None else get_glo30_dem()
    return reader.read_crop(
        (min(lats), min(lons), max(lats), max(lons)), pad_m=pad_m
    )


def _load_elevation_cache(path: str) -> Dict[str, float]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            return {str(k): float(v) for k, v in loaded.items()}
    except Exception:
        pass
    return {}


def _save_elevation_cache(path: str, cache: Dict[str, float]) -> None:
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        pass


def enrich_node_elevations(
    nodes: Dict[int, OsmNode],
    cache_dir: Optional[str] = None,
    fetcher: Optional[Callable[[List[Tuple[float, float]]], Tuple[List[float], str]]] = None,
    dem_grid: Optional[HeightGrid] = None,
) -> str:
    """Fill node elevations from GLO-30 first, then the shared API fallback.

    * A supplied (or prebuilt) GLO-30 :class:`HeightGrid` is sampled
      bilinearly for every node without an elevation; results go into
      ``elevations_glo30.json`` so old GLO-90 API cache entries do not mask
      the upgrade.
    * Nodes outside the GLO-30 crop (or all nodes if GLO-30 failed) fall back
      to the existing ``elevations.json`` cache / Open-Meteo GLO-90 lookup.
    * Results are cached on disk per rounded coordinate so panning/restarting
      does not repeatedly download or query elevations.
    """
    cache_dir = cache_dir or default_osm_cache_dir()
    os.makedirs(cache_dir, exist_ok=True)
    glo30_cache_path = os.path.join(cache_dir, "elevations_glo30.json")
    legacy_cache_path = os.path.join(cache_dir, "elevations.json")
    glo30_cache = _load_elevation_cache(glo30_cache_path)
    legacy_cache = _load_elevation_cache(legacy_cache_path)
    glo30_dirty = False
    legacy_dirty = False
    glo30_count = 0
    legacy_count = 0
    missing: List[Tuple[OsmNode, str]] = []

    for node in nodes.values():
        key = f"{node.lat:.6f},{node.lon:.6f}"
        cached_g30 = glo30_cache.get(key)
        if cached_g30 is not None:
            node.ele = cached_g30
            node.ele_source = "glo30"
            glo30_count += 1
            continue
        if node.ele is None and dem_grid is not None:
            value = dem_grid.sample(node.lat, node.lon)
            if value is not None and math.isfinite(value):
                node.ele = float(value)
                node.ele_source = "glo30"
                glo30_cache[key] = float(value)
                glo30_dirty = True
                glo30_count += 1
                continue
        if node.ele is not None:
            continue  # OSM <ele> or an already supplied elevation
        cached_legacy = legacy_cache.get(key)
        if cached_legacy is not None:
            node.ele = cached_legacy
            node.ele_source = "glo90_cache"
            legacy_count += 1
            continue
        missing.append((node, key))

    source = ""
    fallback_fetched = False
    if missing:
        if fetcher is None:
            from .gpx import _elevations_from_open_meteo
            fetcher = _elevations_from_open_meteo
        source = "Open-Meteo / Copernicus DEM"
        for start in range(0, len(missing), 100):
            chunk = missing[start:start + 100]
            try:
                values, source = fetcher([(n.lat, n.lon) for n, _ in chunk])
            except Exception:
                break
            fallback_fetched = True
            for (node, key), value in zip(chunk, values):
                node.ele = float(value)
                node.ele_source = "glo90"
                legacy_cache[key] = float(value)
                legacy_dirty = True
            if start + 100 < len(missing):
                time.sleep(0.15)

    if glo30_dirty:
        _save_elevation_cache(glo30_cache_path, glo30_cache)
    if legacy_dirty:
        _save_elevation_cache(legacy_cache_path, legacy_cache)

    if glo30_count:
        if fallback_fetched:
            return f"Copernicus GLO-30 + {source}"
        if legacy_count:
            return "Copernicus GLO-30 + cached GLO-90"
        return "Copernicus GLO-30 DEM"
    if fallback_fetched:
        return source
    if legacy_count:
        return "cached / GPX" if not missing else "cached / GPX (partial)"
    if missing:
        return "unresolved (DEM unavailable)"
    return "cached / GPX"


@dataclass
class CrossingOption:
    number: int
    way_id: int
    direction: int  # +1 = along way.nodes forward, -1 = backward
    node_id: int
    heading_deg: float
    label: str = ""

    @property
    def display(self) -> str:
        return f"{self.number}: {self.label or 'way'}"


@dataclass
class Crossing:
    node_id: int
    current_heading_deg: float
    options: List[CrossingOption] = field(default_factory=list)
    selected_number: Optional[int] = None

    @property
    def default_number(self) -> int:
        """Automatic choice while riding if the rider does not override it.

        Two (or fewer) possible ways -> follow way 1; more than two ways ->
        follow way 2; a dead end (no options) -> turn around (0).
        """
        count = len(self.options)
        if count == 0:
            return 0
        if count <= 2:
            return 1
        return 2

    @property
    def choice(self) -> int:
        """The option that will be taken: rider override if valid, else default."""
        if self.selected_number is not None:
            if self.selected_number == 0 or 1 <= self.selected_number <= len(self.options):
                return self.selected_number
        return self.default_number

    @property
    def overridden(self) -> bool:
        return self.selected_number is not None and self.selected_number == self.choice


@dataclass
class FreeRoamSample:
    lat: float
    lon: float
    ele: float
    timestamp: str
    power_w: float
    cadence_rpm: float
    heart_rate: int
    speed_kmh: float
    grade_pct: float
    way_id: int
    node_id: Optional[int] = None
    highway: str = ""
    name: str = ""

    def to_dict(self) -> dict:
        return {
            "lat": round(self.lat, 7), "lon": round(self.lon, 7),
            "ele": round(self.ele, 2), "time": self.timestamp,
            "power_w": round(self.power_w, 1),
            "cadence_rpm": round(self.cadence_rpm, 1),
            "heart_rate": self.heart_rate,
            "speed_kmh": round(self.speed_kmh, 1),
            "grade_pct": round(self.grade_pct, 2),
            "way_id": self.way_id, "node_id": self.node_id,
            "highway": self.highway, "name": self.name,
        }


class OsmNetwork:
    """Ridable subset of an OSM way graph."""

    def __init__(
        self,
        nodes: Optional[Dict[int, OsmNode]] = None,
        ways: Optional[Dict[int, OsmWay]] = None,
        allowed_highways: Optional[Iterable[str]] = None,
        elevation_source: str = "",
        dem_grid: Optional[HeightGrid] = None,
    ) -> None:
        self.nodes: Dict[int, OsmNode] = dict(nodes or {})
        self.ways: Dict[int, OsmWay] = dict(ways or {})
        self.allowed_highways = _normalize_highways(
            allowed_highways if allowed_highways is not None else DEFAULT_ALLOWED_HIGHWAYS
        )
        self.elevation_source = elevation_source
        self.dem_grids: List[HeightGrid] = []
        self._way_s: Dict[int, List[float]] = {}
        self._node_ways: Dict[int, List[Tuple[int, int]]] = {}
        self._fallback_ele = 0.0
        self._add_dem_grid(dem_grid)
        self._rebuild()
        self.fill_missing_elevations()

    def _add_dem_grid(self, grid: Optional[HeightGrid]) -> None:
        """Attach a small GLO-30 crop (bounded list; oldest dropped first)."""
        if grid is None:
            return
        key = (round(grid.lat_top, 7), round(grid.lon_left, 7),
               grid.width, grid.height)
        for existing in self.dem_grids:
            if (round(existing.lat_top, 7), round(existing.lon_left, 7),
                    existing.width, existing.height) == key:
                return
        self.dem_grids.append(grid)
        if len(self.dem_grids) > MAX_DEM_GRIDS:
            del self.dem_grids[0:len(self.dem_grids) - MAX_DEM_GRIDS]

    def dem_elevation_at(self, lat: float, lon: float) -> Optional[float]:
        """Bilinearly sample the most recent matching GLO-30 crop, if any."""
        for grid in reversed(self.dem_grids):
            value = grid.sample(lat, lon)
            if value is not None:
                return value
        return None

    def fill_missing_elevations(self) -> int:
        """Interpolate elevations for nodes left without one (e.g. DEM failure).

        A missing elevation must never silently become ``0 m`` sea level: that
        made Free-Roam altitude drop to zero and the grade explode.  Missing
        nodes are filled by iterative averaging from neighbouring known nodes
        along the OSM ways; disconnected leftovers get the nearest known or
        the network mean elevation.
        """
        known_vals = [float(n.ele) for n in self.nodes.values() if n.ele is not None]
        self._fallback_ele = (sum(known_vals) / len(known_vals)) if known_vals else 0.0
        missing_ids = {nid for nid, n in self.nodes.items() if n.ele is None}
        if not missing_ids:
            return 0
        if not known_vals:
            # Nothing to interpolate from; keep them unknown so a later merge
            # or prefetch with real elevations can fill them.
            return 0

        neighbors: Dict[int, List[int]] = {}
        for way in self.ways.values():
            ns = [nid for nid in way.nodes if nid in self.nodes]
            for a, b in zip(ns, ns[1:]):
                if a == b:
                    continue
                neighbors.setdefault(a, []).append(b)
                neighbors.setdefault(b, []).append(a)

        values: Dict[int, float] = {
            nid: float(n.ele) for nid, n in self.nodes.items() if n.ele is not None
        }
        pending = set(missing_ids)
        for _ in range(400):
            updates: Dict[int, float] = {}
            for nid in pending:
                ns = neighbors.get(nid)
                if not ns:
                    continue
                vals = [values[j] for j in ns if j in values]
                if vals:
                    avg = sum(vals) / len(vals)
                    previous = values.get(nid)
                    if previous is None or abs(avg - previous) > 0.01:
                        updates[nid] = avg
            if not updates:
                break
            values.update(updates)
        pending = {nid for nid in missing_ids if nid not in values}

        if pending:
            # Disconnected component without any known node: use the nearest
            # known node elevation from a coarse spatial grid, else network mean.
            cell = 0.002
            grid: Dict[Tuple[int, int], List[Tuple[float, float, float]]] = {}
            for nid, val in values.items():
                node = self.nodes.get(nid)
                if node is None:
                    continue
                key = (int(math.floor(node.lat / cell)), int(math.floor(node.lon / cell)))
                grid.setdefault(key, []).append((node.lat, node.lon, val))
            for nid in pending:
                node = self.nodes[nid]
                gx = int(math.floor(node.lat / cell))
                gy = int(math.floor(node.lon / cell))
                cos_lat = max(0.2, math.cos(math.radians(node.lat)))
                best: Optional[float] = None
                best_d2 = float("inf")
                for radius in range(0, 12):
                    for dx in range(-radius, radius + 1):
                        for dy in range(-radius, radius + 1):
                            if max(abs(dx), abs(dy)) != radius:
                                continue
                            for klat, klon, val in grid.get((gx + dx, gy + dy), ()):
                                d2 = ((klat - node.lat) ** 2
                                      + ((klon - node.lon) * cos_lat) ** 2)
                                if d2 < best_d2:
                                    best_d2 = d2
                                    best = val
                    if best is not None:
                        break
                values[nid] = best if best is not None else self._fallback_ele

        updated = 0
        for nid in missing_ids:
            val = values.get(nid)
            if val is not None:
                self.nodes[nid].ele = float(val)
                self.nodes[nid].ele_source = "interpolated"
                updated += 1
        return updated

    def _rebuild(self) -> None:
        self._way_s.clear()
        self._node_ways.clear()
        for wid, way in self.ways.items():
            if not self.way_allowed(way):
                continue
            coords = self.way_coords(way)
            s = [0.0]
            for (la1, lo1), (la2, lo2) in zip(coords, coords[1:]):
                s.append(s[-1] + haversine_m(la1, lo1, la2, lo2))
            self._way_s[wid] = s
            for idx, nid in enumerate(way.nodes):
                if nid in self.nodes:
                    self._node_ways.setdefault(nid, []).append((wid, idx))

    def way_allowed(self, way: OsmWay) -> bool:
        return bool(_way_highways(way.highway) & self.allowed_highways)

    def set_allowed_highways(self, values: Iterable[str]) -> None:
        self.allowed_highways = _normalize_highways(values)
        self._rebuild()

    def add_data(
        self,
        nodes: Dict[int, OsmNode],
        ways: Dict[int, OsmWay],
        elevation_source: str = "",
        dem_grid: Optional[HeightGrid] = None,
    ) -> int:
        """Merge another OSM fetch into this graph (used while riding).

        Existing ways/nodes are kept; new nodes and ways are added and the
        adjacency/length indexes are rebuilt so new side ways become available
        at crossings without restarting the ride.  Returns the number of new
        ways added.
        """
        for nid, node in nodes.items():
            existing = self.nodes.get(nid)
            if existing is None:
                self.nodes[nid] = node
            elif existing.ele is None and node.ele is not None:
                existing.ele = node.ele
                existing.ele_source = node.ele_source
        added = 0
        for wid, way in ways.items():
            if wid not in self.ways:
                self.ways[wid] = way
                added += 1
        if elevation_source and not self.elevation_source:
            self.elevation_source = elevation_source
        self._add_dem_grid(dem_grid)
        self._rebuild()
        self.fill_missing_elevations()
        return added

    def allowed_way_list(self) -> List[OsmWay]:
        return [w for w in self.ways.values()
                if self.way_allowed(w) and len(self._way_s.get(w.id, [])) == len(w.nodes) >= 2]

    def way_coords(self, way: OsmWay) -> List[Tuple[float, float]]:
        return [(self.nodes[n].lat, self.nodes[n].lon) for n in way.nodes if n in self.nodes]

    def way_leg_points(
        self, way_id: int, node_id: int, direction: int
    ) -> List[Tuple[float, float]]:
        """Coordinates from ``node_id`` along a way in ``direction`` to its end."""
        way = self.ways.get(way_id)
        if way is None:
            return []
        try:
            idx = way.nodes.index(node_id)
        except ValueError:
            return []
        step = 1 if direction >= 0 else -1
        out: List[Tuple[float, float]] = []
        i = idx
        while 0 <= i < len(way.nodes):
            node = self.nodes.get(way.nodes[i])
            if node is not None:
                out.append((node.lat, node.lon))
            i += step
        return out

    def way_length_m(self, way_id: int) -> float:
        s = self._way_s.get(way_id)
        return s[-1] if s else 0.0

    def is_decision_node(self, node_id: int) -> bool:
        refs = self._node_ways.get(node_id, [])
        if not refs:
            return False
        distinct_ways = {wid for wid, _ in refs}
        if len(distinct_ways) >= 2:
            return True
        # Dead end of a ridable way: still needs a turn-around option.
        wid, idx = refs[0]
        way = self.ways.get(wid)
        return bool(way and (idx == 0 or idx == len(way.nodes) - 1))

    def node_distance_on_way(self, way_id: int, node_id: int) -> Optional[float]:
        way = self.ways.get(way_id)
        if way is None:
            return None
        s = self._way_s.get(way_id)
        if s is None:
            return None
        try:
            idx = way.nodes.index(node_id)
        except ValueError:
            return None
        return s[idx] if idx < len(s) else None

    def point_on_way(self, way_id: int, pos_m: float) -> Optional[Tuple[float, float, float]]:
        """Return (lat, lon, ele) interpolated along ``way_id`` at ``pos_m``."""
        way = self.ways.get(way_id)
        s = self._way_s.get(way_id)
        if way is None or not s or len(s) != len(way.nodes):
            return None
        pos_m = max(0.0, min(s[-1], float(pos_m)))
        for i in range(1, len(s)):
            if pos_m <= s[i] or i == len(s) - 1:
                span = max(1e-6, s[i] - s[i - 1])
                t = (pos_m - s[i - 1]) / span
                a = self.nodes.get(way.nodes[i - 1])
                b = self.nodes.get(way.nodes[i])
                if a is None or b is None:
                    return None
                ea = a.ele if a.ele is not None else self._fallback_ele
                eb = b.ele if b.ele is not None else self._fallback_ele
                lat = a.lat + (b.lat - a.lat) * t
                lon = a.lon + (b.lon - a.lon) * t
                if a.ele_source == "gpx" and b.ele_source == "gpx":
                    ele = ea + (eb - ea) * t
                else:
                    # Sample the dense GLO-30 crop along the road segment so
                    # position/altitude and recorded ride history vary smoothly
                    # between OSM nodes.  GPX-matched segments keep exact GPX
                    # interpolation.
                    sampled = self.dem_elevation_at(lat, lon)
                    ele = (sampled if sampled is not None
                           else ea + (eb - ea) * t)
                return (lat, lon, ele)
        return None

    def nearest_point(
        self, lat: float, lon: float
    ) -> Optional[Tuple[int, int, float, float]]:
        """Return (way_id, direction, pos_m, distance_m) of nearest allowed way.

        ``direction`` is the way direction closest to north-ish tie-breaking;
        the caller may flip it based on heading.
        """
        best = None
        for way in self.allowed_way_list():
            s = self._way_s[way.id]
            coords = self.way_coords(way)
            for i in range(1, len(coords)):
                la1, lo1 = coords[i - 1]
                la2, lo2 = coords[i]
                seg = s[i] - s[i - 1]
                if seg <= 1e-6:
                    continue
                # Local equirectangular projection for projection parameter.
                cos_lat = max(0.1, math.cos(math.radians(lat)))
                dx = (lo2 - lo1) * cos_lat
                dy = la2 - la1
                px = (lon - lo1) * cos_lat
                py = lat - la1
                den = dx * dx + dy * dy
                t = 0.0 if den <= 1e-12 else max(0.0, min(1.0, (px * dx + py * dy) / den))
                plat = la1 + (la2 - la1) * t
                plon = lo1 + (lo2 - lo1) * t
                d = haversine_m(lat, lon, plat, plon)
                if best is None or d < best[3]:
                    best = (way.id, 1, s[i - 1] + seg * t, d)
        return best

    def crossing_options(
        self, node_id: int, current_heading_deg: float,
        incoming_way_id: Optional[int] = None, *,
        exclude_uturn_angle: bool = True,
        incoming_direction: Optional[int] = None,
    ) -> Crossing:
        """Outgoing ways at ``node_id``, numbered clockwise from current heading.

        The reverse along the current way is excluded (it is choice 0 = U-turn).
        With ``exclude_uturn_angle=False`` only the exact reverse leg of the
        incoming way is excluded; used as a silent fallback for junctions that
        would otherwise have no selectable way (e.g. a hairpin continuation).
        """
        node = self.nodes.get(node_id)
        if node is None:
            return Crossing(node_id, current_heading_deg)
        legs: List[Tuple[float, int, int, str]] = []
        seen = set()
        for wid, idx in self._node_ways.get(node_id, []):
            way = self.ways.get(wid)
            if way is None or not self.way_allowed(way):
                continue
            for direction, next_idx in ((1, idx + 1), (-1, idx - 1)):
                if not (0 <= next_idx < len(way.nodes)):
                    continue
                other = self.nodes.get(way.nodes[next_idx])
                if other is None:
                    continue
                key = (wid, direction)
                if key in seen:
                    continue
                seen.add(key)
                if (incoming_way_id is not None and incoming_direction is not None
                        and wid == incoming_way_id and direction == -incoming_direction):
                    continue  # exact reverse of the incoming way is always option 0
                heading = _bearing(node.lat, node.lon, other.lat, other.lon)
                delta = _cw_delta(current_heading_deg, heading)
                if exclude_uturn_angle and 165.0 <= delta <= 195.0:
                    continue  # essentially back the way we came -> option 0
                label = way.name or way.highway
                if way.oneway and direction < 0:
                    continue  # do not route against one-way restrictions
                legs.append((delta, wid, direction, label))
        legs.sort(key=lambda item: item[0])
        options = [
            CrossingOption(number=i, way_id=wid, direction=direction,
                           node_id=node_id, heading_deg=(current_heading_deg + delta) % 360.0,
                           label=label)
            for i, (delta, wid, direction, label) in enumerate(legs, 1)
        ]
        return Crossing(node_id, current_heading_deg, options)

    def _profile_source_on_way(self, way_id: int, pos_m: float) -> str:
        """Source tag of the point at ``pos_m`` (gpx only if both ends gpx)."""
        way = self.ways.get(way_id)
        s = self._way_s.get(way_id)
        if way is None or not s or len(s) != len(way.nodes):
            return ""
        pos_m = max(0.0, min(s[-1], float(pos_m)))
        for i in range(1, len(s)):
            if pos_m <= s[i] or i == len(s) - 1:
                span = max(1e-6, s[i] - s[i - 1])
                t = (pos_m - s[i - 1]) / span
                a = self.nodes.get(way.nodes[i - 1])
                b = self.nodes.get(way.nodes[i])
                if a is None or b is None:
                    return ""
                if t <= 1e-9:
                    return a.ele_source or ""
                if t >= 1.0 - 1e-9:
                    return b.ele_source or ""
                return "gpx" if (a.ele_source == "gpx"
                                 and b.ele_source == "gpx") else ""
        return ""

    def _walk_profile_ext(
        self, way_id: int, pos_m: float, direction: int, reach_m: float,
        choice_fn: Optional[Callable[[int, "Crossing"], Optional[int]]] = None,
    ) -> List[Tuple[float, float, float, str]]:
        """Walk like :meth:`_walk_profile`, keeping each point's source tag."""
        way = self.ways.get(way_id)
        s = self._way_s.get(way_id)
        if way is None or not s or len(s) != len(way.nodes):
            return []
        pos_m = max(0.0, min(s[-1], float(pos_m)))
        first = self.point_on_way(way_id, pos_m)
        if first is None:
            return []
        coords: List[Tuple[float, float, float, str]] = [
            (first[0], first[1], first[2],
             self._profile_source_on_way(way_id, pos_m))
        ]
        cur_way, cur_dir, cur_pos = way_id, 1 if direction >= 0 else -1, pos_m
        traveled = 0.0
        last_node: Optional[int] = None
        for _ in range(2000):
            way = self.ways.get(cur_way)
            s = self._way_s.get(cur_way)
            if way is None or not s or len(s) != len(way.nodes):
                break
            if cur_dir > 0:
                next_idx = next((i for i, sv in enumerate(s) if sv > cur_pos + 1e-4), None)
            else:
                next_idx = next(
                    (i for i in range(len(s) - 1, -1, -1) if s[i] < cur_pos - 1e-4), None
                )
            if next_idx is None:
                end_node = way.nodes[-1] if cur_dir > 0 else way.nodes[0]
                if end_node == last_node:
                    break
                prev = coords[-2] if len(coords) >= 2 else coords[0]
                heading = _bearing(prev[0], prev[1], coords[-1][0], coords[-1][1])
                crossing = self.crossing_options(
                    end_node, heading, incoming_way_id=cur_way,
                    incoming_direction=cur_dir,
                )
                if not crossing.options:
                    break
                opt_number = 1
                if choice_fn is not None:
                    chosen_num = choice_fn(end_node, crossing)
                    if chosen_num is None:
                        break
                    opt_number = int(chosen_num)
                if not (1 <= opt_number <= len(crossing.options)):
                    break
                opt = crossing.options[opt_number - 1]
                s_node = self.node_distance_on_way(opt.way_id, end_node)
                if s_node is None:
                    break
                cur_way, cur_dir, cur_pos = opt.way_id, opt.direction, s_node
                last_node = end_node
                continue
            nid = way.nodes[next_idx]
            seg = abs(s[next_idx] - cur_pos)
            node = self.nodes.get(nid)
            if node is None:
                break
            coords.append((node.lat, node.lon,
                           node.ele if node.ele is not None else coords[-1][2],
                           node.ele_source or ""))
            traveled += seg
            cur_pos = s[next_idx]
            if traveled >= reach_m:
                break
            if self.is_decision_node(nid):
                prev = coords[-2] if len(coords) >= 2 else coords[0]
                heading = _bearing(prev[0], prev[1], node.lat, node.lon)
                crossing = self.crossing_options(
                    nid, heading, incoming_way_id=cur_way,
                    incoming_direction=cur_dir,
                )
                if crossing.options:
                    opt_number = 1
                    if choice_fn is not None:
                        chosen_num = choice_fn(nid, crossing)
                        if chosen_num is None:
                            break
                        opt_number = int(chosen_num)
                    if 1 <= opt_number <= len(crossing.options):
                        opt = crossing.options[opt_number - 1]
                        s_node = self.node_distance_on_way(opt.way_id, nid)
                        if s_node is not None:
                            cur_way, cur_dir, cur_pos = opt.way_id, opt.direction, s_node
                            last_node = nid
        return coords

    def _walk_profile(
        self, way_id: int, pos_m: float, direction: int, reach_m: float,
        choice_fn: Optional[Callable[[int, "Crossing"], Optional[int]]] = None,
    ) -> List[Tuple[float, float, float]]:
        """Walk ``reach_m`` along the graph in one direction.

        Without ``choice_fn`` the first (straightest) option is followed at each
        junction (old behaviour, also used for the static part before the ride
        start).  With ``choice_fn(node_id, crossing)`` the caller can supply the
        rider's selected/default way at each junction; returning ``None`` stops
        the walk there.
        """
        return [(lat, lon, ele) for lat, lon, ele, _src in
                self._walk_profile_ext(way_id, pos_m, direction, reach_m, choice_fn)]

    def densify_profile(
        self, coords: Sequence[Sequence], step_m: float = PROFILE_DEM_STEP_M
    ) -> List[Tuple[float, float, float]]:
        """Sample DEM-derived polyline segments every ~``step_m`` metres.

        GPX-matched segments (both endpoints tagged ``gpx``) keep their exact
        linearly interpolated GPX elevations, so ground-truth GPX sections are
        not degraded by the DEM.  Other segments are sampled bilinearly from
        the small GLO-30 crops attached to this network and fall back to node
        interpolation when no crop covers a point.  Without any DEM crop the
        input points are returned unchanged.
        """
        if not coords:
            return []
        src = lambda pt: (pt[3] if len(pt) > 3 else "")
        if not self.dem_grids:
            return [(float(p[0]), float(p[1]), float(p[2])) for p in coords]
        step = max(5.0, float(step_m))
        first = coords[0]
        first_src = src(first)
        if first_src == "gpx":
            first_ele = float(first[2])
        else:
            sampled = self.dem_elevation_at(float(first[0]), float(first[1]))
            first_ele = sampled if sampled is not None else float(first[2])
        out: List[Tuple[float, float, float]] = [
            (float(first[0]), float(first[1]), first_ele)
        ]
        for i in range(len(coords) - 1):
            a, b = coords[i], coords[i + 1]
            seg = haversine_m(float(a[0]), float(a[1]), float(b[0]), float(b[1]))
            if seg < 0.5:
                continue
            a_src, b_src = src(a), src(b)
            if a_src == "gpx" and b_src == "gpx":
                out.append((float(b[0]), float(b[1]), float(b[2])))
                continue
            n = max(1, int(math.ceil(seg / step)))
            for k in range(1, n + 1):
                t = k / n
                lat = float(a[0]) + (float(b[0]) - float(a[0])) * t
                lon = float(a[1]) + (float(b[1]) - float(a[1])) * t
                if k == n and b_src == "gpx":
                    ele: Optional[float] = float(b[2])
                else:
                    ele = self.dem_elevation_at(lat, lon)
                if ele is None:
                    ele = float(a[2]) + (float(b[2]) - float(a[2])) * t
                out.append((lat, lon, float(ele)))
        return out

    def grade_profile_points(
        self, way_id: int, pos_m: float, direction: int, reach_m: float
    ) -> Tuple[List[GpxPoint], float]:
        """Build a centred elevation profile in travel direction around ``pos_m``.

        Returns (points, distance_of_current_position_in_profile). The profile
        follows connected ridable ways straight ahead in both directions so
        Gaussian averaging over 100-3000 m has data even when OSM ways are short.
        """
        fwd = self._walk_profile(way_id, pos_m, direction, reach_m)
        if not fwd:
            return [], 0.0
        bwd = self._walk_profile(way_id, pos_m, -direction, reach_m)
        coords = list(reversed(bwd[1:])) + fwd if len(bwd) > 1 else fwd
        points: List[GpxPoint] = []
        cur_pos_distance = 0.0
        for i, (lat, lon, ele) in enumerate(coords):
            if points:
                dist = haversine_m(points[-1].lat, points[-1].lon, lat, lon)
                if dist < 0.1:
                    continue
                total = points[-1].distance_m + dist
            else:
                total = 0.0
            if i == (len(bwd) - 1 if len(bwd) > 1 else 0):
                cur_pos_distance = total
            points.append(GpxPoint(lat=lat, lon=lon, ele=ele, distance_m=total))
        return points, cur_pos_distance

    def to_dict(self) -> dict:
        return {
            "allowed_highways": sorted(self.allowed_highways),
            "elevation_source": self.elevation_source,
            "nodes": {str(n.id): {"lat": n.lat, "lon": n.lon, "ele": n.ele}
                      for n in self.nodes.values()},
            "ways": {str(w.id): w.to_dict() for w in self.ways.values()},
        }


class FreeRoamRide:
    """State machine for one interactive free-roam ride."""

    def __init__(
        self,
        network: OsmNetwork,
        start_lat: float,
        start_lon: float,
        start_heading_deg: Optional[float] = None,
        approach_m: float = APPROACH_M,
        crossing_visible: Optional[Callable[[int], bool]] = None,
        grade_lookahead_m: float = GRADE_ARTEFACT_LOOKAHEAD_M,
        grade_spike_m: float = GRADE_ARTEFACT_SPIKE_M,
        grade_return_tol_m: float = GRADE_ARTEFACT_RETURN_M,
    ) -> None:
        if not network.allowed_way_list():
            raise ValueError("No ridable OSM ways available; enable more highway types or reload map data.")
        near = network.nearest_point(start_lat, start_lon)
        if near is None:
            raise ValueError("No ridable OSM way near the selected starting point.")
        self.network = network
        self.approach_m = max(10.0, float(approach_m))
        # Look-ahead grade artefact filter parameters (0 lookahead = disabled).
        self.grade_lookahead_m = max(0.0, float(grade_lookahead_m))
        self.grade_spike_m = max(0.5, float(grade_spike_m))
        self.grade_return_tol_m = max(0.2, float(grade_return_tol_m))
        # Optional predicate: only the single next decision node that is visible
        # in the current map view may trigger crossing choices.
        self.crossing_visible = crossing_visible
        self.way_id, self.direction, self.pos_m, _ = near
        if start_heading_deg is not None:
            # Choose direction whose forward bearing is closer to the heading.
            fwd = self._way_heading(1)
            bwd = self._way_heading(-1)
            if bwd is not None and (fwd is None or
                    _angle_diff(float(start_heading_deg), bwd)
                    < _angle_diff(float(start_heading_deg), fwd)):
                self.direction = -1
                self.pos_m = network.way_length_m(self.way_id) - self.pos_m
        self.traveled_m = 0.0
        self.elapsed_s = 0.0
        self.speed_mps = 0.0
        self.started_at = datetime.now(timezone.utc)
        xyz0 = network.point_on_way(self.way_id, self.pos_m)
        self.start_point: Tuple[float, float, float] = (
            xyz0 if xyz0 is not None else (float(start_lat), float(start_lon), 0.0)
        )
        self.samples: List[FreeRoamSample] = []
        self.crossing: Optional[Crossing] = None
        self.waiting = False
        self.at_dead_end = False
        self.last_junction_node: Optional[int] = None
        self._last_sample_m = -1e9
        self._lock = threading.RLock()
        # Static geometric profile behind the starting point (used only to
        # pad the grade window right at the start, before enough actual past
        # distance has been ridden).
        bwd0 = network._walk_profile_ext(
            self.way_id, self.pos_m, -self.direction, 1700.0
        )
        self._start_back_coords: List[Tuple[float, float, float]] = (
            network.densify_profile(bwd0[1:]) if len(bwd0) > 1 else []
        )

    def _way_heading(self, direction: int) -> Optional[float]:
        way = self.network.ways.get(self.way_id)
        if way is None:
            return None
        p0 = self.network.point_on_way(self.way_id, self.pos_m)
        if p0 is None:
            return None
        target = max(0.0, min(self.network.way_length_m(self.way_id),
                              self.pos_m + direction * 20.0))
        p1 = self.network.point_on_way(self.way_id, target)
        if p1 is None or (abs(p1[0] - p0[0]) < 1e-8 and abs(p1[1] - p0[1]) < 1e-8):
            return None
        return _bearing(p0[0], p0[1], p1[0], p1[1])

    def heading_deg(self) -> float:
        h = self._way_heading(self.direction)
        return 0.0 if h is None else h

    def position(self, with_grade: bool = True, window_m: float = DEFAULT_GRADE_WINDOW_M):
        """Return a ``GpxPoint``-like current position (lat, lon, ele, distance, grade)."""
        with self._lock:
            xyz = self.network.point_on_way(self.way_id, self.pos_m)
            if xyz is None:
                return GpxPoint(lat=0.0, lon=0.0, ele=0.0)
            grade = self.grade_pct(window_m) if with_grade else 0.0
            return GpxPoint(
                lat=xyz[0], lon=xyz[1], ele=xyz[2],
                distance_m=self.traveled_m, grade_pct=grade,
            )

    def _profile_forward_choice(self, node_id: int, crossing: Crossing) -> Optional[int]:
        """Way actually expected at an upcoming junction for the grade profile.

        At the current previewed junction use the rider's selected override (or
        automatic default); at junctions farther ahead use the same automatic
        default (1 for up to two ways, 2 for more than two).  A dead end or a
        selected U-turn returns ``None`` so the forward profile stops there.
        """
        current = self.crossing
        if current is not None and current.node_id == node_id:
            number = current.choice
        else:
            number = crossing.default_number
        if number <= 0 or number > len(crossing.options):
            return None
        return number

    def _next_junction_distance(self) -> Optional[float]:
        node_id, dist = self._next_decision()
        if node_id is None or not math.isfinite(dist):
            return None
        return max(0.0, float(dist))

    def _effective_lookahead_m(self) -> float:
        """At least the configured distance, or ~20 s at the current speed."""
        if self.grade_lookahead_m <= 0.0:
            return 0.0
        return max(self.grade_lookahead_m,
                   max(0.0, self.speed_mps) * GRADE_LOOKAHEAD_SECONDS)

    def _filter_grade_profile_artefacts(
        self, points: List[GpxPoint], cur_pos_distance: float, reach_m: float
    ) -> List[GpxPoint]:
        """Ignore short elevation bumps that return to the surrounding trend.

        Uses the ridden profile behind the current position (up to the Gaussian
        window) and the profile ahead only as far as the next junction.  A
        robust Theil-Sen line is fitted to that window; a contiguous excursion
        above the return tolerance whose peak exceeds the spike threshold and
        which returns to the line before the next junction / look-ahead limit
        is replaced by the baseline line.  Real climbs that do not return to
        the previous trend are left untouched.  The look-ahead is at least the
        configured distance (default 100 m) and grows with speed to cover
        about 20 seconds, never beyond the next junction.
        """
        lookahead = self._effective_lookahead_m()
        if lookahead <= 0.0 or len(points) < 4:
            return points
        fwd_avail = points[-1].distance_m - cur_pos_distance
        if fwd_avail <= 1.0:
            return points
        cap = min(lookahead, fwd_avail)
        next_junction = self._next_junction_distance()
        if next_junction is not None:
            cap = min(cap, max(0.0, next_junction - 0.5))
        if cap < 5.0:
            return points
        half = max(10.0, float(reach_m) - 40.0)
        back_avail = cur_pos_distance - points[0].distance_m
        back = min(half, max(0.0, back_avail))
        start = cur_pos_distance - back
        end = cur_pos_distance + cap
        if end - start < 30.0:
            return points

        # Uniform resampling (8 m grid) for stable robust statistics.
        step = GRADE_ARTEFACT_GRID_M
        n = max(2, int(math.ceil((end - start) / step)))
        step = (end - start) / n
        xs = [start + i * step for i in range(n + 1)]
        ys: List[float] = []
        j = 0
        last = len(points) - 1
        for x in xs:
            while j < last and points[j + 1].distance_m < x:
                j += 1
            a = points[j]
            b = points[min(last, j + 1)]
            if x <= a.distance_m:
                ys.append(float(a.ele))
            elif x >= b.distance_m:
                ys.append(float(b.ele))
            else:
                ds = b.distance_m - a.distance_m
                t = 0.0 if ds <= 1e-9 else (x - a.distance_m) / ds
                ys.append(float(a.ele) + (float(b.ele) - float(a.ele)) * t)

        # Robust linear baseline via Theil-Sen (median of pairwise slopes).
        slopes: List[float] = []
        m = len(xs)
        for i in range(m):
            xi, yi = xs[i], ys[i]
            for k in range(i + 1, m):
                dx = xs[k] - xi
                if dx > step * 0.5:
                    slopes.append((ys[k] - yi) / dx)
        if not slopes:
            return points
        slope = statistics.median(slopes)
        intercept = statistics.median(y - slope * x for x, y in zip(xs, ys))
        residuals = [y - (intercept + slope * x) for x, y in zip(xs, ys)]

        tol = self.grade_return_tol_m
        spike = self.grade_spike_m
        max_width = max(200.0, lookahead)
        flagged: List[Tuple[float, float, float]] = []
        i = 0
        while i < m:
            if abs(residuals[i]) <= tol:
                i += 1
                continue
            sign = 1.0 if residuals[i] > 0 else -1.0
            j = i
            while j + 1 < m and residuals[j + 1] * sign > tol:
                j += 1
            before_ok = i > 0 and abs(residuals[i - 1]) <= tol
            after_ok = j + 1 < m and abs(residuals[j + 1]) <= tol
            peak = max(abs(residuals[k]) for k in range(i, j + 1))
            width = xs[j] - xs[i]
            if before_ok and after_ok and peak >= spike and width <= max_width:
                flagged.append((xs[i], xs[j], sign))
            i = j + 1
        if not flagged:
            return points

        # Replace flagged profile elevations by the fitted baseline line.
        for p in points:
            for x0, x1, sign in flagged:
                if x0 - step <= p.distance_m <= x1 + step:
                    base = intercept + slope * p.distance_m
                    residual = float(p.ele) - base
                    if sign * residual > tol * 0.5 or (x0 <= p.distance_m <= x1):
                        p.ele = base
                    break
        return points

    def _grade_profile_points(self, reach_m: float) -> Tuple[List[GpxPoint], float]:
        """Known elevation profile around the current position.

        Behind the rider the actual ridden track (the recorded samples from the
        starting point) is used, matching the GPX-route behaviour.  Only the
        part ahead is extrapolated along the known current way and the
        selected/default continuation, instead of guessing arbitrary roads in
        both directions.
        """
        fwd_ext = self.network._walk_profile_ext(
            self.way_id, self.pos_m, self.direction, reach_m,
            choice_fn=self._profile_forward_choice,
        )
        if not fwd_ext:
            return [], 0.0
        # Dense DEM sampling only on the dynamic forward part (ridden history
        # already consists of actual samples).  It stops at the next junction
        # unless a selected/default continuation is known, in which case the
        # sampled path follows that choice.
        fwd = self.network.densify_profile(fwd_ext)
        current = fwd[0]

        # Build the path behind the current position (current -> past ...).
        chain: List[Tuple[float, float, float]] = [current]
        acc = 0.0
        prev = current

        def push(pt: Tuple[float, float, float]) -> None:
            nonlocal acc, prev
            dist = haversine_m(prev[0], prev[1], pt[0], pt[1])
            if dist > 0.05:
                acc += dist
                chain.append(pt)
                prev = pt

        limit = reach_m + 40.0
        for sample in reversed(self.samples):
            push((sample.lat, sample.lon, sample.ele))
            if acc >= limit:
                break
        if acc < limit:
            # Only near the start: use the start point and the static network
            # continuation before it to keep the averaging window complete.
            push(self.start_point)
            if acc < limit:
                for pt in self._start_back_coords:
                    push(pt)
                    if acc >= limit:
                        break
        behind = list(reversed(chain))[:-1]  # oldest past ... just before current
        coords = behind + list(fwd)
        current_index = len(behind)

        points: List[GpxPoint] = []
        cur_pos_distance = 0.0
        for i, (lat, lon, ele) in enumerate(coords):
            if points:
                dist = haversine_m(points[-1].lat, points[-1].lon, lat, lon)
                if dist < 0.1:
                    if i == current_index:
                        cur_pos_distance = points[-1].distance_m
                    continue
                total = points[-1].distance_m + dist
            else:
                total = 0.0
            if i == current_index:
                cur_pos_distance = total
            points.append(GpxPoint(lat=lat, lon=lon, ele=ele, distance_m=total))
        points = self._filter_grade_profile_artefacts(points, cur_pos_distance, reach_m)
        return points, cur_pos_distance

    def grade_pct(self, window_m: float = DEFAULT_GRADE_WINDOW_M) -> float:
        """Gaussian-averaged grade in travel direction, same as GPX routes."""
        with self._lock:
            reach = max(60.0, float(window_m) / 2.0 + 40.0)
            pts, cur_d = self._grade_profile_points(reach)
            if len(pts) < 2:
                return 0.0
            return gaussian_grade_pct(pts, cur_d, window_m)

    def _way_continues_past(self, node_id: int) -> bool:
        """True if the current way itself continues beyond ``node_id``."""
        way = self.network.ways.get(self.way_id)
        if way is None:
            return False
        try:
            idx = way.nodes.index(node_id)
        except ValueError:
            return False
        nxt = idx + (1 if self.direction >= 0 else -1)
        return 0 <= nxt < len(way.nodes)

    def _next_decision(self) -> Tuple[Optional[int], float]:
        way = self.network.ways.get(self.way_id)
        if way is None:
            return None, float("inf")
        s = self.network._way_s.get(self.way_id)
        if not s:
            return None, float("inf")
        candidates = []
        for idx, nid in enumerate(way.nodes):
            if not self.network.is_decision_node(nid):
                continue
            if idx >= len(s):
                continue
            delta = (s[idx] - self.pos_m) * self.direction
            if delta > 0.5 and nid != self.last_junction_node:
                candidates.append((delta, nid))
        if not candidates:
            return None, float("inf")
        candidates.sort()
        return candidates[0][1], candidates[0][0]

    def _is_crossing_visible(self, node_id: int) -> bool:
        if self.crossing_visible is None:
            return True
        try:
            return bool(self.crossing_visible(node_id))
        except Exception:
            return True

    def _refresh_crossing(self, node_id: int) -> None:
        # Use the direction of the current way arriving AT the junction node,
        # not a look-ahead from the current position: on short/curved ways the
        # look-ahead heading can be wrong and would expose the way back as a
        # numbered option instead of the U-turn (0).
        heading = self._node_incoming_heading(node_id)
        if heading is None:
            heading = self.heading_deg()
        prev = self.crossing
        crossing = self.network.crossing_options(
            node_id, heading, incoming_way_id=self.way_id,
            incoming_direction=self.direction,
        )
        # Preserve a rider override while still approaching the same junction
        # (e.g. when OSM ways are merged in the background).
        if prev is not None and prev.node_id == node_id and prev.selected_number is not None:
            crossing.selected_number = prev.selected_number
        self.crossing = crossing
        # 0 is always U-turn on the current way; 1..N are clockwise options.

    def select_option(self, number: int) -> bool:
        """Choose/override the upcoming junction option at any time before it.

        ``0`` turns around, ``1..N`` follow the numbered way.  This only stores
        the preference; the ride keeps moving and applies it automatically on
        reaching the junction.  It can be changed again before the junction.
        """
        with self._lock:
            crossing = self.crossing
            if crossing is None:
                return False
            try:
                number = int(number)
            except (TypeError, ValueError):
                return False
            if number == 0 or 1 <= number <= len(crossing.options):
                crossing.selected_number = number
                return True
            return False

    def _node_incoming_heading(self, node_id: int) -> Optional[float]:
        """Heading of the current way just before reaching ``node_id``."""
        way = self.network.ways.get(self.way_id)
        if way is None:
            return None
        try:
            idx = way.nodes.index(node_id)
        except ValueError:
            return self.heading_deg()
        prev_idx = idx - self.direction
        if 0 <= prev_idx < len(way.nodes):
            a = self.network.nodes.get(way.nodes[prev_idx])
            b = self.network.nodes.get(node_id)
            if a is not None and b is not None:
                return _bearing(a.lat, a.lon, b.lat, b.lon)
        return self.heading_deg()

    def _fallback_continuation(self, node_id: int) -> Optional[Crossing]:
        """Silent continuation when normal junction options are empty.

        If the current way ends and another allowed outgoing way exists but was
        filtered as an extreme-angle turn (e.g. hairpin/switchback), follow the
        straightest such leg without showing a 0-only junction.  Returns None
        when there is genuinely no outgoing way (true dead end).
        """
        heading = self._node_incoming_heading(node_id)
        if heading is None:
            heading = self.heading_deg()
        crossing = self.network.crossing_options(
            node_id, heading, incoming_way_id=self.way_id,
            exclude_uturn_angle=False, incoming_direction=self.direction,
        )
        if not crossing.options:
            return None
        best = min(
            crossing.options, key=lambda opt: _angle_diff(heading, opt.heading_deg)
        )
        crossing.selected_number = best.number
        return crossing

    def _is_stopped_at_dead_end(self) -> bool:
        way = self.network.ways.get(self.way_id)
        s = self.network._way_s.get(self.way_id)
        if way is None or not s or len(s) != len(way.nodes):
            return False
        end_node = way.nodes[-1] if self.direction > 0 else way.nodes[0]
        end_pos = s[-1] if self.direction > 0 else 0.0
        return (abs(self.pos_m - end_pos) <= 0.75
                and self.last_junction_node == end_node)

    def _move_along(self, distance_m: float) -> None:
        distance_m = max(0.0, float(distance_m))
        if distance_m <= 0.0:
            return
        old_pos = self.pos_m
        new_pos = old_pos + self.direction * distance_m
        length = self.network.way_length_m(self.way_id)
        if length > 0:
            new_pos = max(0.0, min(length, new_pos))
        self.pos_m = new_pos
        # At a dead end (no continuation) the position clamps; don't keep
        # accumulating distance while the marker cannot move.
        moved = abs(new_pos - old_pos)
        self.traveled_m += moved
        if moved > 0.01:
            self.at_dead_end = False

    def _apply_choice(self, crossing: Crossing, number: int) -> bool:
        """Apply 0 (U-turn) or 1..N (way) at the crossing's junction."""
        node_id = crossing.node_id
        if number != 0:
            if number < 1 or number > len(crossing.options):
                number = crossing.default_number
            if number != 0:
                opt = crossing.options[number - 1]
                s_node = self.network.node_distance_on_way(opt.way_id, node_id)
                if s_node is None:
                    return False
                self.way_id = opt.way_id
                self.direction = opt.direction
                self.pos_m = max(0.0, min(self.network.way_length_m(opt.way_id),
                                          s_node + opt.direction * 1.0))
                self.last_junction_node = node_id
                self.crossing = None
                self.waiting = False
                self.at_dead_end = False
                self._last_sample_m = -1e9
                return True
        # number == 0: turn around on the current way
        self.direction = -self.direction
        self.last_junction_node = None
        self.crossing = None
        self.waiting = False
        self.at_dead_end = False
        self._last_sample_m = -1e9
        return True

    def _auto_pass_node(self, node_id: int) -> bool:
        """Ride on through an ignored (invisible) decision node without stopping.

        Mid-way junctions are simply passed on the current way; at a way end the
        straight-ahead continuation (option 1) is taken automatically.  Empty
        option junctions are ignored (never auto-turned).
        """
        way = self.network.ways.get(self.way_id)
        s = self.network._way_s.get(self.way_id)
        if way is not None and s:
            try:
                idx = way.nodes.index(node_id)
            except ValueError:
                idx = -1
            end_idx = len(way.nodes) - 1 if self.direction > 0 else 0
            if 0 <= idx < len(way.nodes) and idx != end_idx:
                # Current way continues past the junction: no choice needed.
                self.last_junction_node = node_id
                return False
        heading = self._node_incoming_heading(node_id)
        if heading is None:
            self.last_junction_node = node_id
            return False
        crossing = self.network.crossing_options(
            node_id, heading, incoming_way_id=self.way_id,
            incoming_direction=self.direction,
        )
        if crossing.options:
            if not self._apply_choice(crossing, 1):
                self.crossing = None
                self.last_junction_node = node_id
            return False
        # No regular options: never auto-select 0 / turn around.  Silently
        # continue on a physical hairpin continuation if one exists; otherwise
        # ignore the junction completely (the rider can press 0 to turn back).
        fallback = self._fallback_continuation(node_id)
        if fallback is not None:
            if not self._apply_choice(fallback, fallback.selected_number or 1):
                self.crossing = None
                self.last_junction_node = node_id
                self.at_dead_end = True
        else:
            self.crossing = None
            self.last_junction_node = node_id
            self.at_dead_end = True
        return False

    def turn_around_now(self) -> bool:
        """Immediately reverse direction at the current position.

        Can be triggered at any time while riding (shortcut ``0``): the rider
        keeps the current position/way but travels back in the opposite
        direction.  Any pending junction preview/selection is discarded.
        """
        with self._lock:
            self.direction = -self.direction
            self.crossing = None
            self.waiting = False
            self.at_dead_end = False
            self.last_junction_node = None
            self._last_sample_m = -1e9
            return True

    def skip_crossing(self) -> bool:
        """Dismiss the current junction preview (e.g. junction not visible).

        Does not change the current way or position.  If the ignored junction
        is reached while still invisible, the ride passes it automatically.
        """
        with self._lock:
            if self.crossing is None:
                return False
            self.crossing = None
            return True

    def advance(
        self,
        distance_m: float,
        power_w: float = 0.0,
        cadence_rpm: float = 0.0,
        heart_rate: int = 0,
        speed_kmh: float = 0.0,
        grade_pct: float = 0.0,
        dt_s: float = 0.0,
    ) -> bool:
        """Advance by ``distance_m`` without stopping at junctions.

        When the single next junction ahead becomes visible and is within the
        approach distance, its numbered ways are published in ``self.crossing``.
        The rider may override the choice at any time before reaching it
        (``select_option``).  On reaching the junction the selected/default way
        is applied automatically and the remaining distance of this frame is
        ridden on the new way, so movement never pauses.

        Returns True while a junction preview is active.
        """
        with self._lock:
            distance_m = max(0.0, float(distance_m))
            self.elapsed_s += max(0.0, float(dt_s))
            self.speed_mps = max(0.0, float(speed_kmh) / 3.6)
            remaining = distance_m
            for _ in range(50):
                # A stale preview whose junction is no longer visible is dropped;
                # only the ONE next decision node directly ahead counts.
                if (self.crossing is not None
                        and not self._is_crossing_visible(self.crossing.node_id)):
                    self.crossing = None
                node_id, dist = self._next_decision()
                if node_id is None:
                    self._move_along(remaining)
                    remaining = 0.0
                    break
                visible = self._is_crossing_visible(node_id)
                if visible and dist <= self.approach_m:
                    if self.crossing is None or self.crossing.node_id != node_id:
                        self._refresh_crossing(node_id)
                    if self.crossing is not None and not self.crossing.options:
                        # Only "0" (turn around) would be available: this is
                        # not a usable junction.  Do not show it as a crossing;
                        # if the current way continues, simply ride on past it.
                        self.crossing = None
                        if self._way_continues_past(node_id):
                            self.last_junction_node = node_id
                            continue
                if remaining >= dist - 0.5:
                    step = max(0.0, dist - 0.5)
                    self._move_along(step)
                    remaining = max(0.0, remaining - step)
                    if visible:
                        if self.crossing is None or self.crossing.node_id != node_id:
                            self._refresh_crossing(node_id)
                        crossing = self.crossing
                        if crossing is not None and not crossing.options:
                            # No selectable ways (only 0): ignore the junction,
                            # never auto-turn.  Continue on the current way or
                            # a physical hairpin continuation; at a true dead
                            # end just stop at the way end (0 remains manual).
                            self.crossing = None
                            if self._way_continues_past(node_id):
                                self.last_junction_node = node_id
                            else:
                                fallback = self._fallback_continuation(node_id)
                                if fallback is not None:
                                    if not self._apply_choice(
                                        fallback, fallback.selected_number or 1
                                    ):
                                        self.last_junction_node = node_id
                                        self.at_dead_end = True
                                else:
                                    self.last_junction_node = node_id
                                    self.at_dead_end = True
                        elif crossing is None or not self._apply_choice(crossing, crossing.choice):
                            self.crossing = None
                            self.last_junction_node = node_id
                    else:
                        # Invisible junction: ignore it and ride on.
                        self._auto_pass_node(node_id)
                    if remaining <= 1e-6:
                        break
                    continue
                self._move_along(remaining)
                remaining = 0.0
                break
            self.at_dead_end = self._is_stopped_at_dead_end()
            self._record_sample(power_w, cadence_rpm, heart_rate, speed_kmh, grade_pct)
            return self.crossing is not None

    def choose(self, number: int) -> bool:
        """Alias for :meth:`select_option` (override before the junction)."""
        return self.select_option(number)

    def _record_sample(
        self, power_w: float, cadence_rpm: float, heart_rate: int,
        speed_kmh: float, grade_pct: float,
    ) -> None:
        if self.samples and self.traveled_m - self._last_sample_m < 3.0 and not self.waiting:
            # Keep the latest telemetry on the existing sample instead of
            # spamming a new trkpt every 0.5 s frame.
            last = self.samples[-1]
            last.power_w = power_w
            last.cadence_rpm = cadence_rpm
            last.heart_rate = heart_rate
            last.speed_kmh = speed_kmh
            last.grade_pct = grade_pct
            return
        p = self.position(with_grade=False)
        way = self.network.ways.get(self.way_id)
        self.samples.append(FreeRoamSample(
            lat=p.lat, lon=p.lon, ele=p.ele,
            timestamp=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            power_w=power_w, cadence_rpm=cadence_rpm, heart_rate=heart_rate,
            speed_kmh=speed_kmh, grade_pct=grade_pct,
            way_id=self.way_id, node_id=None,
            highway=way.highway if way else "", name=way.name if way else "",
        ))
        self._last_sample_m = self.traveled_m

    def to_gpx(self, name: str = "Free-Roam ride") -> str:
        """Export the ride as GPX 1.1 with power/cadence/HR and OSM map data."""
        with self._lock:
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            fmt = lambda v: f"{v:.7f}"
            xml = [
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<gpx version="1.1" creator="DAUM 8008 TRS Free-Roam" '
                'xmlns="http://www.topografix.com/GPX/1/1">',
                '  <metadata>',
                f'    <name>{saxutils.escape(name)}</name>',
                f'    <time>{now}</time>',
                f'    <desc>Distance {self.traveled_m/1000:.2f} km; '
                'includes power, cadence, heart rate and OSM map data.</desc>',
                '    <extensions><daum:osm_map xmlns:daum="https://daum-ergometer.local/ns/1">',
            ]
            # Embed the OSM graph used (as CDATA JSON) so the GPX is self-contained.
            payload = json.dumps(self.network.to_dict(), separators=(",", ":"), ensure_ascii=False)
            payload = payload.replace("]]>", "]]]]><![CDATA[>")
            xml.append(f'      <![CDATA[{payload}]]>')
            xml.extend([
                '    </daum:osm_map></extensions>',
                '  </metadata>',
                '  <trk>',
                f'    <name>{saxutils.escape(name)}</name>',
                '    <trkseg>',
            ])
            for sample in self.samples:
                xml.append(
                    f'      <trkpt lat="{fmt(sample.lat)}" lon="{fmt(sample.lon)}">'
                    f'<ele>{sample.ele:.2f}</ele>'
                    f'<time>{saxutils.escape(sample.timestamp)}</time>'
                    '<extensions>'
                    f'<power>{sample.power_w:.1f}</power>'
                    f'<cadence>{sample.cadence_rpm:.1f}</cadence>'
                    f'<hr>{sample.heart_rate}</hr>'
                    f'<speed>{sample.speed_kmh:.1f}</speed>'
                    f'<grade>{sample.grade_pct:.2f}</grade>'
                    f'<osm_way_id>{sample.way_id}</osm_way_id>'
                    f'<highway>{saxutils.escape(sample.highway)}</highway>'
                    f'<name>{saxutils.escape(sample.name)}</name>'
                    '</extensions></trkpt>'
                )
            xml.extend(['    </trkseg>', '  </trk>', '</gpx>'])
            return "\n".join(xml) + "\n"


class FreeRoamRouteAdapter:
    """GpxRoute-like adapter so VirtualRiderWorker can ride a FreeRoamRide.

    The ride object is advanced by the GUI on each received frame; the worker
    only queries read-only grade/position information from it.
    """

    total_distance_m = 0.0  # unbounded: free-roam has no finish line

    def __init__(self, ride: FreeRoamRide) -> None:
        self.ride = ride

    def grade_at_distance(self, distance_m: float, window_m: float = DEFAULT_GRADE_WINDOW_M) -> float:
        return self.ride.grade_pct(window_m)

    def point_at_distance(self, distance_m: float):
        return self.ride.position(window_m=DEFAULT_GRADE_WINDOW_M)
