"""GPX route loading and simple altitude-to-resistance model.

No external dependencies: uses stdlib XML parsing.
"""

from __future__ import annotations

import math
import os
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from .resistance import DEFAULT_GRADE_WINDOW_M


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _child_text(elem: ET.Element, name: str) -> Optional[str]:
    for child in elem:
        if _local_name(child.tag).lower() == name.lower():
            if child.text is not None:
                return child.text.strip()
    return None


def _child(elem: ET.Element, name: str) -> Optional[ET.Element]:
    for child in elem:
        if _local_name(child.tag).lower() == name.lower():
            return child
    return None


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


@dataclass
class GpxPoint:
    lat: float
    lon: float
    ele: float
    distance_m: float = 0.0
    cum_ascent_m: float = 0.0
    grade_pct: float = 0.0


@dataclass
class GpxRoute:
    name: str
    path: str
    points: List[GpxPoint] = field(default_factory=list)
    has_elevation: bool = True
    elevation_added: bool = False
    elevation_source: str = ""

    @property
    def total_distance_m(self) -> float:
        return self.points[-1].distance_m if self.points else 0.0

    @property
    def min_ele(self) -> float:
        return min(p.ele for p in self.points) if self.points else 0.0

    @property
    def max_ele(self) -> float:
        return max(p.ele for p in self.points) if self.points else 0.0

    @property
    def total_ascent_m(self) -> float:
        return self.points[-1].cum_ascent_m if self.points else 0.0

    @property
    def total_descent_m(self) -> float:
        if not self.points:
            return 0.0
        descent = 0.0
        prev = self.points[0].ele
        for p in self.points[1:]:
            if p.ele < prev:
                descent += prev - p.ele
            prev = p.ele
        return descent

    def point_at_distance(self, distance_m: float) -> Optional[GpxPoint]:
        if not self.points:
            return None
        if distance_m <= 0:
            return self.points[0]
        if distance_m >= self.points[-1].distance_m:
            return self.points[-1]
        # linear scan is fine for normal GPX sizes
        lo = 0
        hi = len(self.points) - 1
        while lo < hi:
            mid = (lo + hi) // 2
            if self.points[mid].distance_m < distance_m:
                lo = mid + 1
            else:
                hi = mid
        idx = max(1, lo)
        a = self.points[idx - 1]
        b = self.points[idx]
        span = b.distance_m - a.distance_m
        if span <= 0:
            return b
        t = (distance_m - a.distance_m) / span
        return GpxPoint(
            lat=a.lat + (b.lat - a.lat) * t,
            lon=a.lon + (b.lon - a.lon) * t,
            ele=a.ele + (b.ele - a.ele) * t,
            distance_m=distance_m,
            cum_ascent_m=a.cum_ascent_m + (b.cum_ascent_m - a.cum_ascent_m) * t,
            grade_pct=a.grade_pct + (b.grade_pct - a.grade_pct) * t,
        )

    def grade_at_distance(
        self, distance_m: float, window_m: float = DEFAULT_GRADE_WINDOW_M
    ) -> float:
        """Gaussian-weighted average grade (in %) around ``distance_m``."""
        return gaussian_grade_pct(self.points, distance_m, window_m)

    def progress(self, distance_m: float) -> float:
        total = self.total_distance_m
        if total <= 0:
            return 0.0
        return max(0.0, min(1.0, distance_m / total))


def _iter_trkpts(root: ET.Element):
    for elem in root.iter():
        if _local_name(elem.tag).lower() == "trkpt":
            yield elem


def _iter_rtepts(root: ET.Element):
    for elem in root.iter():
        if _local_name(elem.tag).lower() == "rtept":
            yield elem


def _compute_geometry(points: List[GpxPoint]) -> None:
    """Fill distance, cumulative ascent and smoothed grade in place."""
    dist = 0.0
    ascent = 0.0
    prev_lat = prev_lon = prev_ele = None
    for p in points:
        lat, lon, ele = p.lat, p.lon, p.ele
        if prev_lat is not None and prev_lon is not None and prev_ele is not None:
            step = haversine_m(prev_lat, prev_lon, lat, lon)
            dist += step
            delta = ele - prev_ele
            if delta > 0:
                ascent += delta
            p.grade_pct = (delta / step * 100.0) if step > 0.5 else 0.0
        else:
            p.grade_pct = 0.0
        p.distance_m = dist
        p.cum_ascent_m = ascent
        prev_lat, prev_lon, prev_ele = lat, lon, ele

    # smooth grade over ~50 m window
    window_m = 50.0
    for i, p in enumerate(points):
        j0 = i
        while j0 > 0 and p.distance_m - points[j0].distance_m < window_m:
            j0 -= 1
        j1 = i
        while j1 < len(points) - 1 and points[j1].distance_m - p.distance_m < window_m:
            j1 += 1
        a = points[j0]
        b = points[j1]
        span = b.distance_m - a.distance_m
        if span > 1.0:
            p.grade_pct = (b.ele - a.ele) / span * 100.0
        p.grade_pct = max(-30.0, min(30.0, p.grade_pct))


def _ele_at_distance(points: Sequence[GpxPoint], distance_m: float) -> float:
    """Interpolated elevation at ``distance_m`` along a list of route points."""
    if not points:
        return 0.0
    if distance_m <= points[0].distance_m:
        return points[0].ele
    if distance_m >= points[-1].distance_m:
        return points[-1].ele
    lo, hi = 0, len(points) - 1
    while lo < hi:
        mid = (lo + hi) // 2
        if points[mid].distance_m < distance_m:
            lo = mid + 1
        else:
            hi = mid
    idx = max(1, lo)
    a, b = points[idx - 1], points[idx]
    span = b.distance_m - a.distance_m
    if span <= 0:
        return b.ele
    t = (distance_m - a.distance_m) / span
    return a.ele + (b.ele - a.ele) * t


def gaussian_grade_pct(
    points: Sequence[GpxPoint],
    distance_m: float,
    window_m: float = DEFAULT_GRADE_WINDOW_M,
) -> float:
    """Gaussian-weighted least-squares grade around ``distance_m``.

    The elevation profile is resampled onto a uniform distance grid inside
    ``±window_m / 2`` and a Gaussian-weighted straight line is fitted to it
    (with a smooth taper to zero at the window edges).  Compared with averaging
    raw segment slopes, this is independent of GPX point density, continuous as
    the rider moves, and strongly suppresses DEM spikes / terrain noise that
    would otherwise make resistance power jump.  With ``window_m <= 0`` the
    local grade over ±25 m is returned.
    """
    if not points:
        return 0.0
    window = max(0.0, float(window_m))
    if window <= 0.0:
        step = 25.0
        e0 = _ele_at_distance(points, distance_m - step)
        e1 = _ele_at_distance(points, distance_m + step)
        grade = (e1 - e0) / (2.0 * step) * 100.0
        return max(-30.0, min(30.0, grade))

    half = max(1.0, window / 2.0)
    sigma = max(1.0, half / 2.0)
    lo = max(points[0].distance_m, distance_m - half)
    hi = min(points[-1].distance_m, distance_m + half)
    span = hi - lo
    if span <= 1.0:
        return 0.0

    # Uniform grid eliminates density bias from GPX files whose point spacing
    # varies from sub-metre to several hundred metres.
    grid_target = max(5.0, min(20.0, half / 5.0))
    n = max(2, int(math.ceil(span / grid_target)))
    step = span / n
    xs = [lo + i * step for i in range(n + 1)]
    ys = [_ele_at_distance(points, x) for x in xs]
    ws = []
    for x in xs:
        t = (x - distance_m) / half
        if abs(t) >= 1.0:
            ws.append(0.0)
        else:
            ws.append(math.exp(-0.5 * ((t * half) / sigma) ** 2) * (1.0 - t * t))
    sw = sum(ws)
    if sw <= 1e-12:
        return 0.0
    x_mean = sum(w * x for w, x in zip(ws, xs)) / sw
    y_mean = sum(w * y for w, y in zip(ws, ys)) / sw
    sxx = sum(w * (x - x_mean) ** 2 for w, x in zip(ws, xs))
    if sxx <= 1e-9:
        return 0.0
    sxy = sum(w * (x - x_mean) * (y - y_mean) for w, x, y in zip(ws, xs, ys))
    return max(-30.0, min(30.0, sxy / sxx * 100.0))


def load_gpx(path: str) -> GpxRoute:
    tree = ET.parse(path)
    root = tree.getroot()

    name = os.path.splitext(os.path.basename(path))[0]
    # Try to find track/route name
    for elem in root.iter():
        lname = _local_name(elem.tag).lower()
        if lname in ("trk", "rte", "metadata"):
            n = _child_text(elem, "name")
            if n:
                name = n
                break

    raw_points = list(_iter_trkpts(root))
    if not raw_points:
        raw_points = list(_iter_rtepts(root))
    if not raw_points:
        raise ValueError("No track points (<trkpt>) or route points (<rtept>) found in GPX file.")

    points: List[GpxPoint] = []
    ele_indices: List[int] = []
    nonzero_ele = 0
    for elem in raw_points:
        try:
            lat = float(elem.attrib.get("lat"))
            lon = float(elem.attrib.get("lon"))
        except Exception:
            continue
        ele_text = _child_text(elem, "ele")
        ele = None
        if ele_text is not None:
            try:
                val = float(ele_text)
                if math.isfinite(val):
                    ele = val
                    ele_indices.append(len(points))
                    if abs(val) > 1e-6:
                        nonzero_ele += 1
            except ValueError:
                pass
        points.append(GpxPoint(lat=lat, lon=lon, ele=ele if ele is not None else 0.0))

    if len(points) < 2:
        raise ValueError("GPX track needs at least two valid points.")

    has_elevation = nonzero_ele > 0
    elevation_added = False
    elevation_source = ""
    if 0 < len(ele_indices) < len(points):
        # Some points have elevation: interpolate the missing ones.
        _interpolate_elevations(points, ele_indices)
        elevation_added = True
        elevation_source = "interpolated from GPX elevations"

    _compute_geometry(points)
    return GpxRoute(
        name=name,
        path=os.path.abspath(path),
        points=points,
        has_elevation=has_elevation,
        elevation_added=elevation_added,
        elevation_source=elevation_source,
    )


def _interpolate_elevations(points: List[GpxPoint], known: List[int]) -> None:
    """Fill missing point elevations by linear interpolation over the route."""
    _compute_geometry(points)
    # Use known anchors and interpolate by distance between them.
    for a_idx, b_idx in zip(known, known[1:]):
        a, b = points[a_idx], points[b_idx]
        span = b.distance_m - a.distance_m
        if span <= 0:
            continue
        for i in range(a_idx + 1, b_idx):
            t = (points[i].distance_m - a.distance_m) / span
            points[i].ele = a.ele + (b.ele - a.ele) * t
    # Extrapolate flat from the nearest known anchor at either end.
    for i in range(0, known[0]):
        points[i].ele = points[known[0]].ele
    for i in range(known[-1] + 1, len(points)):
        points[i].ele = points[known[-1]].ele


ELEVATION_USER_AGENT = "DaumErgometerGPX/1.0 (+https://open-meteo.com)"


def _elevations_from_srtm(coords: List[tuple[float, float]]) -> tuple[List[float], str]:
    """Optional srtm.py / NASA SRTM lookup (uses local .hgt cache if present)."""
    import srtm  # optional dependency

    data = srtm.get_data()
    values: List[float] = []
    for lat, lon in coords:
        ele = data.get_elevation(lat, lon)
        if ele is None:
            raise ValueError("no SRTM elevation for coordinate")
        values.append(float(ele))
    return values, "srtm.py / NASA SRTM"


def _elevations_from_open_meteo(coords: List[tuple[float, float]]) -> tuple[List[float], str]:
    """Batch elevation lookup from Open-Meteo / Copernicus DEM (stdlib only)."""
    import json
    import time
    import urllib.parse
    import urllib.request

    values: List[Optional[float]] = []
    total_chunks = (len(coords) + 99) // 100
    for chunk_index, start in enumerate(range(0, len(coords), 100)):
        chunk = coords[start:start + 100]
        params = urllib.parse.urlencode({
            "latitude": ",".join(f"{lat:.6f}" for lat, _ in chunk),
            "longitude": ",".join(f"{lon:.6f}" for _, lon in chunk),
        })
        url = f"https://api.open-meteo.com/v1/elevation?{params}"
        payload = None
        last_exc: Optional[Exception] = None
        # Open-Meteo rate-limits bursts (HTTP 429).  Retry with exponential
        # backoff instead of dropping all remaining nodes' elevations.
        for attempt in range(4):
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": ELEVATION_USER_AGENT}
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as exc:
                last_exc = exc
                code = getattr(exc, "code", None)
                if attempt < 3 and (code is None or code in (429, 500, 502, 503, 504)):
                    time.sleep(1.5 * (2 ** attempt))
                    continue
                raise
        if payload is None:
            raise last_exc if last_exc is not None else RuntimeError("no elevation response")
        vals = payload.get("elevation")
        if not isinstance(vals, list) or len(vals) != len(chunk):
            raise ValueError(f"unexpected elevation response: {payload}")
        values.extend(float(v) if v is not None else None for v in vals)
        # Gentle pacing between batches avoids triggering the rate limit when
        # many OSM nodes along a route are enriched in the background.
        if chunk_index + 1 < total_chunks:
            time.sleep(0.2)

    # Fill any null values (e.g. outside the DEM) from nearest valid value.
    for i, v in enumerate(values):
        if v is None:
            prev = next((values[j] for j in range(i - 1, -1, -1) if values[j] is not None), None)
            nxt = next((values[j] for j in range(i + 1, len(values)) if values[j] is not None), None)
            values[i] = prev if prev is not None else (nxt if nxt is not None else 0.0)
    return [float(v) for v in values], "Open-Meteo / Copernicus DEM"


def enrich_route_elevation(route: GpxRoute, fetcher=None) -> tuple[GpxRoute, str]:
    """Return a copy of ``route`` with terrain elevations added if missing.

    ``fetcher`` is an optional callable ``coords -> (elevations, source_name)``
    used by tests. By default optional ``srtm.py`` is tried first, then the
    stdlib-only Open-Meteo elevation API.
    """
    if route.has_elevation:
        return route, route.elevation_source
    coords = [(p.lat, p.lon) for p in route.points]
    errors: List[str] = []
    if fetcher is not None:
        elevations, source = fetcher(coords)
    else:
        try:
            elevations, source = _elevations_from_srtm(coords)
        except Exception as exc:
            errors.append(f"srtm.py: {exc}")
            try:
                elevations, source = _elevations_from_open_meteo(coords)
            except Exception as exc2:
                errors.append(f"Open-Meteo: {exc2}")
                raise RuntimeError("No elevation source available (" + "; ".join(errors) + ")") from exc2
    if len(elevations) != len(route.points):
        raise ValueError("elevation response length does not match GPX points")
    points = [GpxPoint(lat=p.lat, lon=p.lon, ele=float(e)) for p, e in zip(route.points, elevations)]
    _compute_geometry(points)
    enriched = GpxRoute(
        name=route.name,
        path=route.path,
        points=points,
        has_elevation=True,
        elevation_added=True,
        elevation_source=source,
    )
    return enriched, source


SPEED_REF_KMH = 20.0


def watts_for_grade(
    grade_pct: float,
    base_watts: float = 150.0,
    gain_watts_per_pct: float = 10.0,
    min_watts: int = 60,
    max_watts: int = 400,
    speed_kmh: float = 0.0,
    speed_rise_watts: float = 15.0,
) -> int:
    """Map road grade and speed to target watts.

    Each +1% grade adds ``gain_watts_per_pct`` to ``base_watts``; each -1%
    grade subtracts it. Above ``SPEED_REF_KMH`` (20 km/h), extra power is
    added quadratically with speed: ``speed_rise_watts`` at 30 km/h,
    4x that at 40 km/h (modelling rising air resistance).

    Result is clamped to ``min_watts..max_watts`` and rounded to 5 W (Daum step).
    """
    watts = float(base_watts) + float(grade_pct) * float(gain_watts_per_pct)
    if speed_rise_watts > 0 and speed_kmh > SPEED_REF_KMH:
        watts += float(speed_rise_watts) * ((float(speed_kmh) - SPEED_REF_KMH) / 10.0) ** 2
    watts = max(min_watts, min(max_watts, watts))
    # round to 5W (Daum step)
    return int(round(watts / 5.0) * 5)
