"""Hardware-free tests for interactive Free-Roam OSM riding."""

from __future__ import annotations

import json
import math
import os
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from daum_ergometer.free_roam import (
    DEFAULT_ALLOWED_HIGHWAYS,
    DEFAULT_GPX_ROUTE_COLOR,
    DEFAULT_ROUTE_COLOR,
    HIGHWAY_TYPES,
    FreeRoamRide,
    FreeRoamRouteAdapter,
    OsmNetwork,
    OsmNode,
    OsmWay,
    apply_gpx_elevations,
    build_overpass_query,
    enrich_node_elevations,
    fetch_osm_area,
    parse_overpass,
    route_point_metrics,
    route_project_point,
    route_tolerance_m,
)
from daum_ergometer.gpx import GpxPoint
from daum_ergometer.settings import DEFAULTS, load_settings


class _IoMixin:
    """Synthetic two-road junction with a 10% climb on the eastbound road."""

    def make_network(self) -> OsmNetwork:
        nodes = {
            1: OsmNode(1, 47.0000, 7.9990, ele=100.0),
            2: OsmNode(2, 47.0000, 8.0000, ele=100.0),
            3: OsmNode(3, 47.0000, 8.0020, ele=140.0),
            4: OsmNode(4, 47.0010, 8.0000, ele=100.0),
            5: OsmNode(5, 46.9990, 8.0000, ele=100.0),
        }
        ways = {
            10: OsmWay(10, "secondary", [1, 2, 3], name="East Road"),
            20: OsmWay(20, "cycleway", [4, 2, 5], name="North-South Path"),
            30: OsmWay(30, "footway", [2, 5], name="Footpath"),
        }
        return OsmNetwork(nodes, ways, list(DEFAULT_ALLOWED_HIGHWAYS))


class OverpassTests(unittest.TestCase):
    def test_overpass_query_includes_one_hop_boundary_ways(self) -> None:
        # Ways sharing a node with the bbox ways must be fetched too, otherwise
        # junctions at the edge of a cached area look like dead ends.
        query = build_overpass_query(45.5703, 10.9925)
        self.assertIn("->.a;", query)
        self.assertIn("node(w.a)->.n;", query)
        self.assertIn("way[highway](bn.n)->.b;", query)
        self.assertIn("(.a; .b;);", query)

    def test_parse_overpass_nodes_and_ways(self) -> None:
        payload = {
            "elements": [
                {"type": "node", "id": 1, "lat": 47.0, "lon": 8.0,
                 "tags": {"ele": "412.5"}},
                {"type": "node", "id": 2, "lat": 47.0, "lon": 8.001},
                {"type": "way", "id": 9, "nodes": [1, 2],
                 "tags": {"highway": "cycleway", "name": "River",
                          "oneway": "yes"}},
                {"type": "way", "id": 10, "nodes": [1], "tags": {}},
            ]
        }
        nodes, ways = parse_overpass(payload)
        self.assertEqual(set(nodes), {1, 2})
        self.assertEqual(nodes[1].ele, 412.5)
        self.assertEqual(list(ways), [9])
        self.assertTrue(ways[9].oneway)
        self.assertEqual(ways[9].name, "River")

    def test_fetch_osm_area_uses_disk_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = os.path.join(tmp, "osm_ways")
            os.makedirs(cache)
            from daum_ergometer import free_roam
            gx = math.floor(8.0 / 0.018)
            gy = math.floor(47.0 / 0.018)
            cached = os.path.join(cache, f"area_{gx}_{gy}.json")
            with open(cached, "w", encoding="utf-8") as fh:
                json.dump({
                    "query_version": 2,
                    "nodes": {"1": {"lat": 47.0, "lon": 8.0, "ele": 400.0},
                              "2": {"lat": 47.0, "lon": 8.001, "ele": None}},
                    "ways": {"9": {"id": 9, "highway": "cycleway",
                                   "nodes": [1, 2], "name": "", "oneway": False}},
                }, fh)
            with patch.object(free_roam.urllib.request, "urlopen",
                              side_effect=AssertionError("cache should prevent network")):
                nodes, ways, path = fetch_osm_area(47.0, 8.0, cache_dir=cache)
            self.assertEqual(path, cached)
            self.assertEqual(nodes[1].ele, 400.0)
            self.assertEqual(ways[9].highway, "cycleway")

    def test_enrich_node_elevations_caches_results(self) -> None:
        calls = []

        def fake_fetcher(coords):
            calls.append(list(coords))
            return [450.0 + i for i in range(len(coords))], "Test DEM"

        with tempfile.TemporaryDirectory() as tmp:
            nodes = {1: OsmNode(1, 47.0, 8.0), 2: OsmNode(2, 47.0001, 8.0)}
            source = enrich_node_elevations(nodes, cache_dir=tmp, fetcher=fake_fetcher)
            self.assertEqual(source, "Test DEM")
            self.assertEqual([nodes[1].ele, nodes[2].ele], [450.0, 451.0])
            again = {1: OsmNode(1, 47.0, 8.0), 2: OsmNode(2, 47.0001, 8.0)}
            enrich_node_elevations(again, cache_dir=tmp, fetcher=fake_fetcher)
            self.assertEqual([again[1].ele, again[2].ele], [450.0, 451.0])
            self.assertEqual(len(calls), 1)


class OsmNetworkTests(_IoMixin, unittest.TestCase):
    def test_allowed_highways_are_configurable(self) -> None:
        net = self.make_network()
        self.assertEqual(len(net.allowed_way_list()), 2)
        net.set_allowed_highways(["cycleway"])
        self.assertEqual([w.id for w in net.allowed_way_list()], [20])

    def test_crossing_options_numbered_clockwise_from_heading(self) -> None:
        from daum_ergometer.free_roam import _cw_delta
        net = self.make_network()
        # Heading east (90 deg) arriving at node 2: straight east (90 deg) is
        # option 1, south (180 deg) is option 2, north (0 deg) is option 3.
        crossing = net.crossing_options(2, 90.0)
        deltas = [_cw_delta(90.0, o.heading_deg) for o in crossing.options]
        self.assertEqual(deltas, sorted(deltas))
        self.assertEqual([o.number for o in crossing.options], [1, 2, 3])
        # From east heading, U-turn west (270 deg) must be excluded.
        for opt in crossing.options:
            self.assertNotAlmostEqual(opt.heading_deg, 270.0, delta=1.0)
        self.assertEqual(sum(1 for o in crossing.options if o.way_id == 20), 2)

    def test_oneway_reverse_excluded(self) -> None:
        nodes = {1: OsmNode(1, 47.0, 8.0), 2: OsmNode(2, 47.0, 8.001)}
        net = OsmNetwork(nodes, {1: OsmWay(1, "cycleway", [1, 2], oneway=True)},
                         ["cycleway"])
        crossing = net.crossing_options(2, 90.0)
        self.assertEqual(crossing.options, [])

    def test_way_leg_points_follow_direction_to_way_end(self) -> None:
        net = self.make_network()
        north_south = net.way_leg_points(20, 2, 1)
        self.assertEqual(len(north_south), 2)
        self.assertAlmostEqual(north_south[0][0], 47.0)
        self.assertAlmostEqual(north_south[1][0], 46.999)
        backwards = net.way_leg_points(20, 2, -1)
        self.assertEqual(len(backwards), 2)
        self.assertAlmostEqual(backwards[1][0], 47.001)
        self.assertEqual(net.way_leg_points(20, 999, 1), [])

    def test_grade_profile_follows_connected_ways(self) -> None:
        net = self.make_network()
        pts, cur_d = net.grade_profile_points(10, 50.0, 1, 290.0)
        self.assertGreater(len(pts), 2)
        self.assertGreater(pts[-1].distance_m, 150.0)
        self.assertGreater(cur_d, 0.0)


class FreeRoamRideTests(_IoMixin, unittest.TestCase):
    def make_two_option_network(self) -> OsmNetwork:
        """East road ends at node 2; only the cross road north/south remains."""
        nodes = {
            1: OsmNode(1, 47.0, 7.9990, ele=100.0),
            2: OsmNode(2, 47.0, 8.0000, ele=100.0),
            4: OsmNode(4, 47.0010, 8.0000, ele=100.0),
            5: OsmNode(5, 46.9990, 8.0000, ele=100.0),
        }
        ways = {
            10: OsmWay(10, "secondary", [1, 2], name="East Road"),
            20: OsmWay(20, "cycleway", [4, 2, 5], name="North-South Path"),
        }
        return OsmNetwork(nodes, ways, list(DEFAULT_ALLOWED_HIGHWAYS))

    def test_more_than_two_ways_defaults_to_option_2(self) -> None:
        net = self.make_network()  # straight + south + north = 3 options
        ride = FreeRoamRide(net, 47.0, 7.9995)
        self.assertEqual(ride.way_id, 10)
        self.assertEqual(ride.direction, 1)
        self.assertTrue(ride.advance(10.0))  # junction preview appears
        self.assertIsNotNone(ride.crossing)
        self.assertEqual(len(ride.crossing.options), 3)
        self.assertEqual(ride.crossing.default_number, 2)
        self.assertEqual(ride.crossing.choice, 2)
        self.assertFalse(ride.waiting)
        traveled = ride.traveled_m
        # Movement never stops; the default option (2 = cross road south) is
        # applied automatically on reaching the junction.
        for _ in range(10):
            if ride.way_id != 10:
                break
            ride.advance(10.0, power_w=120, cadence_rpm=90,
                         heart_rate=110, speed_kmh=20, dt_s=0.5)
        self.assertEqual(ride.way_id, 20)
        self.assertEqual(ride.direction, 1)
        self.assertIsNone(ride.crossing)
        self.assertFalse(ride.waiting)
        self.assertGreater(ride.traveled_m, traveled)
        self.assertGreater(ride.traveled_m, 37.0)

    def test_two_ways_default_to_option_1(self) -> None:
        net = self.make_two_option_network()
        ride = FreeRoamRide(net, 47.0, 7.9995)
        self.assertTrue(ride.advance(10.0))
        self.assertEqual(len(ride.crossing.options), 2)
        self.assertEqual(ride.crossing.default_number, 1)
        for _ in range(10):
            if ride.way_id != 10:
                break
            ride.advance(10.0)
        self.assertEqual(ride.way_id, 20)
        self.assertEqual(ride.direction, 1)  # south toward node 5
        self.assertIsNone(ride.crossing)
        self.assertFalse(ride.waiting)

    def test_one_way_defaults_to_option_1_and_dead_end_turns_around(self) -> None:
        nodes = {
            1: OsmNode(1, 47.0, 7.9990, ele=100.0),
            2: OsmNode(2, 47.0, 8.0000, ele=100.0),
            4: OsmNode(4, 47.0010, 8.0000, ele=100.0),
        }
        ways = {
            10: OsmWay(10, "secondary", [1, 2], name="East Road"),
            20: OsmWay(20, "cycleway", [4, 2], name="North Path"),
        }
        net = OsmNetwork(nodes, ways, list(DEFAULT_ALLOWED_HIGHWAYS))
        ride = FreeRoamRide(net, 47.0, 7.9995)
        self.assertTrue(ride.advance(10.0))
        self.assertEqual(len(ride.crossing.options), 1)
        self.assertEqual(ride.crossing.choice, 1)
        for _ in range(10):
            if ride.way_id != 10:
                break
            ride.advance(10.0)
        self.assertEqual(ride.way_id, 20)
        self.assertEqual(ride.direction, -1)  # north toward node 4

        # Dead end (way 10 only): no selectable way -> no 0-only junction is
        # shown, and the ride does NOT auto-turn at the true way end.
        dead_nodes = {
            1: OsmNode(1, 47.0, 7.9990, ele=100.0),
            2: OsmNode(2, 47.0, 8.0000, ele=100.0),
        }
        dead = OsmNetwork(dead_nodes, {10: OsmWay(10, "secondary", [1, 2])},
                          ["secondary"])
        ride = FreeRoamRide(dead, 47.0, 7.9995)
        self.assertFalse(ride.advance(10.0))
        self.assertIsNone(ride.crossing)
        for _ in range(10):
            ride.advance(10.0)
            self.assertIsNone(ride.crossing)
        self.assertEqual(ride.direction, 1)       # no automatic turn-around
        self.assertTrue(ride.at_dead_end)
        self.assertAlmostEqual(ride.pos_m, dead.way_length_m(10), delta=0.2)
        # Turning around remains an explicit rider action (key 0).
        self.assertTrue(ride.turn_around_now())
        self.assertEqual(ride.direction, -1)
        self.assertFalse(ride.at_dead_end)

    def test_reverse_leg_of_curved_way_is_not_numbered(self) -> None:
        nodes = {
            1: OsmNode(1, 47.0, 7.9990, ele=100.0),
            2: OsmNode(2, 47.0, 8.0000, ele=100.0),
            3: OsmNode(3, 47.00015, 8.00015, ele=100.0),  # curve at the end
            4: OsmNode(4, 47.00030, 8.0020, ele=100.0),
        }
        ways = {
            10: OsmWay(10, "secondary", [1, 2, 3], name="Curve"),
            20: OsmWay(20, "secondary", [3, 4], name="Out"),
        }
        net = OsmNetwork(nodes, ways, ["secondary"])
        ride = FreeRoamRide(net, 47.0, 7.9995)
        ride._refresh_crossing(3)
        self.assertIsNotNone(ride.crossing)
        self.assertTrue(ride.crossing.options)
        for opt in ride.crossing.options:
            # The reverse leg back along the current way must never be a
            # numbered option (only 0 = turn around).
            self.assertFalse(opt.way_id == 10 and opt.direction == -1)

    def test_hairpin_continuation_at_way_end_is_taken_silently(self) -> None:
        # Way 10 ends at node 2; way 20 continues from node 2 back around a
        # hairpin (bearing delta ~180 deg), so normal crossing options are
        # empty.  The junction must not be shown and must not turn around:
        # the ride silently follows the physical continuation way 20.
        nodes = {
            1: OsmNode(1, 47.0, 7.9990, ele=100.0),
            2: OsmNode(2, 47.0, 8.0000, ele=100.0),
            3: OsmNode(3, 47.0, 7.9998, ele=100.0),
        }
        ways = {
            10: OsmWay(10, "secondary", [1, 2], name="In"),
            20: OsmWay(20, "secondary", [2, 3], name="HairpinOut"),
        }
        net = OsmNetwork(nodes, ways, ["secondary"])
        ride = FreeRoamRide(net, 47.0, 7.9995)
        self.assertEqual(ride.direction, 1)
        # Normal options are indeed empty (only 0 would be shown).
        heading = ride._node_incoming_heading(2)
        self.assertEqual(net.crossing_options(2, heading).options, [])
        for _ in range(4):
            self.assertFalse(ride.advance(10.0))
            self.assertIsNone(ride.crossing)
        self.assertEqual(ride.way_id, 20)   # silently took the continuation
        self.assertEqual(ride.direction, 1)
        self.assertGreater(ride.traveled_m, 37.0)

    def test_empty_option_junction_is_ignored_and_ride_goes_ahead(self) -> None:
        # Current way 10 bends back sharply at node 2 (so its forward leg is
        # excluded as U-turn) and way 20 enters node 2 one-way in the travel
        # direction (no outgoing leg) => junction with only "0" (no options).
        # It must be ignored: the ride stays on way 10 and goes ahead.
        nodes = {
            1: OsmNode(1, 47.0, 7.9990, ele=100.0),
            2: OsmNode(2, 47.0, 8.0000, ele=100.0),
            3: OsmNode(3, 47.0, 7.9999, ele=100.0),
            4: OsmNode(4, 47.0, 7.9989, ele=100.0),
            5: OsmNode(5, 47.0, 7.9979, ele=100.0),
            6: OsmNode(6, 47.0005, 8.0000, ele=100.0),
        }
        ways = {
            10: OsmWay(10, "secondary", [1, 2, 3, 4, 5], name="Bent"),
            20: OsmWay(20, "cycleway", [6, 2], name="OneWayIn", oneway=True),
        }
        net = OsmNetwork(nodes, ways, ["secondary", "cycleway"])
        ride = FreeRoamRide(net, 47.0, 7.9995)
        self.assertEqual(ride.way_id, 10)
        self.assertEqual(ride.direction, 1)
        # Show that this node really has no selectable options.
        heading = ride.heading_deg()
        crossing = net.crossing_options(2, heading, incoming_way_id=10)
        self.assertEqual(crossing.options, [])
        for _ in range(4):
            self.assertFalse(ride.advance(10.0))
            self.assertIsNone(ride.crossing)   # never shown as 0-only junction
        self.assertEqual(ride.way_id, 10)      # stayed on current way
        self.assertEqual(ride.direction, 1)    # did NOT turn around
        self.assertGreater(ride.pos_m, net.node_distance_on_way(10, 2))

    def test_override_before_junction_and_change_mind(self) -> None:
        net = self.make_network()
        ride = FreeRoamRide(net, 47.0, 7.9995)
        self.assertTrue(ride.advance(10.0))
        self.assertEqual(ride.crossing.default_number, 2)
        # Rider chooses option 1 before the junction, then changes to 3, then
        # settles on option 1; the ride has not jumped or stopped.
        self.assertEqual(ride.way_id, 10)
        self.assertTrue(ride.select_option(1))
        self.assertEqual(ride.crossing.choice, 1)
        self.assertTrue(ride.select_option(3))
        self.assertEqual(ride.crossing.choice, 3)
        self.assertFalse(ride.select_option(99))
        self.assertEqual(ride.crossing.choice, 3)
        self.assertTrue(ride.select_option(1))
        self.assertEqual(ride.crossing.choice, 1)
        self.assertAlmostEqual(ride.traveled_m, 10.0)
        for _ in range(10):
            ride.advance(10.0)
            if ride.crossing is None:
                break
        # Option 1 is the straight continuation of Main (east).
        self.assertEqual(ride.way_id, 10)
        self.assertEqual(ride.direction, 1)
        self.assertIsNone(ride.crossing)
        self.assertGreater(ride.traveled_m, 37.0)

    def test_turn_around_override_reverses_grade(self) -> None:
        # Straight 3 % climb with a side junction 300 m from the start.
        m_per_lon = 111320.0 * math.cos(math.radians(47.0))
        nodes = {
            i: OsmNode(i, 47.0, 8.0 + i * 50.0 / m_per_lon, ele=100.0 + 1.5 * i)
            for i in range(11)
        }
        side_lon = 8.0 + 6 * 50.0 / m_per_lon
        nodes[100] = OsmNode(100, 47.001, side_lon, ele=105.0)
        nodes[101] = OsmNode(101, 46.999, side_lon, ele=105.0)
        ways = {
            1: OsmWay(1, "secondary", list(range(11)), name="Climb"),
            2: OsmWay(2, "cycleway", [100, 6, 101], name="Side"),
        }
        net = OsmNetwork(nodes, ways, ["secondary", "cycleway"])
        ride = FreeRoamRide(net, 47.0, 8.0 + 1.0 / m_per_lon)
        for _ in range(40):
            if ride.crossing is not None:
                break
            ride.advance(10.0)
        self.assertIsNotNone(ride.crossing)
        self.assertEqual(ride.crossing.node_id, 6)
        # Override the >2-way default with option 1 (straight uphill).
        self.assertTrue(ride.select_option(1))
        forward = ride.grade_pct(500.0)
        self.assertGreater(forward, 1.0)
        # Change mind before the junction: turn around (0), climb back down.
        self.assertTrue(ride.select_option(0))
        for _ in range(20):
            if ride.direction < 0:
                break
            ride.advance(10.0)
        self.assertEqual(ride.direction, -1)
        self.assertIsNone(ride.crossing)
        for _ in range(10):
            ride.advance(10.0)
        backward = ride.grade_pct(500.0)
        self.assertLess(backward, -1.0)
        self.assertLess(abs(backward + forward), 4.0)

    def test_lookahead_filter_removes_short_elevation_spike(self) -> None:
        m_per_lon = 111320.0 * math.cos(math.radians(47.0))
        # 5 % road, 25 m node spacing, one +10 m bad node at 150 m.
        nodes = {
            i: OsmNode(i, 47.0, 8.0 + i * 25.0 / m_per_lon,
                       ele=100.0 + 0.05 * i * 25.0 + (10.0 if i == 6 else 0.0))
            for i in range(25)
        }
        net = OsmNetwork(nodes, {1: OsmWay(1, "secondary", list(range(25)))},
                         ["secondary"])
        filtered = FreeRoamRide(net, 47.0, 8.0 + 80.0 / m_per_lon)
        raw = FreeRoamRide(net, 47.0, 8.0 + 80.0 / m_per_lon,
                           grade_lookahead_m=0.0)
        self.assertGreater(raw.grade_pct(500.0), 5.5)
        self.assertAlmostEqual(filtered.grade_pct(500.0), 5.0, delta=0.3)

        # A real step-up that stays high is not removed by the filter.
        held_nodes = {
            i: OsmNode(i, 47.0, 8.0 + i * 25.0 / m_per_lon,
                       ele=100.0 + 0.05 * i * 25.0 + (10.0 if i >= 4 else 0.0))
            for i in range(25)
        }
        held = OsmNetwork(held_nodes,
                          {1: OsmWay(1, "secondary", list(range(25)))},
                          ["secondary"])
        f2 = FreeRoamRide(held, 47.0, 8.0 + 80.0 / m_per_lon)
        r2 = FreeRoamRide(held, 47.0, 8.0 + 80.0 / m_per_lon,
                          grade_lookahead_m=0.0)
        self.assertAlmostEqual(f2.grade_pct(500.0), r2.grade_pct(500.0), delta=0.2)
        self.assertGreater(f2.grade_pct(500.0), 8.0)

    def test_turn_around_now_immediate_at_any_time(self) -> None:
        net = self.make_network()
        ride = FreeRoamRide(net, 47.0, 7.9995)
        self.assertTrue(ride.advance(10.0))  # crossing preview is active
        self.assertIsNotNone(ride.crossing)
        way, direction, pos, traveled = ride.way_id, ride.direction, ride.pos_m, ride.traveled_m
        self.assertTrue(ride.turn_around_now())
        self.assertEqual(ride.way_id, way)
        self.assertEqual(ride.direction, -direction)
        self.assertAlmostEqual(ride.pos_m, pos)
        self.assertAlmostEqual(ride.traveled_m, traveled)
        self.assertIsNone(ride.crossing)
        self.assertFalse(ride.waiting)
        ride.advance(5.0)
        self.assertLess(ride.pos_m, pos)  # now moving back the other way

    def test_samples_and_gpx_export(self) -> None:
        net = self.make_network()
        ride = FreeRoamRide(net, 47.0, 7.9995)
        for i in range(4):
            ride.advance(8.0, power_w=125 + 5 * i, cadence_rpm=90,
                         heart_rate=120 + i, speed_kmh=20.0,
                         grade_pct=2.5, dt_s=0.5)
        xml_text = ride.to_gpx(name="Test <Free> Roam")
        root = ET.fromstring(xml_text)
        ns = {"g": "http://www.topografix.com/GPX/1/1"}
        self.assertEqual(len(root.findall(".//g:trkpt", ns)), len(ride.samples))
        extensions = root.findall(".//g:extensions", ns)
        texts = [ET.tostring(e, encoding="unicode") for e in extensions]
        self.assertTrue(any("power" in t for t in texts))
        self.assertTrue(any("allowed_highways" in t for t in texts))
        self.assertEqual(root.find(".//g:name", ns).text, "Test <Free> Roam")

    def test_route_adapter_exposes_grade(self) -> None:
        net = self.make_network()
        ride = FreeRoamRide(net, 47.0, 7.9995)
        adapter = FreeRoamRouteAdapter(ride)
        self.assertEqual(adapter.total_distance_m, 0.0)
        self.assertAlmostEqual(adapter.grade_at_distance(0.0, 500.0),
                               ride.grade_pct(500.0))
        point = adapter.point_at_distance(0.0)
        self.assertAlmostEqual(point.lat, ride.position().lat)


class ElevationFallbackTests(unittest.TestCase):
    def test_missing_node_elevations_are_interpolated_not_zero(self) -> None:
        m_per_lon = 111320.0 * math.cos(math.radians(47.0))
        # ~100 m node spacing, 2 % climb; middle nodes have no elevation.
        nodes = {
            i: OsmNode(i, 47.0, 8.0 + i * 100.0 / m_per_lon,
                       ele=None if i in (1, 2, 3) else 100.0 + 2.0 * i)
            for i in range(5)
        }
        net = OsmNetwork(nodes, {1: OsmWay(1, "secondary", [0, 1, 2, 3, 4])},
                         ["secondary"])
        for node in net.nodes.values():
            self.assertIsNotNone(node.ele)
            self.assertGreater(node.ele, 90.0)
        mid = net.point_on_way(1, net.way_length_m(1) / 2.0)
        self.assertIsNotNone(mid)
        self.assertAlmostEqual(mid[2], 104.0, delta=1.0)

        ride = FreeRoamRide(net, 47.0, 8.0 + 10.0 / m_per_lon)
        self.assertGreater(ride.position(with_grade=False).ele, 90.0)
        self.assertAlmostEqual(ride.grade_pct(500.0), 2.0, delta=0.3)

    def test_unavailable_dem_leaves_none_instead_of_fake_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            nodes = {1: OsmNode(1, 47.0, 8.0), 2: OsmNode(2, 47.0, 8.001)}

            def failing_fetcher(coords):
                raise RuntimeError("HTTP 429 Too Many Requests")

            source = enrich_node_elevations(nodes, cache_dir=tmp, fetcher=failing_fetcher)
            self.assertIsNone(nodes[1].ele)
            self.assertIsNone(nodes[2].ele)
            self.assertIn("unavailable", source)


class CrossingVisibilityTests(unittest.TestCase):
    """Only the single next junction ahead, and only while visible on the map."""

    def make_crossing_network(self) -> OsmNetwork:
        deg = 0.001  # ~111 m north-south, ~76 m east-west at lat 47
        nodes = {
            1: OsmNode(1, 47.0, 8.0 - deg, ele=100.0),
            2: OsmNode(2, 47.0, 8.0, ele=100.0),
            3: OsmNode(3, 47.0, 8.0 + deg, ele=100.0),
            4: OsmNode(4, 47.0 + deg, 8.0, ele=100.0),
            5: OsmNode(5, 47.0 - deg, 8.0, ele=100.0),
        }
        ways = {
            10: OsmWay(10, "secondary", [1, 2, 3], name="Main"),
            20: OsmWay(20, "cycleway", [4, 2, 5], name="Cross"),
        }
        return OsmNetwork(nodes, ways, ["secondary", "cycleway"])

    def test_invisible_crossing_is_ignored_mid_way(self) -> None:
        net = self.make_crossing_network()
        start_lon = 8.0 - 0.0002  # ~15 m west of node 2
        ride = FreeRoamRide(net, 47.0, start_lon,
                            crossing_visible=lambda _nid: False)
        for _ in range(5):
            wait = ride.advance(10.0, power_w=120, cadence_rpm=90,
                                heart_rate=110, speed_kmh=20, dt_s=0.5)
            self.assertFalse(wait)
            self.assertFalse(ride.waiting)
        # The ride passed the invisible junction on the same way.
        self.assertEqual(ride.way_id, 10)
        self.assertEqual(ride.direction, 1)
        self.assertGreater(ride.traveled_m, 40.0)

    def test_visible_crossing_preview_can_be_skipped(self) -> None:
        net = self.make_crossing_network()
        start_lon = 8.0 - 0.0002
        state = {"visible": True}
        ride = FreeRoamRide(net, 47.0, start_lon,
                            crossing_visible=lambda _nid: state["visible"])
        self.assertTrue(ride.advance(10.0))
        self.assertIsNotNone(ride.crossing)
        self.assertEqual(ride.crossing.node_id, 2)
        self.assertFalse(ride.waiting)
        # Panning the junction out of view dismisses the preview; the ride
        # continues on the current way and passes the ignored junction.
        state["visible"] = False
        self.assertTrue(ride.skip_crossing())
        self.assertIsNone(ride.crossing)
        self.assertEqual(ride.way_id, 10)
        wait = ride.advance(20.0)
        self.assertFalse(wait)
        self.assertGreater(ride.traveled_m, 25.0)
        self.assertEqual(ride.way_id, 10)
        self.assertEqual(ride.direction, 1)

    def test_invisible_crossing_automatically_takes_straightest_at_way_end(self) -> None:
        # Way 10 ends at node 2 where way 20 crosses: ignoring the invisible
        # end-of-way junction automatically continues on the straightest option.
        nodes = {
            1: OsmNode(1, 47.0, 7.9990, ele=100.0),
            2: OsmNode(2, 47.0, 8.0000, ele=100.0),
            4: OsmNode(4, 47.0010, 8.0000, ele=100.0),
            5: OsmNode(5, 46.9990, 8.0000, ele=100.0),
        }
        ways = {
            10: OsmWay(10, "secondary", [1, 2], name="East Road"),
            20: OsmWay(20, "cycleway", [4, 2, 5], name="North-South Path"),
        }
        net = OsmNetwork(nodes, ways, list(DEFAULT_ALLOWED_HIGHWAYS))
        ride = FreeRoamRide(net, 47.0, 7.9995,
                            crossing_visible=lambda _nid: False)
        for _ in range(8):
            self.assertFalse(ride.advance(10.0))
        self.assertFalse(ride.waiting)
        # Ignored end-of-way junction: straightest option (Cross) was taken.
        self.assertEqual(ride.way_id, 20)
        self.assertIsNone(ride.crossing)
        self.assertGreater(ride.traveled_m, 37.0)

    def test_predicate_false_then_true_shows_preview_and_auto_passes(self) -> None:
        net = self.make_crossing_network()
        state = {"visible": False}
        ride = FreeRoamRide(net, 47.0, 8.0 - 0.0002,
                            crossing_visible=lambda _nid: state["visible"])
        self.assertFalse(ride.advance(10.0))  # still approaching, invisible
        state["visible"] = True
        self.assertTrue(ride.advance(1.0))    # preview appears before junction
        self.assertEqual(ride.crossing.node_id, 2)
        ride.advance(20.0)                     # auto default choice applied
        self.assertIsNone(ride.crossing)
        self.assertFalse(ride.waiting)


class GpxOverlayTests(unittest.TestCase):
    def make_route(self) -> list[GpxPoint]:
        # straight east-west GPX track with two segments
        return [
            GpxPoint(lat=47.0, lon=8.000, ele=100.0, distance_m=0.0),
            GpxPoint(lat=47.0, lon=8.001, ele=100.0, distance_m=76.0),
            GpxPoint(lat=47.0, lon=8.002, ele=100.0, distance_m=152.0),
        ]

    def test_point_on_and_off_route(self) -> None:
        pts = self.make_route()
        dist, along = route_point_metrics(47.0, 8.0005, pts)
        self.assertAlmostEqual(dist, 0.0, delta=1.0)
        self.assertAlmostEqual(along, 38.0, delta=2.0)
        # ~111 m north of the track at the second point
        dist_off, _along = route_point_metrics(47.001, 8.001, pts)
        self.assertGreater(dist_off, 100.0)
        self.assertLess(dist_off, 120.0)

    def test_project_point_onto_route_snaps_to_track(self) -> None:
        pts = self.make_route()
        # Click slightly north of the track between the first two vertices.
        plat, plon, dist, along = route_project_point(47.0004, 8.0005, pts)
        self.assertAlmostEqual(plat, 47.0, delta=1e-4)
        self.assertAlmostEqual(plon, 8.0005, delta=1e-4)
        self.assertLess(dist, 60.0)
        self.assertAlmostEqual(along, 38.0, delta=3.0)

    def test_tolerance_allows_small_osm_offset(self) -> None:
        self.assertEqual(route_tolerance_m(0.0), 30.0)
        self.assertEqual(route_tolerance_m(20.0), 35.0)
        # A point around 25 m off a track with a 15 m baseline stays "on route",
        # while a 65 m deviation is clearly "left".
        self.assertLess(25.0, route_tolerance_m(15.0))
        self.assertGreater(65.0, route_tolerance_m(15.0))

    def test_apply_gpx_elevations_replaces_noisy_dem_near_track(self) -> None:
        pts = self.make_route()
        gpx_points = [(p.lat, p.lon, 100.0 + p.distance_m * 0.03, p.distance_m)
                      for p in pts]
        # Midway between the two sampled elevations would be 102.28 m there.
        gpx_points[1] = (pts[1].lat, pts[1].lon, 104.56, pts[1].distance_m)
        nodes = {
            1: OsmNode(1, 47.00005, 8.0005, ele=150.0),     # on track
            2: OsmNode(2, 47.01, 8.0005, ele=999.0),        # ~1 km off track
            3: OsmNode(3, 47.0, 8.001, ele=None),           # at second point
        }
        updated = apply_gpx_elevations(nodes, gpx_points, max_dist_m=30.0)
        self.assertEqual(updated, 2)
        self.assertAlmostEqual(nodes[1].ele, 102.28, delta=0.3)
        self.assertAlmostEqual(nodes[3].ele, 104.56, delta=0.05)
        self.assertEqual(nodes[2].ele, 999.0)


class NetworkMergeTests(unittest.TestCase):
    def test_add_data_merges_nodes_and_ways(self) -> None:
        nodes1 = {
            1: OsmNode(1, 47.0, 8.0, ele=100.0),
            2: OsmNode(2, 47.0, 8.001, ele=100.0),
        }
        ways1 = {10: OsmWay(10, "cycleway", [1, 2])}
        net = OsmNetwork(nodes1, ways1, ["cycleway"])
        self.assertEqual(len(net.allowed_way_list()), 1)
        nodes2 = {
            2: OsmNode(2, 47.0, 8.001, ele=None),
            3: OsmNode(3, 47.0, 8.002, ele=105.0),
        }
        ways2 = {
            10: OsmWay(10, "cycleway", [1, 2]),  # duplicate ignored
            20: OsmWay(20, "cycleway", [2, 3], name="New"),
        }
        added = net.add_data(nodes2, ways2)
        self.assertEqual(added, 1)
        self.assertEqual(len(net.allowed_way_list()), 2)
        self.assertIn(3, net.nodes)
        # Existing node elevation is preserved when the new copy has none.
        self.assertEqual(net.nodes[2].ele, 100.0)
        self.assertEqual(len(net._node_ways[2]), 2)


class FreeRoamSettingsTests(unittest.TestCase):
    def test_defaults(self) -> None:
        self.assertEqual(DEFAULTS["route_color"], DEFAULT_ROUTE_COLOR)
        self.assertEqual(DEFAULTS["gpx_route_color"], DEFAULT_GPX_ROUTE_COLOR)
        self.assertNotEqual(DEFAULT_GPX_ROUTE_COLOR.lower(),
                            DEFAULT_ROUTE_COLOR.lower())
        self.assertEqual(set(DEFAULTS["free_roam"]["allowed_highways"]),
                         set(DEFAULT_ALLOWED_HIGHWAYS))
        self.assertEqual(set(HIGHWAY_TYPES), {
            "motorway", "trunk", "primary", "secondary",
            "tertiary", "unclassified", "service", "cycleway",
        })

    def test_load_settings_validates_color_and_highways(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "daum_ergometer", "settings.json")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({
                    "route_color": "not-a-color",
                    "gpx_route_color": "#12345",
                    "free_roam": {"allowed_highways": ["cycleway", "bogus"]},
                }, fh)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                settings = load_settings()
            self.assertEqual(settings["route_color"], DEFAULT_ROUTE_COLOR)
            self.assertEqual(settings["gpx_route_color"], DEFAULT_GPX_ROUTE_COLOR)
            self.assertEqual(settings["free_roam"]["allowed_highways"], ["cycleway"])
            # A valid custom GPX route color is preserved.
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"gpx_route_color": "#ff8800"}, fh)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}):
                settings = load_settings()
            self.assertEqual(settings["gpx_route_color"], "#ff8800")


if __name__ == "__main__":
    unittest.main()
