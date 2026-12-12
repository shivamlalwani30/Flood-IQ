"""
core/routing_engine.py

The actual flood-aware pathfinding computation: given a graph (already
weighted by core/flood_weights.py) and an origin/destination node, returns
the path coordinates, distance, and flood-adjusted travel time.

This lives in core/ rather than routers/ specifically so it has no FastAPI
dependency — it's pure graph logic, used identically by:
  - routers/routing.py's POST /route REST endpoint
  - main.py's WebSocket handler (trigger_flood auto-reroute, request_route)

Originally this logic was duplicated in both places, and the WebSocket
copy had two real bugs: it ignored the flood-weight multiplier when
computing ETA (so the broadcast ETA didn't reflect flood slowdowns at
all), and it only caught nx.NetworkXNoPath, missing the case where a path
exists topologically but its total flood-weighted cost is infinite
(every connecting road crosses an impassable zone). Both bugs are fixed
here, once, for both callers.
"""

import math
import networkx as nx

from core.graph_engine import nearest_node


class NoPassableRouteError(Exception):
    """
    Raised when no finite-cost route exists between two nodes — either
    because the graph is topologically disconnected (nx.NetworkXNoPath),
    or because every connecting path crosses an impassable (>60cm) flood
    zone, giving every candidate path an infinite flood_weight cost.
    """
    pass


def compute_flood_aware_path(G, origin_node, dest_node):
    """
    Compute the flood-aware shortest path between two graph nodes.

    Returns (path_coords, distance_m, travel_seconds).
    Raises NoPassableRouteError if no usable route exists.
    """
    try:
        node_path = nx.shortest_path(G, origin_node, dest_node, weight="flood_weight")
    except nx.NetworkXNoPath:
        raise NoPassableRouteError("No topological path exists between these points.")

    path_cost = nx.path_weight(G, node_path, weight="flood_weight")
    if path_cost == float("inf"):
        # The graph IS connected — nx.shortest_path found *a* path — but
        # every edge on every possible route between these two points
        # crosses an impassable flood zone, so the cheapest available
        # path still costs infinity. NetworkXNoPath is not raised in this
        # case because the graph is genuinely connected; we have to check
        # the resulting path's cost explicitly to catch this scenario.
        raise NoPassableRouteError(
            "A path exists topologically, but every connecting road crosses an impassable flood zone."
        )

    path_coords = [[G.nodes[n]["y"], G.nodes[n]["x"]] for n in node_path]

    distance_m = 0.0
    travel_seconds = 0.0
    for u, v in zip(node_path[:-1], node_path[1:]):
        # A MultiDiGraph can have multiple parallel edges between the same
        # two nodes; pick the one Dijkstra actually used (lowest flood_weight).
        edge_data = min(G.get_edge_data(u, v).values(), key=lambda d: d.get("flood_weight", d.get("length", 1)))
        distance_m += edge_data.get("length", 0)

        base_length = edge_data.get("length", 1)
        base_travel_time = edge_data.get("travel_time", base_length / (30 * 1000 / 3600))
        travel_seconds += base_travel_time

        # Apply the same flood slowdown multiplier to travel time that was
        # used for routing cost, so a "slow" (2x/5x weight) edge correctly
        # adds real minutes to the ETA, not just to the abstract routing score.
        flood_weight = edge_data.get("flood_weight", base_length)
        if base_length > 0 and flood_weight != float("inf"):
            multiplier = flood_weight / base_length
            if multiplier > 1:
                travel_seconds += base_travel_time * (multiplier - 1)

    return path_coords, distance_m, travel_seconds


def haversine_distance_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two GPS coordinates in meters."""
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


def _dedupe_path(points: list[list[float]], min_sep_m: float = 0.5) -> list[list[float]]:
    """Remove consecutive duplicate or near-identical coordinates."""
    cleaned: list[list[float]] = []
    for pt in points:
        coord = [float(pt[0]), float(pt[1])]
        if not cleaned:
            cleaned.append(coord)
        elif haversine_distance_m(cleaned[-1][0], cleaned[-1][1], coord[0], coord[1]) > min_sep_m:
            cleaned.append(coord)
    return cleaned


def compute_vehicle_route(
    G,
    origin_lat: float,
    origin_lng: float,
    dest_lat: float,
    dest_lng: float,
    speed_mps: float = 8.33,
) -> tuple[list[list[float]], float, float]:
    """
    Compute a flood-aware vehicle route from exact GPS coordinates to an exact
    destination, returning (clean_path, distance_m, eta_seconds).

    Prevents backtracking to a just-passed origin node when rerouted mid-segment,
    includes connector distances/ETAs between exact coordinates and snapped road
    nodes, and deduplicates consecutive points.
    """
    origin_node = nearest_node(G, origin_lat, origin_lng)
    dest_node = nearest_node(G, dest_lat, dest_lng)

    try:
        node_path = nx.shortest_path(G, origin_node, dest_node, weight="flood_weight")
    except nx.NetworkXNoPath:
        raise NoPassableRouteError("No topological path exists between these points.")

    path_cost = nx.path_weight(G, node_path, weight="flood_weight")
    if path_cost == float("inf"):
        raise NoPassableRouteError(
            "A path exists topologically, but every connecting road crosses an impassable flood zone."
        )

    # Even if origin_node == dest_node, check if that node is trapped inside an
    # impassable zone when the destination is meaningfully far away.
    if origin_node == dest_node and haversine_distance_m(origin_lat, origin_lng, dest_lat, dest_lng) > 50.0:
        out_edges = G.out_edges(origin_node, data=True)
        if out_edges and all(d.get("flood_weight", 0) == float("inf") for _, _, d in out_edges):
            raise NoPassableRouteError(
                "Origin road node is completely surrounded by an impassable flood zone."
            )

    path_coords = [[float(G.nodes[n]["y"]), float(G.nodes[n]["x"])] for n in node_path]

    distance_m = 0.0
    travel_seconds = 0.0
    first_edge_multiplier = 1.0
    first_edge_len = 0.0
    first_edge_time = 0.0

    for idx, (u, v) in enumerate(zip(node_path[:-1], node_path[1:])):
        edge_data = min(
            G.get_edge_data(u, v).values(),
            key=lambda d: d.get("flood_weight", d.get("length", 1)),
        )
        base_length = float(edge_data.get("length", 0))
        base_travel_time = float(
            edge_data.get("travel_time", base_length / (30 * 1000 / 3600))
        )
        flood_weight = edge_data.get("flood_weight", base_length)

        multiplier = 1.0
        if base_length > 0 and flood_weight != float("inf"):
            multiplier = max(1.0, float(flood_weight) / base_length)

        edge_time = base_travel_time * multiplier
        distance_m += base_length
        travel_seconds += edge_time

        if idx == 0:
            first_edge_multiplier = multiplier
            first_edge_len = base_length
            first_edge_time = edge_time

    # Avoid backtracking to C0 if the vehicle is already moving along segment C0 -> C1.
    if len(path_coords) >= 2:
        c0 = path_coords[0]
        c1 = path_coords[1]
        cos_lat = math.cos(math.radians(c0[0]))
        ux = (c1[1] - c0[1]) * 111_320 * cos_lat
        uy = (c1[0] - c0[0]) * 111_320
        px = (origin_lng - c0[1]) * 111_320 * cos_lat
        py = (origin_lat - c0[0]) * 111_320
        seg_len_sq = ux * ux + uy * uy
        if seg_len_sq > 1.0:
            t = (px * ux + py * uy) / seg_len_sq
            if 0.0 < t < 1.0:
                perp_sq = (px - t * ux) ** 2 + (py - t * uy) ** 2
                if perp_sq < 50.0 ** 2:
                    path_coords = path_coords[1:]
                    distance_m = max(0.0, distance_m - first_edge_len)
                    travel_seconds = max(0.0, travel_seconds - first_edge_time)
                else:
                    first_edge_multiplier = 1.0
            else:
                first_edge_multiplier = 1.0
    else:
        first_edge_multiplier = 1.0

    origin_pt = [float(origin_lat), float(origin_lng)]
    dest_pt = [float(dest_lat), float(dest_lng)]

    if path_coords:
        start_conn_m = haversine_distance_m(origin_pt[0], origin_pt[1], path_coords[0][0], path_coords[0][1])
        if start_conn_m > 0.5:
            distance_m += start_conn_m
            travel_seconds += (start_conn_m / speed_mps) * first_edge_multiplier

        end_conn_m = haversine_distance_m(path_coords[-1][0], path_coords[-1][1], dest_pt[0], dest_pt[1])
        if end_conn_m > 0.5:
            distance_m += end_conn_m
            travel_seconds += end_conn_m / speed_mps

    raw_display = [origin_pt, *path_coords, dest_pt]
    clean_path = _dedupe_path(raw_display, min_sep_m=0.5)
    # Ensure exact destination is preserved as final coordinate when separated from origin
    if (
        len(clean_path) >= 1
        and haversine_distance_m(clean_path[0][0], clean_path[0][1], dest_pt[0], dest_pt[1]) > 0.5
        and haversine_distance_m(clean_path[-1][0], clean_path[-1][1], dest_pt[0], dest_pt[1]) > 0.05
    ):
        if len(clean_path) >= 2 and haversine_distance_m(clean_path[-1][0], clean_path[-1][1], dest_pt[0], dest_pt[1]) <= 0.5:
            clean_path[-1] = dest_pt
        else:
            clean_path.append(dest_pt)

    return clean_path, distance_m, travel_seconds


def trace_edge_weight_changes(G, origin_node, dest_node, max_entries: int = 8) -> list[dict]:
    """
    Re-walks the same flood-aware shortest path and returns a trace of
    which edges had a flood-modified weight, for display in a "what did
    the algorithm actually do" diff panel. Kept as a separate function
    (rather than folding into compute_flood_aware_path's return value) so
    the two existing callers of that function — main.py's vehicle
    auto-reroute and request_route handlers — are completely unaffected;
    only routers/routing.py's REST endpoint, which needs this extra detail
    for the diff panel, calls this.

    Capped at max_entries since a long route could have dozens of
    flood-affected edges; the panel only needs enough to make the point.
    """
    try:
        node_path = nx.shortest_path(G, origin_node, dest_node, weight="flood_weight")
    except nx.NetworkXNoPath:
        return []

    changes = []
    for u, v in zip(node_path[:-1], node_path[1:]):
        edge_data = min(G.get_edge_data(u, v).values(), key=lambda d: d.get("flood_weight", d.get("length", 1)))
        base_length = edge_data.get("length", 1)
        flood_weight = edge_data.get("flood_weight", base_length)
        if flood_weight != base_length and base_length > 0:
            multiplier = "∞ (impassable)" if flood_weight == float("inf") else f"{flood_weight / base_length:.1f}×"
            changes.append({
                "from_node": u,
                "to_node": v,
                "base_length_m": round(base_length, 1),
                "flood_weight": None if flood_weight == float("inf") else round(flood_weight, 1),
                "multiplier": multiplier,
            })
            if len(changes) >= max_entries:
                break

    return changes
