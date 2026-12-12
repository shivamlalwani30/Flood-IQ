import math
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from core.graph_engine import get_graph
from core.flood_weights import apply_flood_weights
from core.routing_engine import compute_vehicle_route, NoPassableRouteError

from core.state import state
from core.websocket_manager import manager

router = APIRouter(tags=["vehicles"])


class VehicleCreate(BaseModel):
    id: str = Field(min_length=1)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    type: str = Field(default="ambulance", min_length=1)


class VehicleDestination(BaseModel):
    destination_lat: float = Field(ge=-90, le=90)
    destination_lng: float = Field(ge=-180, le=180)
    destination_label: str | None = None


@router.get("/vehicles")
def list_vehicles():
    return {"vehicles": state.all_vehicles()}


@router.post("/vehicles", status_code=201)
async def create_vehicle(v: VehicleCreate):
    vid = v.id.strip()
    vtype = v.type.strip()
    if not vid:
        raise HTTPException(status_code=400, detail="Vehicle id must not be empty")
    if not vtype:
        raise HTTPException(status_code=400, detail="Vehicle type must not be empty")
    if state.get_vehicle(vid) is not None:
        raise HTTPException(status_code=409, detail=f"Vehicle '{vid}' already exists")

    try:
        vehicle = state.add_vehicle(vid, v.lat, v.lng, vtype)

        # Notify all connected dashboards.
        await manager.broadcast("vehicle_added", vehicle)

        return vehicle

    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/vehicles/{vehicle_id}")
def get_vehicle(vehicle_id: str):
    vehicle = state.get_vehicle(vehicle_id)

    if vehicle is None:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    return vehicle


@router.put("/vehicles/{vehicle_id}/destination")
async def assign_destination(
    vehicle_id: str,
    destination: VehicleDestination
):
    try:
        # Step 1: Assign destination
        vehicle = state.set_vehicle_destination(
            vehicle_id=vehicle_id,
            destination_lat=destination.destination_lat,
            destination_lng=destination.destination_lng,
            destination_label=destination.destination_label,
        )

    except (TypeError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e))

    if vehicle is None:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    # Step 2: Get road graph and apply current flood conditions
    G = get_graph()
    apply_flood_weights(
        G,
        state.active_zones_raw(),
        weight_attr="length"
    )

    # Step 3 & 4: Calculate flood-aware route from exact GPS position to destination
    try:
        clean_path, distance_m, eta_seconds = compute_vehicle_route(
            G,
            vehicle["lat"],
            vehicle["lng"],
            destination.destination_lat,
            destination.destination_lng,
        )

    except NoPassableRouteError:
        updated_blocked = state.update_vehicle_route(
            vehicle_id=vehicle_id,
            eta_seconds=None,
            distance_m=None,
            status="blocked",
            route_coords=[],
        )

        await manager.broadcast("vehicle_updated", updated_blocked)
        await manager.broadcast("alert", {
            "severity": "HIGH",
            "message": f"{vehicle_id} has no passable route under current flood conditions.",
            "zones_affected": [],
        })

        raise HTTPException(
            status_code=409,
            detail="No passable route exists under current flood conditions."
        )

    if len(clean_path) <= 1 and distance_m < 1.0:
        updated_vehicle = state.update_vehicle_route(
            vehicle_id=vehicle_id,
            eta_seconds=0.0,
            distance_m=0.0,
            status="arrived",
            route_coords=clean_path,
            destination_lat=destination.destination_lat,
            destination_lng=destination.destination_lng,
            destination_label=destination.destination_label,
        )
        await manager.broadcast("vehicle_updated", updated_vehicle)
        await manager.broadcast("vehicle_arrived", {
            "vehicle_id": vehicle_id,
            "lat": updated_vehicle["lat"],
            "lng": updated_vehicle["lng"],
        })
        return {
            "message": "Vehicle is already at the destination",
            "vehicle": updated_vehicle,
            "route": {
                "path_coords": clean_path,
                "distance_m": 0.0,
                "eta_seconds": 0.0,
            },
        }

    # Step 5: Save route in backend state
    updated_vehicle = state.update_vehicle_route(
        vehicle_id=vehicle_id,
        eta_seconds=eta_seconds,
        distance_m=distance_m,
        status="en_route",
        route_coords=clean_path,
        destination_lat=destination.destination_lat,
        destination_lng=destination.destination_lng,
        destination_label=destination.destination_label,
    )

    # Step 6: Broadcast updated vehicle and route
    await manager.broadcast("vehicle_updated", updated_vehicle)

    await manager.broadcast("vehicle_rerouted", {
        "vehicle_id": vehicle_id,
        "new_path": clean_path,
        "new_eta": eta_seconds,
        "new_distance": distance_m,
        "status": "en_route",
    })

    return {
        "message": "Destination assigned and route calculated successfully",
        "vehicle": updated_vehicle,
        "route": {
            "path_coords": clean_path,
            "distance_m": distance_m,
            "eta_seconds": eta_seconds,
        }
    }


@router.delete("/vehicles/{vehicle_id}")
async def delete_vehicle(vehicle_id: str):

    deleted = state.delete_vehicle(vehicle_id)

    if not deleted:
        raise HTTPException(status_code=404, detail="Vehicle not found")

    # Notify dashboards to remove the deleted vehicle.
    await manager.broadcast(
        "vehicle_deleted",
        {"vehicle_id": vehicle_id}
    )

    return {"deleted": vehicle_id}