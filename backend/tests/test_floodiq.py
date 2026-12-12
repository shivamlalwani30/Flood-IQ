"""
Automated backend unit & integration test suite for FloodIQ.
Compatible with both `python -m unittest` and `pytest`.
"""

import asyncio
import math
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from core.flood_weights import (
    DEPTH_IMPASSABLE_CM,
    DEPTH_SLOW_CM,
    apply_flood_weights,
    edge_intersects_zone,
    get_flood_weight,
)
from core.graph_engine import get_graph, nearest_node
from core.movement_simulator import VEHICLE_SPEED_MPS, move_vehicle
from core.routing_engine import (
    NoPassableRouteError,
    compute_flood_aware_path,
    compute_vehicle_route,
    haversine_distance_m,
)
from core.state import state


class TestFloodWeightsAndGraph(unittest.TestCase):
    def setUp(self):
        self.G = get_graph()

    def test_nearest_node_validation_and_lookup(self):
        n = nearest_node(self.G, 12.935, 77.614)
        self.assertIn(n, self.G.nodes)
        with self.assertRaises(ValueError):
            nearest_node(self.G, float("nan"), 77.614)

    def test_flood_weight_thresholds(self):
        zone = {
            "zone_id": "TEST_Z",
            "center_lat": 12.935,
            "center_lng": 77.614,
            "radius_m": 600,
            "depth_cm": 0,
        }
        u = (12.935, 77.614)
        v = (12.939, 77.614)

        self.assertTrue(edge_intersects_zone(u, v, zone))
        self.assertEqual(get_flood_weight(100.0, u, v, [zone]), 100.0)

        zone["depth_cm"] = 20.0
        self.assertEqual(get_flood_weight(100.0, u, v, [zone]), 200.0)

        zone["depth_cm"] = 45.0
        self.assertEqual(get_flood_weight(100.0, u, v, [zone]), 500.0)

        zone["depth_cm"] = 65.0
        self.assertEqual(get_flood_weight(100.0, u, v, [zone]), float("inf"))

    def test_segment_intersection_without_endpoints_inside(self):
        zone = {
            "zone_id": "MID",
            "center_lat": 12.950,
            "center_lng": 77.620,
            "radius_m": 200,
        }
        # Horizontal line passing right through center, endpoints ~800m away
        u = (12.950, 77.612)
        v = (12.950, 77.628)
        self.assertTrue(edge_intersects_zone(u, v, zone))


class TestRoutingAndState(unittest.TestCase):
    def setUp(self):
        state.reset_all()
        self.G = get_graph()
        apply_flood_weights(self.G, [])

    def tearDown(self):
        state.reset_all()
        apply_flood_weights(self.G, [])

    def test_compute_vehicle_route_connects_exact_endpoints(self):
        orig = (12.9432, 77.6182)
        dest = (12.9610, 77.6387)
        path, dist_m, eta = compute_vehicle_route(self.G, orig[0], orig[1], dest[0], dest[1])
        self.assertGreater(len(path), 2)
        self.assertAlmostEqual(path[0][0], orig[0], places=5)
        self.assertAlmostEqual(path[0][1], orig[1], places=5)
        self.assertAlmostEqual(path[-1][0], dest[0], places=5)
        self.assertAlmostEqual(path[-1][1], dest[1], places=5)
        self.assertGreater(dist_m, 0)
        self.assertGreater(eta, 0)

    def test_no_backtracking_when_rerouted_mid_segment(self):
        # Node 0 is (12.935, 77.61), Node 1 is (12.935, 77.614)
        # Put vehicle 100m along segment 0->1 toward Node 1 and route east to Node 5.
        n0 = self.G.nodes[0]
        n1 = self.G.nodes[1]
        n5 = self.G.nodes[5]
        mid_lat = n0["y"]
        mid_lng = n0["x"] + 0.3 * (n1["x"] - n0["x"])
        path, _, _ = compute_vehicle_route(self.G, mid_lat, mid_lng, n5["y"], n5["x"])
        # Path should move east from mid_lng toward n1, NOT backtrack to n0["x"]
        self.assertGreaterEqual(path[1][1], mid_lng)

    def test_blocked_when_destination_inside_impassable_zone(self):
        state.set_flood_depth("KRM_01", 80.0)
        apply_flood_weights(self.G, state.active_zones_raw())
        with self.assertRaises(NoPassableRouteError):
            compute_vehicle_route(self.G, 12.9610, 77.6387, 12.935, 77.614)

    def test_atomic_movement_and_arrival(self):
        v = state.add_vehicle("TEST_AMB", 12.943, 77.618, "ambulance")
        route = [[12.943, 77.618], [12.94305, 77.618]]
        state.update_vehicle_route("TEST_AMB", eta_seconds=1.0, distance_m=5.5, status="en_route", route_coords=route)

        # Move 2m -> still en_route
        res = state.step_vehicle_movement("TEST_AMB", 2.0, VEHICLE_SPEED_MPS)
        self.assertIsNotNone(res)
        kind, snap = res
        self.assertEqual(kind, "moved")
        self.assertEqual(snap["status"], "en_route")
        self.assertGreater(snap["lat"], 12.943)
        self.assertGreater(snap["distance_m"], 0)

        # Move 20m -> arrives
        res2 = state.step_vehicle_movement("TEST_AMB", 20.0, VEHICLE_SPEED_MPS)
        self.assertIsNotNone(res2)
        kind2, snap2 = res2
        self.assertEqual(kind2, "arrived")
        self.assertEqual(snap2["status"], "arrived")
        self.assertEqual(snap2["eta_seconds"], 0.0)
        self.assertEqual(snap2["distance_m"], 0.0)

        # Further movement skips arrived vehicle
        self.assertIsNone(state.step_vehicle_movement("TEST_AMB", 10.0, VEHICLE_SPEED_MPS))

    def test_blocked_vehicle_does_not_move(self):
        state.add_vehicle("BLK_1", 12.943, 77.618, "ambulance")
        state.update_vehicle_route("BLK_1", eta_seconds=None, distance_m=None, status="blocked", route_coords=[])
        self.assertIsNone(state.step_vehicle_movement("BLK_1", 10.0, VEHICLE_SPEED_MPS))

    def test_coordinate_and_depth_validation(self):
        with self.assertRaises(ValueError):
            state.add_vehicle("BAD", 95.0, 77.6, "ambulance")
        with self.assertRaises(TypeError):
            state.set_flood_depth("KRM_01", True)
        with self.assertRaises(ValueError):
            state.set_flood_depth("KRM_01", float("inf"))


class TestFloodReroutingWorkflow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        state.reset_all()
        apply_flood_weights(get_graph(), [])

    def tearDown(self):
        state.reset_all()
        apply_flood_weights(get_graph(), [])

    async def test_flood_rerouting_blocking_and_recovery(self):
        from main import _apply_flood_event

        # Place ambulance at (12.939, 77.618) [node 14] going to (12.943, 77.630) [node 29].
        # Shortest dry path goes through KRM_02 [nodes 15, 16, 28].
        state.add_vehicle("AMB_R", 12.939, 77.618, "ambulance")
        state.set_vehicle_destination("AMB_R", 12.943, 77.630, "Test Dest")
        G = get_graph()
        apply_flood_weights(G, [])
        dry_path, dry_dist, dry_eta = compute_vehicle_route(G, 12.939, 77.618, 12.943, 77.630)
        state.update_vehicle_route("AMB_R", dry_eta, dry_dist, "en_route", dry_path, 12.943, 77.630, "Test Dest")

        # Also add an arrived vehicle to verify it is NOT re-dispatched by flood events.
        state.add_vehicle("AMB_DONE", 12.961, 77.6387, "ambulance")
        state.set_vehicle_destination("AMB_DONE", 12.961, 77.6387, "Hospital")
        state.update_vehicle_route("AMB_DONE", 0.0, 0.0, "arrived", [[12.961, 77.6387]])

        events = []

        async def fake_broadcast(event, data):
            events.append((event, data))

        with patch("core.websocket_manager.manager.broadcast", side_effect=fake_broadcast):
            # 1. Trigger severe flood on KRM_02 -> AMB_R must reroute around KRM_02
            await _apply_flood_event("KRM_02", 80.0)
            v = state.get_vehicle("AMB_R")
            self.assertEqual(v["status"], "en_route")
            self.assertNotEqual(v["route"], dry_path)
            self.assertGreater(v["distance_m"], dry_dist)
            reroute_events = [d for ev, d in events if ev == "vehicle_rerouted" and d["vehicle_id"] == "AMB_R"]
            self.assertEqual(len(reroute_events), 1)

            # Arrived vehicle stayed arrived
            self.assertEqual(state.get_vehicle("AMB_DONE")["status"], "arrived")

            # 2. Flood destination vicinity (make destination unreachable by flooding all zones or KRM_02 + surrounding)
            events.clear()
            # Move AMB_R into KRM_01 and flood KRM_01 -> must block & clear route
            state.update_vehicle_position("AMB_R", 12.935, 77.614)
            await _apply_flood_event("KRM_01", 85.0)
            v_blk = state.get_vehicle("AMB_R")
            self.assertEqual(v_blk["status"], "blocked")
            self.assertEqual(v_blk["route"], [])
            self.assertIsNone(v_blk["eta_seconds"])
            self.assertIsNone(v_blk["distance_m"])

            # 3. Recovery: dry KRM_01 -> blocked vehicle recovers & resumes en_route!
            events.clear()
            await _apply_flood_event("KRM_01", 0.0)
            v_rec = state.get_vehicle("AMB_R")
            self.assertEqual(v_rec["status"], "en_route")
            self.assertGreater(len(v_rec["route"]), 1)
            self.assertIsNotNone(v_rec["eta_seconds"])

    async def test_ws_request_route_endpoints_and_blocking(self):
        from main import _handle_ws_event

        state.add_vehicle("WS_AMB", 12.9395, 77.6185, "ambulance")
        events = []
        personal = []

        async def fake_broadcast(event, data):
            events.append((event, data))

        async def fake_personal(ws, event, data):
            personal.append((event, data))

        fake_ws = object()
        with (
            patch("core.websocket_manager.manager.broadcast", side_effect=fake_broadcast),
            patch("core.websocket_manager.manager.send_personal", side_effect=fake_personal),
        ):
            await _handle_ws_event(
                fake_ws,
                "request_route",
                {
                    "vehicle_id": "WS_AMB",
                    "destination_lat": 12.9612,
                    "destination_lng": 77.6389,
                    "destination_label": "Hospital",
                },
            )

            v = state.get_vehicle("WS_AMB")
            self.assertEqual(v["status"], "en_route")
            self.assertAlmostEqual(v["route"][0][0], 12.9395, places=5)
            self.assertAlmostEqual(v["route"][0][1], 77.6185, places=5)
            self.assertAlmostEqual(v["route"][-1][0], 12.9612, places=5)
            self.assertAlmostEqual(v["route"][-1][1], 77.6389, places=5)
            # No consecutive duplicates
            for p1, p2 in zip(v["route"], v["route"][1:]):
                self.assertNotEqual(p1, p2)

            rerouted = [d for ev, d in events if ev == "vehicle_rerouted" and d["vehicle_id"] == "WS_AMB"]
            self.assertEqual(len(rerouted), 1)
            self.assertEqual(rerouted[0]["new_path"], v["route"])

            # Now flood KRM_01 impassably and request route into KRM_01 -> must clear route & block
            state.set_flood_depth("KRM_01", 85.0)
            events.clear()
            await _handle_ws_event(
                fake_ws,
                "request_route",
                {
                    "vehicle_id": "WS_AMB",
                    "destination_lat": 12.9350,
                    "destination_lng": 77.6140,
                },
            )
            v_blk = state.get_vehicle("WS_AMB")
            self.assertEqual(v_blk["status"], "blocked")
            self.assertEqual(v_blk["route"], [])
            self.assertIsNone(v_blk["eta_seconds"])
            self.assertIsNone(v_blk["distance_m"])
            self.assertTrue(any(ev == "alert" and d["severity"] == "HIGH" for ev, d in personal))


class TestCorsConfiguration(unittest.TestCase):
    def test_cors_settings_defaults_and_wildcard_safety(self):
        from main import get_cors_settings

        origins, creds = get_cors_settings("")
        self.assertEqual(origins, ["http://localhost:5173"])
        self.assertTrue(creds)

        origins, creds = get_cors_settings("https://floodiq.vercel.app/, http://localhost:5173")
        self.assertEqual(origins, ["https://floodiq.vercel.app", "http://localhost:5173"])
        self.assertTrue(creds)

        origins, creds = get_cors_settings("*")
        self.assertEqual(origins, ["*"])
        self.assertFalse(creds)


if __name__ == "__main__":
    unittest.main(verbosity=2)
