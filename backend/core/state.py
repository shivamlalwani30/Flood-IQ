"""
core/state.py

Shared in-memory application state.

Flood zones are persisted to JSON.
Vehicles are maintained in memory and support:
- Destination assignment
- Route storage
- Simulated movement progress
- Vehicle status tracking
"""

import json
import logging
from pathlib import Path
from threading import Lock
import math

logger = logging.getLogger("floodiq.state")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
FLOOD_ZONES_PATH = DATA_DIR / "flood_zones.json"

_lock = Lock()

DEPTH_IMPASSABLE_CM = 60

DEFAULT_ZONES = {
    "KRM_01": {
        "zone_id": "KRM_01",
        "label": "Koramangala 5th Block",
        "center_lat": 12.935,
        "center_lng": 77.614,
        "radius_m": 600,
        "depth_cm": 0,
    },
    "KRM_02": {
        "zone_id": "KRM_02",
        "label": "Koramangala 80ft Road",
        "center_lat": 12.940,
        "center_lng": 77.625,
        "radius_m": 450,
        "depth_cm": 0,
    },
    "BTM_01": {
        "zone_id": "BTM_01",
        "label": "BTM Layout",
        "center_lat": 12.916,
        "center_lng": 77.610,
        "radius_m": 500,
        "depth_cm": 0,
    },
    "HSR_01": {
        "zone_id": "HSR_01",
        "label": "HSR Layout",
        "center_lat": 12.912,
        "center_lng": 77.638,
        "radius_m": 500,
        "depth_cm": 0,
    },
    "IND_01": {
        "zone_id": "IND_01",
        "label": "Indiranagar 100ft Road",
        "center_lat": 12.971,
        "center_lng": 77.640,
        "radius_m": 450,
        "depth_cm": 0,
    },
}


def _polygon_for_zone(zone: dict, n_points: int = 16) -> list[list[float]]:
    """Approximate a circular flood zone as a polygon."""

    lat0 = zone["center_lat"]
    lon0 = zone["center_lng"]
    radius = zone["radius_m"]

    points = []

    for i in range(n_points):
        theta = 2 * math.pi * i / n_points

        dlat = (radius * math.cos(theta)) / 111_320
        dlon = (
            radius * math.sin(theta)
        ) / (111_320 * math.cos(math.radians(lat0)))

        points.append([lat0 + dlat, lon0 + dlon])

    return points


class AppState:

    def __init__(self):
        self.flood_zones: dict[str, dict] = {}
        self.vehicles: dict[str, dict] = {}

        self._load_zones()

    # --------------------------------------------------
    # FLOOD ZONE MANAGEMENT
    # --------------------------------------------------

    def _load_zones(self):

        if FLOOD_ZONES_PATH.exists():

            try:
                with open(FLOOD_ZONES_PATH) as f:
                    self.flood_zones = json.load(f)

                logger.info(
                    "Loaded %d flood zones from disk",
                    len(self.flood_zones),
                )

                return

            except Exception as e:
                logger.warning(
                    "Failed to load flood_zones.json (%s); using defaults",
                    e,
                )

        self.flood_zones = {
            k: dict(v) for k, v in DEFAULT_ZONES.items()
        }

        self._save_zones()

    def _save_zones(self):

        DATA_DIR.mkdir(parents=True, exist_ok=True)

        with open(FLOOD_ZONES_PATH, "w") as f:
            json.dump(self.flood_zones, f, indent=2)

    def reset_all(self):

        """
        Reset flood zones and remove all vehicles.

        Demo vehicles will be restored by the backend reset
        workflow, which we will improve separately.
        """

        with _lock:

            for zone_id in self.flood_zones:
                self.flood_zones[zone_id]["depth_cm"] = 0

            self._save_zones()

            self.vehicles = {}

        try:
            from ml.predict import clear_all_rainfall_state
            clear_all_rainfall_state()

        except Exception as e:
            logger.warning(
                "Could not clear rainfall state during reset: %s",
                e,
            )

        logger.info(
            "Full state reset: all zones dry, all vehicles cleared"
        )

    def set_flood_depth(self, zone_id: str, depth_cm: float) -> dict:

        if not isinstance(depth_cm, (int, float)) or isinstance(depth_cm, bool):
            raise TypeError("depth_cm must be a number")
        if not math.isfinite(depth_cm):
            raise ValueError("depth_cm must be a finite number")

        depth_cm = max(0.0, min(float(depth_cm), 500.0))

        with _lock:

            if zone_id not in self.flood_zones:

                base = DEFAULT_ZONES.get(
                    zone_id,
                    {
                        "zone_id": zone_id,
                        "label": zone_id,
                        "center_lat": 12.935,
                        "center_lng": 77.61,
                        "radius_m": 400,
                    },
                )

                self.flood_zones[zone_id] = dict(base)

            self.flood_zones[zone_id]["depth_cm"] = depth_cm

            self._save_zones()

            return self.zone_public(zone_id)

    def zone_public(self, zone_id: str) -> dict:

        zone = self.flood_zones[zone_id]

        return {
            "zone_id": zone["zone_id"],
            "label": zone.get("label", zone["zone_id"]),
            "depth_cm": zone["depth_cm"],
            "center_lat": zone["center_lat"],
            "center_lng": zone["center_lng"],
            "radius_m": zone["radius_m"],
            "polygon": _polygon_for_zone(zone),
        }

    def all_zones_public(self) -> list[dict]:

        return [
            self.zone_public(zone_id)
            for zone_id in self.flood_zones
        ]

    def active_zones_raw(self) -> list[dict]:

        return [
            zone
            for zone in self.flood_zones.values()
            if zone.get("depth_cm", 0) > 0
        ]

    # --------------------------------------------------
    # VEHICLE MANAGEMENT
    # --------------------------------------------------

    @staticmethod
    def _validate_coordinates(lat, lng):

        if not isinstance(lat, (int, float)) or isinstance(lat, bool):
            raise TypeError("Latitude must be numeric")

        if not isinstance(lng, (int, float)) or isinstance(lng, bool):
            raise TypeError("Longitude must be numeric")

        if not (math.isfinite(lat) and math.isfinite(lng)):
            raise ValueError("Coordinates must be finite numbers")

        if not (-90 <= lat <= 90):
            raise ValueError("Latitude must be between -90 and 90")

        if not (-180 <= lng <= 180):
            raise ValueError("Longitude must be between -180 and 180")

    @staticmethod
    def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
        r = 6371000.0
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        dphi = phi2 - phi1
        dlambda = math.radians(lng2 - lng1)
        a = (
            math.sin(dphi / 2) ** 2
            + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
        )
        return 2 * r * math.asin(min(1.0, math.sqrt(a)))

    @classmethod
    def _remaining_distance_m(cls, lat: float, lng: float, route: list, index: int) -> float:
        if index >= len(route):
            return 0.0
        distance = cls._haversine_m(lat, lng, route[index][0], route[index][1])
        for i in range(index, len(route) - 1):
            distance += cls._haversine_m(
                route[i][0], route[i][1], route[i + 1][0], route[i + 1][1]
            )
        return distance

    def add_vehicle(
        self,
        vehicle_id: str,
        lat: float,
        lng: float,
        vtype: str,
    ) -> dict:

        self._validate_coordinates(lat, lng)

        with _lock:

            vehicle = {
                "id": vehicle_id,
                "lat": float(lat),
                "lng": float(lng),
                "type": vtype,

                # Destination
                "destination_lat": None,
                "destination_lng": None,
                "destination_label": None,

                # Route
                "route": [],
                "route_index": 0,
                "route_version": 0,

                # Journey information
                "eta_seconds": None,
                "distance_m": None,

                # Vehicle status
                "status": "idle",
            }

            self.vehicles[vehicle_id] = vehicle

            return vehicle.copy()

    def delete_vehicle(self, vehicle_id: str) -> bool:
        with _lock:
            if vehicle_id not in self.vehicles:
                return False
            del self.vehicles[vehicle_id]
            return True

    def set_vehicle_destination(
        self,
        vehicle_id: str,
        destination_lat: float,
        destination_lng: float,
        destination_label: str | None = None,
    ) -> dict | None:

        self._validate_coordinates(
            destination_lat,
            destination_lng,
        )

        with _lock:

            vehicle = self.vehicles.get(vehicle_id)

            if vehicle is None:
                return None

            vehicle.update({
                "destination_lat": destination_lat,
                "destination_lng": destination_lng,
                "destination_label": destination_label,
            })

            return vehicle.copy()

    def update_vehicle_route(
        self,
        vehicle_id: str,
        eta_seconds: float,
        distance_m: float,
        status: str = "en_route",
        route_coords: list | None = None,
        destination_lat: float | None = None,
        destination_lng: float | None = None,
        destination_label: str | None = None,
    ):

        with _lock:

            vehicle = self.vehicles.get(vehicle_id)

            if vehicle is None:
                return None

            vehicle.update({
                "eta_seconds": eta_seconds,
                "distance_m": distance_m,
                "status": status,
            })

            if route_coords is not None:

                vehicle["route"] = [
                    [float(point[0]), float(point[1])]
                    for point in route_coords
                ]

                # Begin movement from the first route point and bump version
                # so any in-flight simulator step knows the route changed.
                vehicle["route_index"] = 0
                vehicle["route_version"] = vehicle.get("route_version", 0) + 1

            if destination_lat is not None:
                vehicle["destination_lat"] = destination_lat

            if destination_lng is not None:
                vehicle["destination_lng"] = destination_lng

            if destination_label is not None:
                vehicle["destination_label"] = destination_label

            return vehicle.copy()

    def update_vehicle_position(
        self,
        vehicle_id: str,
        lat: float,
        lng: float,
        route_index: int | None = None,
    ):

        self._validate_coordinates(lat, lng)

        with _lock:

            vehicle = self.vehicles.get(vehicle_id)

            if vehicle is None:
                return None

            vehicle["lat"] = lat
            vehicle["lng"] = lng

            if route_index is not None:
                vehicle["route_index"] = route_index

            return vehicle.copy()

    def update_vehicle_status(
        self,
        vehicle_id: str,
        status: str,
    ):

        with _lock:

            vehicle = self.vehicles.get(vehicle_id)

            if vehicle is None:
                return None

            vehicle["status"] = status

            return vehicle.copy()

    def step_vehicle_movement(
        self,
        vehicle_id: str,
        movement_m: float,
        speed_mps: float,
    ) -> tuple[str, dict] | None:
        """
        Atomically advance a single en-route vehicle along its current route
        under _lock so concurrent rerouting, blocking, or deletion cannot
        be overwritten by stale simulator state.
        Returns ("arrived" | "moved", vehicle_snapshot) or None if skipped.
        """
        with _lock:
            vehicle = self.vehicles.get(vehicle_id)
            if vehicle is None or vehicle.get("status") != "en_route":
                return None

            route = vehicle.get("route") or []
            if not route:
                return None

            index = vehicle.get("route_index", 0)
            lat = float(vehicle["lat"])
            lng = float(vehicle["lng"])
            remaining_move = max(0.0, float(movement_m))

            if index < len(route):
                while index < len(route):
                    target_lat, target_lng = route[index]
                    segment_distance = self._haversine_m(lat, lng, target_lat, target_lng)

                    if segment_distance <= remaining_move:
                        lat = target_lat
                        lng = target_lng
                        remaining_move -= segment_distance
                        index += 1
                    else:
                        if segment_distance > 0:
                            ratio = remaining_move / segment_distance
                            lat += (target_lat - lat) * ratio
                            lng += (target_lng - lng) * ratio
                        remaining_move = 0.0
                        break

            vehicle["lat"] = lat
            vehicle["lng"] = lng
            vehicle["route_index"] = index

            if index >= len(route):
                vehicle["status"] = "arrived"
                vehicle["eta_seconds"] = 0.0
                vehicle["distance_m"] = 0.0
                return ("arrived", vehicle.copy())

            remaining_distance = self._remaining_distance_m(lat, lng, route, index)
            vehicle["distance_m"] = remaining_distance
            vehicle["eta_seconds"] = remaining_distance / speed_mps
            return ("moved", vehicle.copy())

    def get_vehicle(self, vehicle_id: str) -> dict | None:

        with _lock:

            vehicle = self.vehicles.get(vehicle_id)

            return vehicle.copy() if vehicle else None

    def all_vehicles(self) -> list[dict]:

        with _lock:

            return [
                vehicle.copy()
                for vehicle in self.vehicles.values()
            ]


# Module-level singleton shared across routers.
state = AppState()