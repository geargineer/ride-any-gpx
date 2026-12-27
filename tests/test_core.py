"""Hardware-free tests for the DAUM protocol, workouts and recorder."""

from __future__ import annotations

import csv
import io
import json
import os
import queue
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import patch

from daum_ergometer.protocol import (
    DaumErgometer,
    PersonData,
    SimulatedTransport,
    parse_run_frame,
)
from daum_ergometer.recorder import CSV_COLUMNS, TrainingRecorder
from daum_ergometer.workouts import Workout, WorkoutStep, builtin_workouts
from daum_ergometer.gpx import enrich_route_elevation, load_gpx, watts_for_grade
from daum_ergometer.osm_map import bounds_for_points, choose_zoom, tiles_for_bounds, bounds_for_canvas_view, is_off_center, latlon_to_pixel
from daum_ergometer.virtual_rider import VirtualRiderWorker, speed_for_power
from daum_ergometer.mapillary import (
    _bbox_for_point,
    fetch_best_image,
    jpeg_to_tk_compatible_bytes,
)
from daum_ergometer.settings import DEFAULTS
from daum_ergometer.ip_radio import (
    RegionInfo,
    Station,
    build_player_command,
    region_for_coords,
    search_radius_m,
    search_stations,
)
from daum_ergometer.webcam import (
    Webcam,
    fetch_image,
    fetch_foto_webcams,
    nearest_webcam,
    scale_ratio,
)
from daum_ergometer.resistance import (
    DEFAULT_FORMULA,
    DEFAULT_GEAR_ROLLOUTS_M,
    DEFAULT_START_GEAR,
    GEAR_COUNT,
    FormulaError,
    evaluate_compiled_formula,
    evaluate_formula,
    speed_from_gear,
    speed_kmh_to_ms,
    validate_formula,
)


class ResistanceTests(unittest.TestCase):
    def test_defaults(self) -> None:
        self.assertEqual(DEFAULT_FORMULA, "m * 9.81 * v * p + 50 + m * v * v * 0.001")
        self.assertEqual(len(DEFAULT_GEAR_ROLLOUTS_M), GEAR_COUNT)
        self.assertTrue(1 <= DEFAULT_START_GEAR <= GEAR_COUNT)

    def test_speed_from_gear_rollout_and_cadence(self) -> None:
        self.assertAlmostEqual(speed_from_gear(3.6, 90), 19.44)
        self.assertAlmostEqual(speed_from_gear(8.4, 100), 50.4)
        self.assertEqual(speed_from_gear(-1.0, -10), 0.0)

    def test_speed_is_converted_to_ms_internally(self) -> None:
        self.assertAlmostEqual(speed_kmh_to_ms(18.0), 5.0)
        self.assertAlmostEqual(speed_kmh_to_ms(-5.0), 0.0)
        # v in the formula is m/s (18 km/h -> 5 m/s).
        self.assertEqual(evaluate_formula("v * 10", 75, 18, 0, 25, 350), 50)
        self.assertEqual(evaluate_formula("v", 75, 18, 0), 25)

    def test_default_formula_evaluation_and_clamping(self) -> None:
        # m=75 kg, 20 km/h = 5.556 m/s, p=0 % -> 50 + 75 * 5.556^2 * 0.001 = 52.3 W
        self.assertEqual(evaluate_formula(DEFAULT_FORMULA, 75, 20, 0), 50)
        # Clamped to configured min/max, never 0, rounded to 5 W steps.
        self.assertEqual(evaluate_formula(DEFAULT_FORMULA, 75, 20, 3, 25, 350), 350)
        self.assertEqual(evaluate_formula("50 - m * v", 75, 20, 0, 25, 350), 25)

    def test_custom_formula_and_compiled_cache(self) -> None:
        expr = "m * 9.81 * v * (p / 100) + 50 + 0.5 * v * v"
        code = validate_formula(expr)
        watts = evaluate_compiled_formula(code, 80, 18, 2)
        expected = 80 * 9.81 * 5 * 0.02 + 50 + 0.5 * 25
        self.assertEqual(watts, int(round(expected / 5.0) * 5))

    def test_unsafe_or_broken_formulas_rejected(self) -> None:
        for expr in ("", "__import__('os').system('echo hi')",
                     "m.__class__", "lambda: 1", "m ** 9999",
                     "m / 0", "1 +", "m["):
            with self.subTest(expr=expr):
                with self.assertRaises(FormulaError):
                    evaluate_formula(expr, 75, 20, 0)


class IpRadioTests(unittest.TestCase):
    def test_region_reverse_geocode(self) -> None:
        payload = {
            "countryCode": "CH",
            "countryName": "Switzerland",
            "principalSubdivision": "Luzern",
            "city": "Ebikon",
        }
        with patch("daum_ergometer.ip_radio._get_json", return_value=payload) as mock_get:
            region = region_for_coords(47.07, 8.32)
        self.assertEqual(region.country_code, "CH")
        self.assertEqual(region.state, "Luzern")
        self.assertEqual(region.city, "Ebikon")
        self.assertEqual(region.label, "Ebikon, Luzern, Switzerland")
        self.assertIn("latitude=47.07000", mock_get.call_args[0][0])

    def test_station_search_prioritizes_nearby_geo_stations(self) -> None:
        region = RegionInfo(47.07, 8.32, "CH", "Switzerland", "Luzern", "Ebikon")
        rows = [
            {
                "stationuuid": "far", "name": "National CH", "url": "http://far/stream",
                "countrycode": "CH", "state": "", "votes": 500, "clickcount": 900,
            },
            {
                "stationuuid": "local", "name": "Radio Luzern", "url": "http://local/stream",
                "url_resolved": "https://local/stream", "codec": "AAC", "bitrate": 192000,
                "countrycode": "CH", "state": "Luzern", "geo_lat": 47.08, "geo_long": 8.33,
                "geo_distance": 1200.0, "votes": 10, "clickcount": 5,
            },
            {
                "stationuuid": "state", "name": "Radio Central", "url": "http://state/stream",
                "countrycode": "CH", "state": "Luzern", "votes": 50, "clickcount": 40,
            },
        ]
        with patch("daum_ergometer.ip_radio.radio_api_get", return_value=rows):
            stations = search_stations(region, radius_m=20_000)
        self.assertEqual([s.stationuuid for s in stations[:2]], ["local", "state"])
        self.assertEqual(stations[0].stream_url, "https://local/stream")
        self.assertEqual(stations[0].format_info, "AAC 192 kbps")
        self.assertIn("~1 km", stations[0].location)
        self.assertEqual(stations[-1].stationuuid, "far")

    def test_radius_and_player_command(self) -> None:
        self.assertAlmostEqual(search_radius_m(None, 47.0, 8.0), 100_000.0)
        self.assertEqual(search_radius_m((47.0, 8.0, 47.001, 8.001), 47.0, 8.0), 15_000.0)
        self.assertGreater(search_radius_m((47.0, 8.0, 47.5, 8.5), 47.25, 8.25), 15_000.0)
        with patch("daum_ergometer.ip_radio.shutil.which",
                   side_effect=lambda name: "/usr/bin/ffplay" if name == "ffplay" else None):
            from daum_ergometer.ip_radio import available_player
            self.assertEqual(available_player(), "ffplay")
        self.assertEqual(
            build_player_command("ffplay", "http://example/stream"),
            ["ffplay", "-nodisp", "-autoexit", "-loglevel", "error", "http://example/stream"],
        )


class WebcamTests(unittest.TestCase):
    def setUp(self) -> None:
        import daum_ergometer.webcam as wc
        wc._CAM_META_CACHE = (0.0, [])

    def test_fetch_foto_webcams_parses_online_cameras(self) -> None:
        payload = {"cams": [
            {
                "id": "brunnen", "name": "Brunnen", "offline": False, "hidden": False,
                "latitude": 46.995571, "longitude": 8.598627,
                "imgurl": "https://www.foto-webcam.eu/webcam/brunnen/current/400.jpg",
                "link": "https://www.foto-webcam.eu/webcam/brunnen/",
            },
            {
                "id": "broken", "name": "Broken", "offline": True,
                "latitude": 47.0, "longitude": 8.3,
                "imgurl": "https://example.invalid/a.jpg",
            },
        ]}
        with patch("daum_ergometer.webcam._get_json", return_value=payload):
            cams = fetch_foto_webcams()
        self.assertEqual(len(cams), 1)
        self.assertEqual(cams[0].name, "Brunnen")
        self.assertTrue(cams[0].image_url.endswith("/400.jpg"))

    def test_nearest_webcam_selects_closest_candidate(self) -> None:
        cams = [
            Webcam("far", "Far", 48.2, 16.4, "https://example/far.jpg"),
            Webcam("near", "Near", 47.08, 8.33, "https://example/near.jpg"),
            Webcam("mid", "Mid", 47.2, 8.5, "https://example/mid.jpg"),
        ]
        with patch("daum_ergometer.webcam.fetch_foto_webcams", return_value=cams), \
             patch("daum_ergometer.webcam.fetch_osm_webcams", return_value=[]):
            nearest, candidates = nearest_webcam(47.07, 8.32)
        self.assertIsNotNone(nearest)
        assert nearest is not None
        self.assertEqual(nearest.id, "near")
        self.assertLess(nearest.distance_m, 2000)
        self.assertEqual([c.id for c in candidates], ["near", "mid", "far"])
        self.assertIn("km", nearest.label)

    def test_scale_ratio_approximates_target(self) -> None:
        self.assertEqual(scale_ratio(0.9), (9, 10))
        self.assertEqual(scale_ratio(0.7), (7, 10))
        self.assertEqual(scale_ratio(2.5), (5, 2))
        num, den = scale_ratio(0.62)
        self.assertAlmostEqual(num / den, 0.62, delta=0.02)

    def test_fetch_image_validates_jpeg(self) -> None:
        jpeg = b"\xff\xd8\xff\xe0payload"
        with patch("daum_ergometer.webcam.urllib.request.urlopen") as mock_open:
            resp = mock_open.return_value.__enter__.return_value
            resp.headers.get.return_value = "image/jpeg"
            resp.read.return_value = jpeg
            self.assertEqual(fetch_image("https://example/cam.jpg"), jpeg)
            resp.headers.get.return_value = "text/html"
            resp.read.return_value = b"<html>not an image</html>"
            with self.assertRaises(ValueError):
                fetch_image("https://example/page")


class _Point:
    def __init__(self, grade_pct: float, distance_m: float) -> None:
        self.grade_pct = grade_pct
        self.distance_m = distance_m
        self.lat = 50.0
        self.lon = 8.0
        self.ele = 100.0


class _Route:
    total_distance_m = 5000.0

    def point_at_distance(self, distance_m: float):
        return _Point(2.0, distance_m)


class VirtualRiderTests(unittest.TestCase):
    def test_speed_for_power_and_grade(self) -> None:
        flat_150 = speed_for_power(150, 0.0, 75)
        flat_250 = speed_for_power(250, 0.0, 75)
        uphill_150 = speed_for_power(150, 5.0, 75)
        self.assertGreater(flat_250, flat_150)
        self.assertGreater(flat_150, uphill_150)
        self.assertEqual(speed_for_power(0, 0.0, 75), 0.0)

    def test_worker_accumulates_distance_while_riding(self) -> None:
        worker = VirtualRiderWorker(queue.Queue(), poll_interval=0.1)
        worker._execute("start_ride", _Route(), 0.0, False,
                        {"power_w": 200, "weight_kg": 75, "age": 35, "person": 1})
        first = worker._make_data()
        worker._last_tick -= 1.0
        second = worker._make_data()
        self.assertTrue(second.pedaling)
        self.assertGreater(second.distance_km, first.distance_km)
        self.assertGreater(second.speed_kmh, 0.0)
        self.assertEqual(second.person, 1)
        worker._execute("set_position", 1000.0, True)
        self.assertTrue(worker._reverse)
        self.assertAlmostEqual(worker._route_m, 1000.0)
        worker._execute("pause_ride")
        worker._last_tick -= 1.0
        paused = worker._make_data()
        self.assertFalse(paused.pedaling)

    def test_fixed_cadence_gear_shift_and_formula(self) -> None:
        worker = VirtualRiderWorker(queue.Queue(), poll_interval=0.1)
        worker._execute("start_ride", _Route(), 0.0, False, {
            "power_w": 180, "weight_kg": 75, "cadence_rpm": 90,
            "rollout_m": 3.6, "gear": 5, "min_watts": 25, "max_watts": 350,
            "formula": "50 + v * 2",
        })
        data = worker._make_data()
        self.assertAlmostEqual(data.cadence_rpm, 90.0)
        self.assertAlmostEqual(data.speed_kmh, 19.44, places=2)
        self.assertEqual(data.gear, 5)
        # 19.44 km/h = 5.4 m/s -> 50 + 5.4 * 2 = 60.8 W -> 60 W
        self.assertEqual(data.power_w, 60.0)

        # Shifting to a bigger gear increases speed and (via the formula) power.
        worker._execute("set_ride_params", {
            "rollout_m": 7.1, "gear": 9, "cadence_rpm": 80,
        })
        shifted = worker._make_data()
        self.assertEqual(shifted.gear, 9)
        self.assertAlmostEqual(shifted.cadence_rpm, 80.0)
        self.assertAlmostEqual(shifted.speed_kmh, 34.08, places=2)
        # 34.08 km/h = 9.467 m/s -> 50 + 9.467 * 2 = 68.9 W -> 70 W
        self.assertEqual(shifted.power_w, 70.0)

        # Refreshing the formula takes effect immediately.
        worker._execute("set_ride_params", {"formula": "m * v"})
        refreshed = worker._make_data()
        self.assertEqual(refreshed.power_w, 350.0)  # clamped to max_watts



class RunDataTests(unittest.TestCase):
    def test_parse_known_frame(self) -> None:
        frame = bytes(
            [
                0x40, 0x00, 0x00, 0x01, 0x01,  # header, address, prog, person, pedalling
                30, 82, 14,                    # 150 W, 82 rpm, 14 km/h
                0xD2, 0x01,                    # 466 -> 46.6 km
                0x10, 0x0E,                    # 3600 s
                0x64, 0x00,                    # 10.0 kJ
                145, 2, 5,                     # HR, pulse state, gear
                0xC8, 0x00,                    # 20.0 kJ real energy
            ]
        )
        data = parse_run_frame(frame)
        self.assertIsNotNone(data)
        assert data is not None
        self.assertTrue(data.pedaling)
        self.assertEqual(data.power_w, 150)
        self.assertEqual(data.cadence_rpm, 82)
        self.assertEqual(data.speed_kmh, 14)
        self.assertAlmostEqual(data.distance_km, 46.6)
        self.assertEqual(data.time_s, 3600)
        self.assertAlmostEqual(data.energy_kj, 10.0)
        self.assertEqual(data.heart_rate, 145)
        self.assertEqual(data.pulse_state, 2)
        self.assertEqual(data.gear, 5)
        self.assertAlmostEqual(data.energy_real_kj, 20.0)

    def test_standstill_reports_zero_power(self) -> None:
        frame = bytearray(19)
        frame[0] = 0x40
        frame[4] = 0
        frame[5] = 5
        frame[6] = 0
        data = parse_run_frame(bytes(frame))
        assert data is not None
        self.assertFalse(data.pedaling)
        self.assertEqual(data.power_w, 0)


class SimulatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.transport = SimulatedTransport()
        self.ergo = DaumErgometer(self.transport, timeout=0.5)
        self.assertEqual(self.ergo.open(), 0)

    def test_version(self) -> None:
        version = self.ergo.get_version()
        assert version is not None
        self.assertEqual(version["type_code"], 40)
        self.assertEqual(version["type_name"], "8008")

    def test_control_and_run_data(self) -> None:
        self.assertTrue(self.ergo.take_control(150))
        time.sleep(0.5)
        data = self.ergo.request_run_data()
        assert data is not None
        self.assertTrue(data.pedaling)
        self.assertEqual(data.power_w, 150)
        self.assertGreater(data.cadence_rpm, 0)
        self.assertGreater(data.speed_kmh, 0)

    def test_release(self) -> None:
        self.ergo.take_control(100)
        self.ergo.release_control()
        data = self.ergo.request_run_data()
        assert data is not None
        self.assertFalse(data.pedaling)
        self.assertEqual(data.power_w, 0)
        self.assertEqual(data.cadence_rpm, 0)
        self.assertEqual(data.speed_kmh, 0)

    def test_refuses_zero_watt(self) -> None:
        self.assertFalse(self.ergo.set_watt(0))

    def test_person_payload(self) -> None:
        person = PersonData(
            person=1,
            age=40,
            gender=0,
            height_cm=180,
            weight_kg=80,
            limit_watts=200,
            limit_pulse=150,
            limit_time_min=60,
            limit_distance_km=30,
            limit_kcal=700,
        )
        payload = person.to_payload()
        self.assertEqual(len(payload), 13)
        self.assertEqual(payload[0], 1)
        self.assertEqual(payload[8], 40)  # 200 W / 5
        self.assertEqual(payload[9], 150)

    def test_get_set_values(self) -> None:
        self.assertTrue(self.ergo.set_gear(5))
        self.assertTrue(self.ergo.set_program(0))
        self.assertTrue(self.ergo.set_pulse(150))
        self.assertTrue(self.ergo.set_speed(30))
        self.assertTrue(self.ergo.set_language(1))
        self.assertEqual(self.ergo.get_program(), 0)
        self.assertEqual(self.ergo.get_person(), 0)
        self.assertEqual(self.ergo.get_language(), 1)
        self.assertIsNotNone(self.ergo.get_timer())
        self.assertIsNotNone(self.ergo.get_date())
        self.assertAlmostEqual(self.ergo.get_temperature() or 0, 22.0)


class WorkoutTests(unittest.TestCase):
    def test_step_at(self) -> None:
        workout = Workout(
            name="test",
            steps=[
                WorkoutStep(60, 100, "a"),
                WorkoutStep(120, 200, "b"),
            ],
        )
        idx, start, step = workout.step_at(0)
        self.assertEqual((idx, start), (0, 0))
        assert step is not None
        self.assertEqual(step.watts, 100)
        idx, start, step = workout.step_at(61)
        self.assertEqual((idx, start), (1, 60))
        assert step is not None
        self.assertEqual(step.watts, 200)
        idx, start, step = workout.step_at(999)
        self.assertEqual(idx, 1)
        assert step is not None
        self.assertEqual(step.watts, 200)

    def test_json_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "workout.json")
            workout = builtin_workouts()[0]
            workout.save(path)
            loaded = Workout.load(path)
            self.assertEqual(loaded.name, workout.name)
            self.assertEqual(loaded.total_duration_s, workout.total_duration_s)
            self.assertEqual(len(loaded.steps), len(workout.steps))


class RecorderTests(unittest.TestCase):
    def test_csv_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "session.csv")
            recorder = TrainingRecorder(path, metadata={"notes": "test"})
            data = parse_run_frame(
                bytes(
                    [
                        0x40, 0x00, 0x00, 0x00, 0x01,
                        20, 80, 12,
                        0x0A, 0x00,
                        0x3C, 0x00,
                        0x32, 0x00,
                        130, 2, 3,
                        0x32, 0x00,
                    ]
                )
            )
            assert data is not None
            recorder.write(data, target_watts=100)
            summary = recorder.close({"workout": "test"})

            with open(path, newline="", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(len(rows), 1)
            self.assertEqual(list(rows[0].keys()), CSV_COLUMNS)
            self.assertEqual(rows[0]["power_w"], "100.0")
            self.assertEqual(rows[0]["heart_rate_bpm"], "130")

            with open(recorder.summary_path, encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved["statistics"]["samples"], 1)
            self.assertEqual(saved["workout"], "test")
            self.assertEqual(summary["metadata"]["notes"], "test")


class GpxTests(unittest.TestCase):
    def test_load_and_grade_mapping(self) -> None:
        gpx = """<?xml version=\"1.0\" encoding=\"UTF-8\"?>
<gpx version=\"1.1\" creator=\"test\" xmlns=\"http://www.topografix.com/GPX/1/1\">
  <trk><name>Test climb</name><trkseg>
    <trkpt lat=\"47.0000\" lon=\"8.0000\"><ele>100</ele></trkpt>
    <trkpt lat=\"47.0000\" lon=\"8.0013\"><ele>110</ele></trkpt>
    <trkpt lat=\"47.0000\" lon=\"8.0026\"><ele>130</ele></trkpt>
    <trkpt lat=\"47.0000\" lon=\"8.0039\"><ele>120</ele></trkpt>
  </trkseg></trk>
</gpx>"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "climb.gpx")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(gpx)
            route = load_gpx(path)
        self.assertEqual(route.name, "Test climb")
        self.assertGreater(route.total_distance_m, 200)
        self.assertGreater(route.max_ele, route.min_ele)
        start = route.point_at_distance(0)
        mid = route.point_at_distance(route.total_distance_m * 0.5)
        end = route.point_at_distance(route.total_distance_m)
        assert start and mid and end
        self.assertAlmostEqual(start.distance_m, 0.0)
        self.assertAlmostEqual(end.distance_m, route.total_distance_m)
        self.assertGreater(mid.grade_pct, 0)

        # watts mapping clamps and rounds to 5W
        self.assertEqual(watts_for_grade(0, base_watts=150, gain_watts_per_pct=10), 150)
        self.assertEqual(watts_for_grade(5, base_watts=150, gain_watts_per_pct=10), 200)
        self.assertEqual(watts_for_grade(-10, base_watts=150, gain_watts_per_pct=10, min_watts=80), 80)
        self.assertEqual(watts_for_grade(30, base_watts=150, gain_watts_per_pct=10, max_watts=350), 350)

        # each -1% grade subtracts gain from base power
        self.assertEqual(watts_for_grade(-3, base_watts=150, gain_watts_per_pct=10, min_watts=25), 120)
        # speed adds power above 20 km/h (quadratic rise)
        self.assertEqual(watts_for_grade(0, base_watts=150, gain_watts_per_pct=10, speed_kmh=20, speed_rise_watts=15), 150)
        self.assertEqual(watts_for_grade(0, base_watts=150, gain_watts_per_pct=10, speed_kmh=30, speed_rise_watts=15), 165)
        self.assertEqual(watts_for_grade(0, base_watts=150, gain_watts_per_pct=10, speed_kmh=40, speed_rise_watts=15), 210)
        # downhill + high speed: gain subtracted, speed term added
        self.assertEqual(
            watts_for_grade(-2, base_watts=150, gain_watts_per_pct=10,
                            min_watts=25, speed_kmh=30, speed_rise_watts=15),
            145,
        )
        # global settings defaults are present independently of user_profile
        self.assertEqual(DEFAULTS["gpx_map_refresh_hz"], 2)
        self.assertEqual(DEFAULTS["gpx_mapillary_refresh_hz"], 0.2)
        self.assertEqual(DEFAULTS["gpx_auto_tile_download_s"], 10)
        self.assertEqual(DEFAULTS["altitude_resistance"]["formula"], DEFAULT_FORMULA)
        self.assertEqual(len(DEFAULTS["altitude_resistance"]["gear_rollouts_m"]), GEAR_COUNT)
        self.assertEqual(DEFAULTS["altitude_resistance"]["virtual_cadence_rpm"], 90)

    def test_missing_elevation_is_added(self) -> None:
        gpx = """<?xml version="1.0"?>
<gpx version="1.1" creator="test">
  <trk><name>No elevation</name><trkseg>
    <trkpt lat="47.0000" lon="8.0000"/>
    <trkpt lat="47.0000" lon="8.0013"/>
    <trkpt lat="47.0000" lon="8.0026"/>
    <trkpt lat="47.0000" lon="8.0039"/>
  </trkseg></trk>
</gpx>"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "flat.gpx")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(gpx)
            route = load_gpx(path)
        self.assertFalse(route.has_elevation)
        self.assertFalse(route.elevation_added)
        self.assertEqual(route.max_ele, 0.0)

        elevations = [100.0, 110.0, 130.0, 120.0]
        enriched, source = enrich_route_elevation(
            route, fetcher=lambda coords: (elevations, "test DEM")
        )
        self.assertEqual(source, "test DEM")
        self.assertTrue(enriched.has_elevation)
        self.assertTrue(enriched.elevation_added)
        self.assertEqual([p.ele for p in enriched.points], elevations)
        self.assertEqual(enriched.min_ele, 100.0)
        self.assertEqual(enriched.max_ele, 130.0)
        self.assertGreater(enriched.total_ascent_m, 0)
        self.assertGreater(enriched.total_descent_m, 0)
        self.assertGreater(enriched.point_at_distance(120).grade_pct, 0)
        # Original route is unchanged and re-enriching is a no-op
        self.assertFalse(route.has_elevation)
        same, _ = enrich_route_elevation(enriched, fetcher=lambda coords: ([], "unused"))
        self.assertIs(same, enriched)

    def test_partial_elevation_is_interpolated(self) -> None:
        gpx = """<?xml version="1.0"?>
<gpx version="1.1" creator="test"><trk><trkseg>
  <trkpt lat="47.0000" lon="8.0000"><ele>100</ele></trkpt>
  <trkpt lat="47.0000" lon="8.0013"/>
  <trkpt lat="47.0000" lon="8.0026"><ele>130</ele></trkpt>
</trkseg></trk></gpx>"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "partial.gpx")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(gpx)
            route = load_gpx(path)
        self.assertTrue(route.has_elevation)
        self.assertTrue(route.elevation_added)
        self.assertAlmostEqual(route.points[1].ele, 115.0, places=1)

    def test_map_center_threshold(self) -> None:
        zoom = 13
        w, h = 1000.0, 600.0
        cx, cy = latlon_to_pixel(0.0, 0.0, zoom)
        min_x, min_y = cx - w / 2.0, cy - h / 2.0
        self.assertFalse(is_off_center(0.0, 0.0, zoom, min_x, min_y, w, h))
        self.assertFalse(is_off_center(0.0, 0.005, zoom, min_x, min_y, w, h))
        self.assertTrue(is_off_center(0.0, 0.02, zoom, min_x, min_y, w, h))
        self.assertTrue(is_off_center(0.02, 0.0, zoom, min_x, min_y, w, h))

    def test_map_tile_helpers(self) -> None:
        bounds = bounds_for_points([(47.0, 8.0), (47.01, 8.02)], margin=0.05)
        self.assertIsNotNone(bounds)
        z = choose_zoom(bounds, 800, 600)
        self.assertTrue(2 <= z <= 17)
        tiles = tiles_for_bounds(bounds, z, padding_tiles=1)
        self.assertTrue(tiles)
        # all tile indices in range
        n = 2 ** z
        for x, y in tiles:
            self.assertTrue(0 <= x < n)
            self.assertTrue(0 <= y < n)

        # full-canvas view bounds should be >= route bounds (covers visible area)
        view = bounds_for_canvas_view(bounds, width_px=1200, height_px=700, zoom=z, pad_px=40)
        self.assertLessEqual(view[0], bounds[0])
        self.assertLessEqual(view[1], bounds[1])
        self.assertGreaterEqual(view[2], bounds[2])
        self.assertGreaterEqual(view[3], bounds[3])


class MapillaryTests(unittest.TestCase):
    def test_bbox_stays_within_api_limit(self) -> None:
        for lat, lon in ((48.85, 2.35), (0.0, 0.0), (-70.0, 10.0)):
            min_lon, min_lat, max_lon, max_lat = _bbox_for_point(lat, lon, 500.0)
            self.assertLess(max_lat - min_lat, 0.01)
            self.assertLess(max_lon - min_lon, 0.01)

    def test_fetch_best_image_uses_oauth_header_and_signed_thumb_url(self) -> None:
        sample = {
            "data": [
                {
                    "id": "1",
                    "computed_geometry": {"type": "Point", "coordinates": [2.3522, 48.8566]},
                    "compass_angle": 30,
                    "thumb_1024_url": "https://cdn.example/1.jpg",
                },
                {
                    "id": "2",
                    "geometry": {"type": "Point", "coordinates": [2.3523, 48.8567]},
                    "compass_angle": 210,
                    "thumb_256_url": "https://cdn.example/2.jpg",
                },
            ]
        }
        jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(req)

            class Resp:
                def __init__(self, data):
                    self._data = data

                def read(self):
                    return self._data

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            if "graph.mapillary.com/images" in req.full_url:
                return Resp(json.dumps(sample).encode())
            return Resp(jpeg)

        with patch("daum_ergometer.mapillary.urllib.request.urlopen", side_effect=fake_urlopen):
            data, img = fetch_best_image(48.8566, 2.3522, access_token="MLY|test", heading_deg=30)
        self.assertEqual(data, jpeg)
        self.assertEqual(img.id, "1")
        self.assertIn("OAuth MLY|test", calls[0].get_header("Authorization"))
        self.assertNotIn("access_token", calls[0].full_url)
        self.assertEqual(calls[1].full_url, "https://cdn.example/1.jpg")

    def test_fetch_best_image_falls_back_on_failed_thumb(self) -> None:
        sample = {
            "data": [
                {"id": "1", "geometry": {"type": "Point", "coordinates": [2.3522, 48.8566]},
                 "thumb_1024_url": "https://cdn.example/stale.jpg"},
                {"id": "2", "geometry": {"type": "Point", "coordinates": [2.3522, 48.8566]},
                 "thumb_256_url": "https://cdn.example/good.jpg"},
            ]
        }
        jpeg = b"\xff\xd8\xff\xd9"

        def fake_urlopen(req, timeout=None):
            class Resp:
                def __init__(self, data):
                    self._data = data

                def read(self):
                    return self._data

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            if "graph.mapillary.com/images" in req.full_url:
                return Resp(json.dumps(sample).encode())
            if "stale.jpg" in req.full_url:
                err = urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b"expired"))
                err.close()
                raise err
            return Resp(jpeg)

        with patch("daum_ergometer.mapillary.urllib.request.urlopen", side_effect=fake_urlopen):
            data, img = fetch_best_image(48.8566, 2.3522, access_token="MLY|test")
        self.assertEqual(data, jpeg)
        self.assertEqual(img.id, "2")

    def test_jpeg_conversion_for_tk(self) -> None:
        rgb = bytes([200, 50, 50] * 16)
        ppm = b"P6\n4 4\n255\n" + rgb
        jpeg = b""
        if shutil.which("cjpeg"):
            p = subprocess.run(["cjpeg", "-progressive"], input=ppm, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            if p.returncode == 0 and p.stdout.startswith(b"\xff\xd8"):
                jpeg = p.stdout
        if not jpeg and shutil.which("ffmpeg"):
            p = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                 "-s", "4x4", "-i", "pipe:0", "-frames:v", "1", "-vcodec", "mjpeg", "-f", "image2", "pipe:1"],
                input=rgb, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
            )
            if p.returncode == 0 and p.stdout.startswith(b"\xff\xd8"):
                jpeg = p.stdout
        if not jpeg:
            self.skipTest("no JPEG encoder available")
        out, how = jpeg_to_tk_compatible_bytes(jpeg)
        self.assertIsNotNone(out, how)
        self.assertTrue(out.startswith((b"\x89PNG", b"P6\n")), out[:8])


if __name__ == "__main__":
    unittest.main()
