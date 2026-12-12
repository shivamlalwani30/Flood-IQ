import asyncio
import logging
import math
import time

from core.state import state
from core.websocket_manager import manager

logger = logging.getLogger("floodiq.movement")

# Simulation settings
UPDATE_INTERVAL = 1.0
VEHICLE_SPEED_MPS = 8.33  # Approximately 30 km/h


def calculate_distance(lat1, lng1, lat2, lng2):
    """Calculate distance between two GPS coordinates in metres."""

    R = 6371000

    lat1 = math.radians(lat1)
    lat2 = math.radians(lat2)

    dlat = lat2 - lat1
    dlng = math.radians(lng2 - lng1)

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(dlng / 2) ** 2
    )

    return 2 * R * math.asin(math.sqrt(a))


def calculate_remaining_distance(lat, lng, route, index):
    """
    Calculate remaining distance from current position
    to the next waypoint and all subsequent waypoints.
    
    route_index represents the next waypoint to reach.
    """

    if index >= len(route):
        return 0.0

    distance = calculate_distance(
        lat,
        lng,
        route[index][0],
        route[index][1]
    )

    for i in range(index, len(route) - 1):
        distance += calculate_distance(
            route[i][0],
            route[i][1],
            route[i + 1][0],
            route[i + 1][1]
        )

    return distance


async def move_vehicle(vehicle, elapsed_seconds):
    vehicle_id = vehicle["id"]
    movement = VEHICLE_SPEED_MPS * max(0.0, float(elapsed_seconds))

    outcome = state.step_vehicle_movement(
        vehicle_id=vehicle_id,
        movement_m=movement,
        speed_mps=VEHICLE_SPEED_MPS,
    )
    if outcome is None:
        return

    event_kind, updated = outcome

    if event_kind == "arrived":
        await manager.broadcast(
            "vehicle_arrived",
            {
                "vehicle_id": vehicle_id,
                "lat": updated["lat"],
                "lng": updated["lng"],
            },
        )
        logger.info("Vehicle %s has arrived.", vehicle_id)
        return

    # Broadcast updated GPS position to connected clients.
    await manager.broadcast(
        "vehicle_position",
        {
            "vehicle_id": vehicle_id,
            "lat": updated["lat"],
            "lng": updated["lng"],
            "route_index": updated["route_index"],
            "eta_seconds": updated["eta_seconds"],
            "distance_m": updated["distance_m"],
            "status": updated["status"],
        },
    )


async def run_movement_simulator():

    logger.info("Vehicle movement simulator started.")

    last_update = time.monotonic()

    while True:

        await asyncio.sleep(UPDATE_INTERVAL)

        current_time = time.monotonic()

        elapsed = min(max(current_time - last_update, 0.0), 5.0)
        last_update = current_time

        vehicle_ids = [v["id"] for v in state.all_vehicles()]
        for vid in vehicle_ids:
            vehicle = state.get_vehicle(vid)
            if not vehicle or vehicle.get("status") != "en_route":
                continue

            try:
                await move_vehicle(vehicle, elapsed)

            except Exception:
                logger.exception(
                    "Movement failed for vehicle %s",
                    vid,
                )