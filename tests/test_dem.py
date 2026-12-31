"""Hardware-free tests for the low-memory Copernicus GLO-30 reader."""

from __future__ import annotations

import array
import math
import os
import struct
import tempfile
import unittest
import zlib

from daum_ergometer.dem import (
    Glo30Dem,
    HeightGrid,
    _decode_tile_crop,
    _tile_name,
    parse_geotiff_header,
)
from daum_ergometer.free_roam import (
    FreeRoamRide,
    OsmNetwork,
    OsmNode,
    OsmWay,
    PROFILE_DEM_STEP_M,
    enrich_node_elevations,
)


def _encode_predictor3_tile(width: int, height: int, values) -> bytes:
    """Encode float32 values using TIFF Predictor=3 + Deflate (test helper)."""
    rows = bytearray()
    for y in range(height):
        native = bytearray()
        for x in range(width):
            native.extend(struct.pack("<f", float(values[y * width + x])))
        # Shuffle into byte planes (MSB plane first).
        planes = bytearray(width * 4)
        for x in range(width):
            for b in range(4):
                planes[(3 - b) * width + x] = native[4 * x + b]
        # Horizontal byte differencing from the end of the shuffled row.
        for i in range(len(planes) - 1, 0, -1):
            planes[i] = (planes[i] - planes[i - 1]) & 0xFF
        rows.extend(planes)
    return zlib.compress(bytes(rows), 6)


def _make_header(
    width: int, height: int, tile_w: int, tile_h: int,
    tile_offsets, tile_counts,
    scale_x: float, scale_y: float, lon_origin: float, lat_origin: float,
) -> bytes:
    """Build a minimal classic little-endian GeoTIFF header for tests."""
    entries = [
        (256, 3, [width]),
        (257, 3, [height]),
        (258, 3, [32]),
        (259, 3, [8]),
        (277, 3, [1]),
        (284, 3, [1]),
        (317, 3, [3]),
        (322, 3, [tile_w]),
        (323, 3, [tile_h]),
        (324, 4, list(tile_offsets)),
        (325, 4, list(tile_counts)),
        (339, 3, [3]),
        (33550, 12, [scale_x, scale_y, 0.0]),
        (33922, 12, [0.0, 0.0, 0.0, lon_origin, lat_origin, 0.0]),
    ]
    ifd_offset = 8
    ifd_size = 2 + len(entries) * 12 + 4
    data_offset = ifd_offset + ifd_size
    data_area = bytearray()
    packed_entries = []
    for tag, typ, values in entries:
        count = len(values)
        if typ == 3:
            raw = struct.pack("<" + "H" * count, *values)
        elif typ == 4:
            raw = struct.pack("<" + "I" * count, *values)
        elif typ == 12:
            raw = struct.pack("<" + "d" * count, *values)
        else:
            raise AssertionError(typ)
        if len(raw) <= 4:
            field = raw.ljust(4, b"\x00")
        else:
            # Keep 2-byte alignment for the double arrays.
            if (data_offset + len(data_area)) % 2:
                data_area.append(0)
            field = struct.pack("<I", data_offset + len(data_area))
            data_area.extend(raw)
        packed_entries.append(struct.pack("<HHI", tag, typ, count) + field)
    out = bytearray()
    out.extend(b"II")
    out.extend(struct.pack("<H", 42))
    out.extend(struct.pack("<I", ifd_offset))
    out.extend(struct.pack("<H", len(entries)))
    for entry in packed_entries:
        out.extend(entry)
    out.extend(struct.pack("<I", 0))
    out.extend(data_area)
    return bytes(out)


class HeightGridTests(unittest.TestCase):
    def test_bilinear_sampling_and_bounds(self) -> None:
        grid = HeightGrid(
            lat_top=47.0, lon_left=8.0,
            pixel_lat=0.001, pixel_lon=0.001,
            width=3, height=2,
            values=[0.0, 10.0, 20.0, 100.0, 110.0, 120.0],
        )
        self.assertAlmostEqual(grid.sample(47.0, 8.0), 0.0)
        self.assertAlmostEqual(grid.sample(46.9995, 8.0015), 65.0)
        self.assertAlmostEqual(grid.sample(46.999, 8.002), 120.0)
        # Half a pixel outside the outermost pixel centre is allowed (clamped).
        self.assertAlmostEqual(grid.sample(46.9986, 8.0), 100.0)
        # Further outside has no data.
        self.assertIsNone(grid.sample(46.998, 8.0))
        self.assertIsNone(grid.sample(float("nan"), 8.0))


class Glo30TileDecodeTests(unittest.TestCase):
    def test_decode_predictor3_crop_matches_source_values(self) -> None:
        width, height = 4, 3
        values = [float(i * 10 + 0.5) for i in range(width * height)]
        raw = _encode_predictor3_tile(width, height, values)
        meta = {
            "byte_order": "<", "tile_width": width, "tile_height": height,
        }
        crop = _decode_tile_crop(raw, meta, 1, 2, 1, 2)
        expected = [values[1 * width + 1], values[1 * width + 2],
                    values[2 * width + 1], values[2 * width + 2]]
        self.assertEqual(len(crop), 4)
        for got, want in zip(crop, expected):
            self.assertAlmostEqual(got, want, places=4)

    def test_parse_header_and_read_cached_crop(self) -> None:
        width, height = 4, 4
        values = [100.0 + y * 10.0 + x for y in range(height) for x in range(width)]
        tile_raw = _encode_predictor3_tile(width, height, values)
        header = _make_header(
            width, height, width, height,
            [12345], [len(tile_raw)],
            0.25, 0.25, 8.0, 47.0,
        )
        meta = parse_geotiff_header(header)
        self.assertEqual(meta["width"], 4)
        self.assertEqual(meta["tile_width"], 4)
        self.assertAlmostEqual(meta["lon_origin"], 8.0)
        self.assertAlmostEqual(meta["lat_origin"], 47.0)
        self.assertAlmostEqual(meta["pixel_scale_x"], 0.25)
        self.assertAlmostEqual(meta["pixel_scale_y"], 0.25)

        with tempfile.TemporaryDirectory() as tmp:
            name = _tile_name(46, 8)
            self.assertEqual(name, "Copernicus_DSM_COG_10_N46_00_E008_00_DEM")
            with open(os.path.join(tmp, name + ".header"), "wb") as fh:
                fh.write(header)
            with open(os.path.join(tmp, name + "_r00_c00.tile"), "wb") as fh:
                fh.write(tile_raw)
            dem = Glo30Dem(cache_dir=tmp, retry_after_s=0.0)
            # Entire synthetic 1-degree parent image is 4x4 at 0.25 degrees.
            grid = dem.read_crop((46.0, 8.0, 47.0, 9.0), pad_m=0.0)
            self.assertEqual((grid.width, grid.height), (4, 4))
            for y in range(4):
                for x in range(4):
                    lat = 47.0 - y * 0.25
                    lon = 8.0 + x * 0.25
                    self.assertAlmostEqual(
                        grid.sample(lat, lon), values[y * 4 + x], places=3
                    )
            # No network was touched, and no whole 43 MB raster is held.
            self.assertLess(grid.memory_bytes(), 1024)


class Glo30EnrichmentTests(unittest.TestCase):
    def _grid_for(self, nodes, value_fn) -> HeightGrid:
        return HeightGrid(
            lat_top=47.01, lon_left=7.99,
            pixel_lat=0.001, pixel_lon=0.001,
            width=21, height=21,
            values=[float(value_fn(47.01 - y * 0.001, 7.99 + x * 0.001))
                    for y in range(21) for x in range(21)],
        )

    def test_glo30_grid_overrides_old_glo90_cache_and_is_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Old Open-Meteo/GLO-90 cache entry that must not mask GLO-30.
            old_key = "47.000000,8.000000"
            with open(os.path.join(tmp, "elevations.json"), "w",
                      encoding="utf-8") as fh:
                import json
                json.dump({old_key: 999.0}, fh)

            def value_fn(lat, lon):
                return 400.0 + (lat - 47.0) * 1000.0 + (lon - 8.0) * 500.0

            grid = self._grid_for({}, value_fn)
            nodes = {1: OsmNode(1, 47.0, 8.0), 2: OsmNode(2, 47.005, 8.005)}
            source = enrich_node_elevations(
                nodes, cache_dir=tmp, dem_grid=grid,
                fetcher=lambda coords: (_ for _ in ()).throw(
                    AssertionError("fallback must not be needed")
                ),
            )
            self.assertEqual(source, "Copernicus GLO-30 DEM")
            self.assertAlmostEqual(nodes[1].ele, 400.0, places=2)
            self.assertAlmostEqual(nodes[2].ele, 407.5, places=2)
            self.assertEqual(nodes[1].ele_source, "glo30")
            self.assertTrue(os.path.exists(
                os.path.join(tmp, "elevations_glo30.json")
            ))

            # New nodes at the same coordinates use the GLO-30 cache, not API.
            again = {1: OsmNode(1, 47.0, 8.0), 2: OsmNode(2, 47.005, 8.005)}
            enrich_node_elevations(again, cache_dir=tmp)
            self.assertAlmostEqual(again[1].ele, 400.0, places=2)
            self.assertAlmostEqual(again[2].ele, 407.5, places=2)

    def test_partial_glo30_grid_falls_back_to_api_for_uncovered_node(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            grid = HeightGrid(
                lat_top=47.001, lon_left=8.000,
                pixel_lat=0.001, pixel_lon=0.001,
                width=2, height=2, values=[500.0] * 4,
            )
            nodes = {1: OsmNode(1, 47.0, 8.0), 2: OsmNode(2, 48.0, 9.0)}
            calls = []

            def fetcher(coords):
                calls.append(list(coords))
                return [650.0 for _ in coords], "Test fallback DEM"

            source = enrich_node_elevations(
                nodes, cache_dir=tmp, fetcher=fetcher, dem_grid=grid
            )
            self.assertAlmostEqual(nodes[1].ele, 500.0)
            self.assertEqual(nodes[1].ele_source, "glo30")
            self.assertAlmostEqual(nodes[2].ele, 650.0)
            self.assertEqual(nodes[2].ele_source, "glo90")
            self.assertEqual(len(calls), 1)
            self.assertEqual(source, "Copernicus GLO-30 + Test fallback DEM")


class DenseProfileTests(unittest.TestCase):
    def test_dense_dem_sampling_adds_points_but_keeps_gpx_exact(self) -> None:
        m_per_lon = 111320.0 * math.cos(math.radians(47.0))
        lat = 47.0
        lon0 = 8.0
        lon1 = 8.0 + 200.0 / m_per_lon
        nodes = {
            1: OsmNode(1, lat, lon0, ele=100.0, ele_source="glo30"),
            2: OsmNode(2, lat, lon1, ele=100.0, ele_source="glo30"),
        }
        net = OsmNetwork(
            nodes, {1: OsmWay(1, "secondary", [1, 2])}, ["secondary"]
        )
        # Build a 200 m-long DEM crop with a hill in the middle.
        x0 = lon0 - 0.002
        step = 0.00025  # ~19 m east-west at lat 47
        width = 1 + int(round((lon1 + 0.002 - x0) / step))
        height = 3
        lat_top = lat + 0.001
        values = []
        for _y in range(height):
            for x in range(width):
                lon = x0 + x * step
                d = abs(lon - (lon0 + lon1) / 2.0) * m_per_lon
                values.append(100.0 + max(0.0, 30.0 - d))
        grid = HeightGrid(
            lat_top=lat_top, lon_left=x0,
            pixel_lat=0.001, pixel_lon=step,
            width=width, height=height, values=values,
        )
        plain = net.densify_profile(
            [(lat, lon0, 100.0, "glo30"), (lat, lon1, 100.0, "glo30")],
            step_m=PROFILE_DEM_STEP_M,
        )
        self.assertEqual(len(plain), 2)  # no grid: unchanged node-only profile

        net._add_dem_grid(grid)
        dense = net.densify_profile(
            [(lat, lon0, 100.0, "glo30"), (lat, lon1, 100.0, "glo30")],
            step_m=PROFILE_DEM_STEP_M,
        )
        self.assertGreaterEqual(len(dense), 10)  # ~20 m spacing over 200 m
        self.assertGreater(max(p[2] for p in dense), 120.0)
        self.assertAlmostEqual(dense[0][2], 100.0, delta=1.0)
        self.assertAlmostEqual(dense[-1][2], 100.0, delta=1.0)

        # GPX-matched segments stay linearly interpolated (no DEM hill).
        gpx_dense = net.densify_profile(
            [(lat, lon0, 100.0, "gpx"), (lat, lon1, 110.0, "gpx")],
            step_m=PROFILE_DEM_STEP_M,
        )
        self.assertEqual(len(gpx_dense), 2)
        self.assertEqual([p[2] for p in gpx_dense], [100.0, 110.0])

        # Point sampling along the way uses the DEM between nodes as well.
        mid = net.point_on_way(1, net.way_length_m(1) / 2.0)
        self.assertIsNotNone(mid)
        self.assertGreater(mid[2], 120.0)

    def test_lookahead_grows_with_speed_up_to_speed_window(self) -> None:
        nodes = {
            i: OsmNode(i, 47.0, 8.0 + i * 0.001, ele=100.0)
            for i in range(20)
        }
        net = OsmNetwork(nodes, {1: OsmWay(1, "secondary", list(range(20)))},
                         ["secondary"])
        ride = FreeRoamRide(net, 47.0, 8.0005)
        self.assertEqual(ride._effective_lookahead_m(), 100.0)
        ride.advance(1.0, speed_kmh=36.0)  # 10 m/s -> 20 s = 200 m
        self.assertAlmostEqual(ride._effective_lookahead_m(), 200.0)
        disabled = FreeRoamRide(net, 47.0, 8.0005, grade_lookahead_m=0.0)
        self.assertEqual(disabled._effective_lookahead_m(), 0.0)


if __name__ == "__main__":
    unittest.main()
