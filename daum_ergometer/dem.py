"""Low-memory Copernicus DEM GLO-30 reader for Free-Roam.

GLO-30 is distributed as 1 degree x 1 degree Cloud-Optimised GeoTIFFs with
1024 x 1024 internal Deflate tiles and the floating-point predictor (3).
Downloading a whole 43 MB parent tile would be wasteful for a small Free-Roam
area, so this module:

* fetches only the small TIFF header (HTTP Range) and the overlapping 1024 px
  internal tiles (typically 1-2 MB each),
* inflates and decodes only the rows/columns covering the requested area,
* caches the compressed internal tiles on disk, and
* returns a tiny native-resolution :class:`HeightGrid` crop (tens of KB).

Everything is stdlib-only.  Persistent large rasters are never kept in RAM.
"""

from __future__ import annotations

import array
import math
import os
import struct
import sys
import threading
import time
import urllib.request
import zlib
from typing import Dict, List, Optional, Tuple

GLO30_BASE_URL = "https://copernicus-dem-30m.s3.amazonaws.com"
GLO30_USER_AGENT = "DaumErgometerFreeRoam/1.0 (+https://openstreetmap.org)"
GLO30_HEADER_BYTES = 65536
GLO30_CACHE_MAX_BYTES = 96 * 1024 * 1024
GLO30_RETRY_AFTER_S = 120.0


class DemUnavailable(RuntimeError):
    """Raised when a GLO-30 crop cannot be obtained (caller falls back)."""


class HeightGrid:
    """Small geographic grid of elevations with bilinear sampling.

    Pixel ``(0, 0)`` is at ``(lat_top, lon_left)``.  Rows run south
    (``lat_top - row * pixel_lat``) and columns run east
    (``lon_left + col * pixel_lon``).
    """

    __slots__ = ("lat_top", "lon_left", "pixel_lat", "pixel_lon",
                 "width", "height", "values")

    def __init__(
        self,
        lat_top: float,
        lon_left: float,
        pixel_lat: float,
        pixel_lon: float,
        width: int,
        height: int,
        values,
    ) -> None:
        self.lat_top = float(lat_top)
        self.lon_left = float(lon_left)
        self.pixel_lat = float(pixel_lat)
        self.pixel_lon = float(pixel_lon)
        self.width = int(width)
        self.height = int(height)
        if isinstance(values, array.array):
            self.values = values
        else:
            self.values = array.array("f", values)
        if len(self.values) != self.width * self.height:
            raise ValueError("HeightGrid values do not match width * height")

    @property
    def lat_bottom(self) -> float:
        return self.lat_top - (self.height - 1) * self.pixel_lat

    @property
    def lon_right(self) -> float:
        return self.lon_left + (self.width - 1) * self.pixel_lon

    def sample(self, lat: float, lon: float) -> Optional[float]:
        """Bilinearly interpolated elevation, or ``None`` outside the crop."""
        if not (math.isfinite(lat) and math.isfinite(lon)):
            return None
        if self.pixel_lat <= 0.0 or self.pixel_lon <= 0.0:
            return None
        fy = (self.lat_top - float(lat)) / self.pixel_lat
        fx = (float(lon) - self.lon_left) / self.pixel_lon
        # Allow points up to half a pixel outside the outermost pixel centres
        # (the crop edges are pixel centres, not pixel boundaries).
        if fx < -0.5 or fy < -0.5 or fx > self.width - 0.5 or fy > self.height - 0.5:
            return None
        fx = max(0.0, min(float(self.width - 1), fx))
        fy = max(0.0, min(float(self.height - 1), fy))
        x0 = int(math.floor(fx))
        y0 = int(math.floor(fy))
        x1 = min(x0 + 1, self.width - 1)
        y1 = min(y0 + 1, self.height - 1)
        tx = fx - x0
        ty = fy - y0
        v = self.values
        row0 = y0 * self.width
        row1 = y1 * self.width
        v00 = float(v[row0 + x0])
        v10 = float(v[row0 + x1])
        v01 = float(v[row1 + x0])
        v11 = float(v[row1 + x1])
        if not (math.isfinite(v00) and math.isfinite(v10)
                and math.isfinite(v01) and math.isfinite(v11)):
            return None
        top = v00 + (v10 - v00) * tx
        bottom = v01 + (v11 - v01) * tx
        return top + (bottom - top) * ty

    def memory_bytes(self) -> int:
        return len(self.values) * self.values.itemsize


def default_dem_cache_dir() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(base, "daum_ergometer", "dem", "glo30")


def _tile_name(lat_index: int, lon_index: int) -> str:
    ns = "N" if lat_index >= 0 else "S"
    ew = "E" if lon_index >= 0 else "W"
    return (f"Copernicus_DSM_COG_10_{ns}{abs(lat_index):02d}_00_"
            f"{ew}{abs(lon_index):03d}_00_DEM")


# TIFF field types used by the GeoTIFF header.
_TIFF_TYPE_SIZES = {
    1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2,
    9: 4, 10: 8, 11: 4, 12: 8, 16: 8, 17: 8, 18: 8,
}
_TIFF_TYPE_CODES = {
    1: "B", 3: "H", 4: "I", 6: "b", 8: "h", 9: "i",
    11: "f", 12: "d", 16: "Q", 17: "q", 18: "Q",
}


def parse_geotiff_header(data: bytes) -> Dict[str, object]:
    """Parse the subset of GeoTIFF tags needed by the GLO-30 reader."""
    if len(data) < 8 or data[:2] not in (b"II", b"MM"):
        raise DemUnavailable("not a TIFF header")
    bo = "<" if data[:2] == b"II" else ">"
    magic = struct.unpack_from(bo + "H", data, 2)[0]
    if magic != 42:
        raise DemUnavailable("unsupported TIFF variant (not classic TIFF)")
    ifd = struct.unpack_from(bo + "I", data, 4)[0]
    if ifd + 2 > len(data):
        raise DemUnavailable("TIFF IFD outside fetched header")
    count = struct.unpack_from(bo + "H", data, ifd)[0]
    tags: Dict[int, object] = {}
    pos = ifd + 2
    for _ in range(count):
        if pos + 12 > len(data):
            raise DemUnavailable("truncated TIFF IFD")
        tag, typ, num = struct.unpack_from(bo + "HHI", data, pos)
        value_field = data[pos + 8:pos + 12]
        pos += 12
        size = _TIFF_TYPE_SIZES.get(typ, 1) * num
        if size <= 4:
            raw = value_field[:size]
        else:
            offset = struct.unpack_from(bo + "I", value_field, 0)[0]
            if offset + size > len(data):
                raise DemUnavailable("TIFF tag data outside fetched header")
            raw = data[offset:offset + size]
        if typ == 2:
            tags[tag] = raw.split(b"\x00", 1)[0].decode("ascii", "replace")
        elif typ in _TIFF_TYPE_CODES:
            code = _TIFF_TYPE_CODES[typ]
            tags[tag] = list(struct.unpack(bo + code * num, raw[:size]))
        else:
            tags[tag] = raw

    def _ints(tag: int) -> List[int]:
        value = tags.get(tag)
        if isinstance(value, list):
            return [int(v) for v in value]
        if value is None:
            return []
        return [int(value)]

    def _floats(tag: int) -> List[float]:
        value = tags.get(tag)
        if isinstance(value, list):
            return [float(v) for v in value]
        return []

    width = _ints(256)[0] if _ints(256) else 0
    height = _ints(257)[0] if _ints(257) else 0
    bits = _ints(258)[0] if _ints(258) else 0
    compression = _ints(259)[0] if _ints(259) else 1
    samples = _ints(277)[0] if _ints(277) else 1
    planar = _ints(284)[0] if _ints(284) else 1
    predictor = _ints(317)[0] if _ints(317) else 1
    tile_w = _ints(322)[0] if _ints(322) else 0
    tile_h = _ints(323)[0] if _ints(323) else 0
    offsets = _ints(324)
    counts = _ints(325)
    sample_format = _ints(339)[0] if _ints(339) else 1
    scale = _floats(33550)
    tie = _floats(33922)
    nodata = tags.get(42113, "")

    if not (width and height and tile_w and tile_h and offsets and counts):
        raise DemUnavailable("TIFF is not a tiled GeoTIFF")
    if len(offsets) != len(counts):
        raise DemUnavailable("TIFF tile offset/count mismatch")
    if len(scale) < 2 or len(tie) < 6:
        raise DemUnavailable("GeoTIFF has no pixel scale/tiepoint")
    if (bits, compression, predictor, samples, planar, sample_format) != (32, 8, 3, 1, 1, 3):
        raise DemUnavailable(
            "unsupported GLO-30 tile layout "
            f"(bits={bits}, compression={compression}, predictor={predictor}, "
            f"sample_format={sample_format})"
        )
    pixel_scale_x, pixel_scale_y = float(scale[0]), float(scale[1])
    tie_i, tie_j = float(tie[0]), float(tie[1])
    tie_x, tie_y = float(tie[3]), float(tie[4])
    if pixel_scale_x <= 0.0 or pixel_scale_y <= 0.0:
        raise DemUnavailable("invalid GeoTIFF pixel scale")
    return {
        "byte_order": bo,
        "width": int(width),
        "height": int(height),
        "tile_width": int(tile_w),
        "tile_height": int(tile_h),
        "tile_offsets": offsets,
        "tile_byte_counts": counts,
        "pixel_scale_x": pixel_scale_x,
        "pixel_scale_y": pixel_scale_y,
        "lon_origin": tie_x - tie_i * pixel_scale_x,
        "lat_origin": tie_y + tie_j * pixel_scale_y,
        "nodata": str(nodata),
    }


def _decode_tile_crop(
    raw: bytes, meta: Dict[str, object],
    x0: int, x1: int, y0: int, y1: int,
) -> array.array:
    """Inflate one GLO-30 internal tile and decode only the requested crop.

    The internal tile is still inflated (fast in C) but floating-point
    byte-plane accumulation/deinterleaving is only done for the requested
    rows and columns.  The returned values are in row-major order.
    """
    if meta.get("byte_order") != "<" or sys.byteorder != "little":
        raise DemUnavailable("unsupported GLO-30 byte order")
    tile_w = int(meta["tile_width"])
    tile_h = int(meta["tile_height"])
    row_bytes = tile_w * 4
    try:
        inflated = zlib.decompress(raw)
    except Exception as exc:
        raise DemUnavailable(f"could not inflate GLO-30 tile: {exc}") from exc
    if len(inflated) < row_bytes * tile_h:
        raise DemUnavailable("truncated GLO-30 internal tile")
    crop_w = x1 - x0 + 1
    crop_h = y1 - y0 + 1
    if crop_w <= 0 or crop_h <= 0:
        return array.array("f")
    out = array.array("f", [0.0]) * (crop_w * crop_h)
    unpack = struct.Struct("<f").unpack_from
    plane1 = tile_w
    plane2 = tile_w * 2
    plane3 = tile_w * 3
    for row_index, y in enumerate(range(y0, y1 + 1)):
        base = y * row_bytes
        # Undo horizontal byte differencing for this row.  This has to run
        # across the complete shuffled row, even when only a few columns are
        # requested, because every byte is predicted from its predecessor.
        row = bytearray(inflated[base:base + row_bytes])
        acc = 0
        for i in range(row_bytes):
            acc = (acc + row[i]) & 0xFF
            row[i] = acc
        dst = row_index * crop_w
        for out_x, x in enumerate(range(x0, x1 + 1)):
            # Floating-point predictor layout: byte planes are stored most
            # significant first and must be interleaved back into native
            # little-endian float32 byte order.
            b0 = row[plane3 + x]
            b1 = row[plane2 + x]
            b2 = row[plane1 + x]
            b3 = row[x]
            out[dst + out_x] = unpack(bytes((b0, b1, b2, b3)), 0)[0]
    return out


def _atomic_write(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


class Glo30Dem:
    """Range-reading, disk-caching Copernicus GLO-30 crop reader."""

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        timeout: float = 20.0,
        max_cache_bytes: int = GLO30_CACHE_MAX_BYTES,
        retry_after_s: float = GLO30_RETRY_AFTER_S,
    ) -> None:
        self.cache_dir = cache_dir or default_dem_cache_dir()
        self.timeout = max(1.0, float(timeout))
        self.max_cache_bytes = max(0, int(max_cache_bytes))
        self.retry_after_s = max(0.0, float(retry_after_s))
        self._meta_cache: Dict[str, Dict[str, object]] = {}
        self._lock = threading.RLock()
        self._tile_writes = 0
        self._unavailable_until = 0.0

    # -- HTTP/cache helpers -------------------------------------------------
    def _tile_url(self, name: str) -> str:
        return f"{GLO30_BASE_URL}/{name}/{name}.tif"

    def _http_range(self, url: str, start: int, end: int) -> bytes:
        want = int(end) - int(start) + 1
        if want <= 0:
            return b""
        req = urllib.request.Request(
            url, headers={
                "Range": f"bytes={int(start)}-{int(end)}",
                "User-Agent": GLO30_USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                status = int(getattr(resp, "status", 200))
                if status == 200 and start > 0:
                    raise DemUnavailable("GLO-30 server ignored HTTP Range")
                if status == 200:
                    # Range request from the start of the file (header).
                    data = resp.read(want)
                else:
                    data = resp.read()
        except DemUnavailable:
            raise
        except Exception as exc:
            raise DemUnavailable(f"GLO-30 request failed: {exc}") from exc
        if len(data) != want:
            raise DemUnavailable(
                f"GLO-30 range length mismatch ({len(data)} != {want})"
            )
        return data

    def _load_meta(self, name: str) -> Dict[str, object]:
        cached = self._meta_cache.get(name)
        if cached is not None:
            return cached
        os.makedirs(self.cache_dir, exist_ok=True)
        path = os.path.join(self.cache_dir, name + ".header")
        data: Optional[bytes] = None
        if os.path.exists(path):
            try:
                with open(path, "rb") as fh:
                    data = fh.read()
                if len(data) < 16:
                    data = None
            except OSError:
                data = None
        if data is None:
            data = self._http_range(
                self._tile_url(name), 0, GLO30_HEADER_BYTES - 1
            )
            _atomic_write(path, data)
        try:
            meta = parse_geotiff_header(data)
        except DemUnavailable:
            # A corrupt/truncated cache entry should not block a fresh fetch.
            try:
                os.remove(path)
            except OSError:
                pass
            raise
        self._meta_cache[name] = meta
        return meta

    def _load_tile(self, name: str, meta: Dict[str, object], index: int) -> bytes:
        counts = meta["tile_byte_counts"]
        offsets = meta["tile_offsets"]
        assert isinstance(counts, list) and isinstance(offsets, list)
        count = int(counts[index])
        offset = int(offsets[index])
        tile_cols = int(math.ceil(int(meta["width"]) / int(meta["tile_width"])))
        tile_row, tile_col = divmod(index, tile_cols)
        path = os.path.join(
            self.cache_dir, f"{name}_r{tile_row:02d}_c{tile_col:02d}.tile"
        )
        if os.path.exists(path):
            try:
                if os.path.getsize(path) == count:
                    with open(path, "rb") as fh:
                        return fh.read()
            except OSError:
                pass
        data = self._http_range(
            self._tile_url(name), offset, offset + count - 1
        )
        if len(data) != count:
            raise DemUnavailable("GLO-30 tile length mismatch")
        _atomic_write(path, data)
        self._tile_writes += 1
        if self._tile_writes % 4 == 0:
            self._prune_cache()
        return data

    def _prune_cache(self) -> None:
        if self.max_cache_bytes <= 0:
            return
        try:
            files = []
            total = 0
            for entry in os.scandir(self.cache_dir):
                if entry.is_file() and entry.name.endswith(".tile"):
                    stat = entry.stat()
                    total += stat.st_size
                    files.append((stat.st_mtime, stat.st_size, entry.path))
            if total <= self.max_cache_bytes:
                return
            files.sort()
            for _mtime, size, path in files:
                if total <= self.max_cache_bytes:
                    break
                try:
                    os.remove(path)
                    total -= size
                except OSError:
                    pass
        except OSError:
            pass

    # -- Crop extraction ----------------------------------------------------
    def _parent_crop(
        self, name: str, meta: Dict[str, object],
        south: float, west: float, north: float, east: float,
    ) -> HeightGrid:
        sx = float(meta["pixel_scale_x"])
        sy = float(meta["pixel_scale_y"])
        lon0 = float(meta["lon_origin"])
        lat0 = float(meta["lat_origin"])
        full_w = int(meta["width"])
        full_h = int(meta["height"])
        tile_w = int(meta["tile_width"])
        tile_h = int(meta["tile_height"])
        # Nearest pixel centres bracketing the requested bounds.
        x_start = max(0, min(full_w - 1, int(math.floor((west - lon0) / sx))))
        x_end = max(0, min(full_w - 1, int(math.floor((east - lon0) / sx)) + 1))
        y_start = max(0, min(full_h - 1, int(math.floor((lat0 - north) / sy))))
        y_end = max(0, min(full_h - 1, int(math.floor((lat0 - south) / sy)) + 1))
        if x_end < x_start or y_end < y_start:
            raise DemUnavailable("empty GLO-30 crop")
        crop_w = x_end - x_start + 1
        crop_h = y_end - y_start + 1
        values = array.array("f", [0.0]) * (crop_w * crop_h)
        tile_cols = int(math.ceil(full_w / tile_w))
        col_indices = range(x_start // tile_w, x_end // tile_w + 1)
        row_indices = range(y_start // tile_h, y_end // tile_h + 1)
        for tr in row_indices:
            for tc in col_indices:
                gx0 = tc * tile_w
                gy0 = tr * tile_h
                lx0 = max(0, x_start - gx0)
                lx1 = min(tile_w - 1, x_end - gx0, full_w - 1 - gx0)
                ly0 = max(0, y_start - gy0)
                ly1 = min(tile_h - 1, y_end - gy0, full_h - 1 - gy0)
                if lx1 < lx0 or ly1 < ly0:
                    continue
                index = tr * tile_cols + tc
                raw = self._load_tile(name, meta, index)
                piece = _decode_tile_crop(raw, meta, lx0, lx1, ly0, ly1)
                piece_w = lx1 - lx0 + 1
                dst_x = gx0 + lx0 - x_start
                dst_y = gy0 + ly0 - y_start
                for row in range(ly1 - ly0 + 1):
                    src = row * piece_w
                    dst = (dst_y + row) * crop_w + dst_x
                    values[dst:dst + piece_w] = piece[src:src + piece_w]
        return HeightGrid(
            lat_top=lat0 - y_start * sy,
            lon_left=lon0 + x_start * sx,
            pixel_lat=sy,
            pixel_lon=sx,
            width=crop_w,
            height=crop_h,
            values=values,
        )

    def _read_crop_impl(
        self, bounds: Tuple[float, float, float, float], pad_m: float
    ) -> HeightGrid:
        south, west, north, east = (float(v) for v in bounds)
        if not all(math.isfinite(v) for v in (south, west, north, east)):
            raise DemUnavailable("invalid GLO-30 bounds")
        if south > north:
            south, north = north, south
        if west > east:
            west, east = east, west
        lat_mid = (south + north) / 2.0
        lat_pad = max(0.0, float(pad_m)) / 111320.0
        lon_pad = max(0.0, float(pad_m)) / (
            111320.0 * max(0.2, math.cos(math.radians(lat_mid)))
        )
        south = max(-90.0, south - lat_pad)
        north = min(90.0, north + lat_pad)
        west = max(-180.0, west - lon_pad)
        east = min(180.0, east + lon_pad)
        lat_i0 = max(-90, int(math.floor(south)))
        lat_i1 = min(89, int(math.floor(north - 1e-9)))
        lon_i0 = max(-180, int(math.floor(west)))
        lon_i1 = min(179, int(math.floor(east - 1e-9)))
        if lat_i1 < lat_i0 or lon_i1 < lon_i0:
            raise DemUnavailable("empty GLO-30 request")
        subgrids: List[HeightGrid] = []
        for lat_i in range(lat_i0, lat_i1 + 1):
            for lon_i in range(lon_i0, lon_i1 + 1):
                s = max(south, float(lat_i))
                n = min(north, float(lat_i + 1))
                w = max(west, float(lon_i))
                e = min(east, float(lon_i + 1))
                if n <= s or e <= w:
                    continue
                name = _tile_name(lat_i, lon_i)
                meta = self._load_meta(name)
                subgrids.append(self._parent_crop(name, meta, s, w, n, e))
        if not subgrids:
            raise DemUnavailable("no GLO-30 tiles intersect the area")
        if len(subgrids) == 1:
            return subgrids[0]
        step_lat = subgrids[0].pixel_lat
        step_lon = subgrids[0].pixel_lon
        lat_top = max(g.lat_top for g in subgrids)
        lon_left = min(g.lon_left for g in subgrids)
        lat_bottom = min(g.lat_bottom for g in subgrids)
        lon_right = max(g.lon_right for g in subgrids)
        width = int(round((lon_right - lon_left) / step_lon)) + 1
        height = int(round((lat_top - lat_bottom) / step_lat)) + 1
        values = array.array("f", [0.0]) * (width * height)
        for g in subgrids:
            ox = int(round((g.lon_left - lon_left) / step_lon))
            oy = int(round((lat_top - g.lat_top) / step_lat))
            for row in range(g.height):
                src = row * g.width
                dst = (oy + row) * width + ox
                values[dst:dst + g.width] = g.values[src:src + g.width]
        return HeightGrid(
            lat_top=lat_top, lon_left=lon_left,
            pixel_lat=step_lat, pixel_lon=step_lon,
            width=width, height=height, values=values,
        )

    def read_crop(
        self, bounds: Tuple[float, float, float, float], pad_m: float = 600.0
    ) -> HeightGrid:
        """Return a native-resolution GLO-30 crop for ``bounds``.

        ``bounds`` is ``(south, west, north, east)`` in WGS84 degrees.  The
        requested area is padded by ``pad_m`` metres so nearby prefetch and
        grade look-ahead still have DEM coverage up to the crop edge.
        """
        with self._lock:
            now = time.monotonic()
            if now < self._unavailable_until:
                raise DemUnavailable("GLO-30 unavailable (waiting before retry)")
            try:
                return self._read_crop_impl(bounds, pad_m)
            except DemUnavailable:
                self._unavailable_until = now + self.retry_after_s
                raise

    def reset_availability(self) -> None:
        """Allow an immediate retry (used by tests / manual reload)."""
        with self._lock:
            self._unavailable_until = 0.0


_DEFAULT_DEMS: Dict[str, Glo30Dem] = {}
_DEFAULT_DEMS_LOCK = threading.Lock()


def get_glo30_dem(cache_dir: Optional[str] = None) -> Glo30Dem:
    """Shared GLO-30 reader so cache/header state and retry cooldown persist."""
    key = os.path.abspath(cache_dir) if cache_dir else ""
    with _DEFAULT_DEMS_LOCK:
        reader = _DEFAULT_DEMS.get(key)
        if reader is None:
            reader = Glo30Dem(cache_dir=cache_dir)
            _DEFAULT_DEMS[key] = reader
        return reader
