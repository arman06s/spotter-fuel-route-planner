"""Glue: places in, route + cheapest fuel plan out."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache

from .geo import LatLng, resample
from .geocoding import Place, geocode
from . import hos
from .optimizer import Candidate, InfeasibleRoute, plan_fuel_stops_with_stop_cost
from .routing import Route, get_routing_client
from .stations import StationOnRoute, get_station_index

MAX_GEOMETRY_POINTS = 4000
MAX_CORRIDOR_STATIONS = 800
# EPA: burning one gallon of diesel emits about 10.18 kg of CO2.
CO2_KG_PER_GALLON_DIESEL = 10.18
# FMCSA property-carrying hours of service (simplified): 11 hours driving per
# duty period, a 30-minute break after 8 hours driving, 10 hours off between periods.
HOS_DRIVING_LIMIT_H = 11.0
HOS_BREAK_AFTER_H = 8.0
HOS_BREAK_H = 0.5
HOS_RESET_H = 10.0
REST_STOP_MAX_OFFSET_MILES = 3.0


@dataclass(frozen=True)
class PlanOptions:
    corridor_miles: float
    reserve_miles: float
    max_range_miles: float
    mpg: float
    stop_cost: float = 0.0
    start_fuel_pct: float = 100.0

    @classmethod
    def defaults(cls) -> "PlanOptions":
        cfg = settings.FUEL_ROUTE
        return cls(cfg["CORRIDOR_MILES"], cfg["RESERVE_MILES"], cfg["MAX_RANGE_MILES"], cfg["MPG"],
                   cfg["STOP_COST_USD"], cfg["START_FUEL_PCT"])


def _route_cache_key(a: LatLng, b: LatLng, via: tuple[LatLng, ...] = ()) -> str:
    key = "route:v1:%.4f,%.4f:%.4f,%.4f" % (a[0], a[1], b[0], b[1])
    return key + "".join(":%.4f,%.4f" % p for p in via)


def get_route(start: Place, finish: Place, external_calls: list[str],
              via: tuple[Place, ...] = ()) -> tuple[Route, bool]:
    vias = tuple(p.point for p in via)
    key = _route_cache_key(start.point, finish.point, vias)
    route = cache.get(key)
    if route is not None:
        return route, True
    external_calls.append("osrm")
    client = get_routing_client()
    route = client.route(start.point, finish.point, vias) if vias else client.route(start.point, finish.point)
    cache.set(key, route, settings.FUEL_ROUTE["ROUTE_CACHE_SECONDS"])
    return route, False


def _simplify(points: list[LatLng], tolerance: float) -> list[LatLng]:
    """Douglas-Peucker: drop vertices that lie within `tolerance` degrees of the
    line through their neighbours. Keeps bends, drops points on straights."""
    n = len(points)
    if n < 3:
        return list(points)
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    tol2 = tolerance * tolerance
    while stack:
        a, b = stack.pop()
        (y1, x1), (y2, x2) = points[a], points[b]
        dx, dy = x2 - x1, y2 - y1
        seg2 = dx * dx + dy * dy
        worst, worst_d = -1, tol2
        for i in range(a + 1, b):
            y, x = points[i]
            if seg2:
                t = max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / seg2))
                ex, ey = x - (x1 + t * dx), y - (y1 + t * dy)
            else:
                ex, ey = x - x1, y - y1
            d = ex * ex + ey * ey
            if d > worst_d:
                worst, worst_d = i, d
        if worst >= 0:
            keep[worst] = True
            stack += [(a, worst), (worst, b)]
    return [p for p, k in zip(points, keep) if k]


def _thin(points: list[LatLng], limit: int) -> list[LatLng]:
    """Fewest vertices that still follow the road at street zoom. Starts at
    about 5 m of tolerance and loosens only if the line is still over `limit`."""
    if len(points) <= limit:
        return points
    tolerance = 0.00005
    out = _simplify(points, tolerance)
    while len(out) > limit:
        tolerance *= 2
        out = _simplify(points, tolerance)
    return out


def hours_of_service(driving_hours: float) -> dict:
    """Rough FMCSA hours-of-service estimate for one driver (no sleeper split, no 70-hour cap)."""
    periods = max(1, math.ceil(driving_hours / HOS_DRIVING_LIMIT_H - 1e-9))
    resets = periods - 1
    breaks = 0
    remaining = driving_hours
    for _ in range(periods):
        leg = min(remaining, HOS_DRIVING_LIMIT_H)
        breaks += 1 if leg > HOS_BREAK_AFTER_H else 0
        remaining -= leg
    return {
        "driving_hours": round(driving_hours, 2),
        "duty_periods": periods,
        "ten_hour_resets": resets,
        "thirty_minute_breaks": breaks,
        "estimated_trip_hours": round(driving_hours + breaks * HOS_BREAK_H + resets * HOS_RESET_H, 2),
        "rule": "FMCSA 11-hour driving limit, 30-minute break after 8 hours, 10 hours off duty",
    }


def plan_trip(
    start_query: "str | Place", finish_query: "str | Place", options: PlanOptions | None = None,
    include_corridor: bool = False, via: "list[str | Place] | tuple" = (),
) -> dict:
    """Plan fuel and rest stops from start to finish, through any `via` points in
    order (each a place query, or an already resolved Place)."""
    opts = options or PlanOptions.defaults()
    t0 = time.perf_counter()
    external_calls: list[str] = []

    def resolve(q):
        return q if isinstance(q, Place) else geocode(q, external_calls)

    start = resolve(start_query)
    finish = resolve(finish_query)
    stops_via = tuple(resolve(q) for q in via)
    route, cached = get_route(start, finish, external_calls, stops_via)

    samples, sample_miles = resample(route.points, step_miles=1.0)
    # Scale sampled miles to the router's road distance so mile markers line up
    # with what a driver sees (the polyline length differs by a fraction).
    poly_len = sample_miles[-1] if sample_miles else 0.0
    scale = route.distance_miles / poly_len if poly_len > 0 else 1.0
    sample_miles = [m * scale for m in sample_miles]

    nearby = get_station_index().near_route(samples, sample_miles, opts.corridor_miles)
    truck_stops = [hos.Spot(s.mile, s) for s in nearby if s.offset_miles <= REST_STOP_MAX_OFFSET_MILES]

    # The truck leaves with start_fuel_pct of a tank (full by default). The price
    # list is thin in some states (8 stations in all of California), so when a
    # partly filled truck can't reach a listed station, assume it leaves with
    # enough to reach the first one and keep the reserve, up to a full tank.
    asked = opts.max_range_miles * opts.start_fuel_pct / 100
    start_fuel = asked
    first_mile = min((s.mile for s in nearby), default=None)
    trip_need = route.distance_miles + opts.reserve_miles
    if start_fuel < trip_need and (first_mile is None or first_mile > start_fuel):
        need = route.distance_miles if first_mile is None else first_mile
        start_fuel = max(start_fuel, min(opts.max_range_miles, need + opts.reserve_miles))
    notes = []
    if start_fuel > asked + 1e-9:
        notes.append(
            f"No station in the price list within {asked:.0f} miles of the start, so the plan assumes the "
            f"truck leaves with fuel for {start_fuel:.0f} miles ({start_fuel / opts.mpg:.0f} gal) "
            f"instead of {asked:.0f}."
        )

    def fuel_plan(free_at: frozenset = frozenset()):
        return plan_fuel_stops_with_stop_cost(
            [Candidate(mile=s.mile, price=s.station.price, ref=s,
                       stop_cost=0.0 if s.station.opis_id in free_at else None) for s in nearby],
            route_miles=route.distance_miles,
            max_range_miles=opts.max_range_miles,
            mpg=opts.mpg,
            reserve_miles=opts.reserve_miles,
            stop_cost=opts.stop_cost,
            start_fuel_miles=start_fuel,
        )

    def rests_for(p):
        return hos.plan_rest_stops(
            route.distance_miles, route.duration_hours,
            [hos.Spot(x.mile, x.ref) for x in p.purchases], truck_stops,
        )

    # Pass 1 plans fuel alone. The driver must stop for breaks and resets anyway,
    # so pass 2 makes fuelling free at those stops and lets the optimizer move fuel
    # there when that beats a separate stop; the rest stops are then placed again.
    plan = fuel_plan()
    rests = rests_for(plan)
    rest_station_ids = frozenset(r.ref.station.opis_id for r in rests if r.ref and not r.at_fuel_stop)
    if rest_station_ids:
        plan = fuel_plan(rest_station_ids)
        rests = rests_for(plan)

    fuel_eta, rest_eta, trip_hours = hos.timeline(
        route.duration_hours, route.distance_miles, [p.mile for p in plan.purchases], rests
    )
    mph = route.distance_miles / route.duration_hours if route.duration_hours > 0 else None
    stop_no_at_mile = {round(p.mile, 6): n for n, p in enumerate(plan.purchases, start=1)}

    stops = []
    for n, p in enumerate(plan.purchases, start=1):
        sor: StationOnRoute = p.ref
        stops.append({
            "stop": n,
            **sor.station.as_dict(),
            "mile_marker": round(p.mile, 1),
            "miles_off_route": round(sor.offset_miles, 1),
            "fuel_on_arrival_gallons": round(p.fuel_on_arrival_gallons, 2),
            "gallons": round(p.gallons, 2),
            "cost": round(p.cost, 2),
            "arrival_after_hours": round(fuel_eta[n - 1], 2),
        })

    rest_stops = []
    for r, eta in zip(rests, rest_eta):
        sor = r.ref
        rest_stops.append({
            "type": "ten_hour_reset" if r.kind == "reset" else "thirty_minute_break",
            "duration_hours": hos.RESET_H if r.kind == "reset" else hos.BREAK_H,
            "mile_marker": round(r.mile, 1),
            "driving_hours_before": round(r.mile / mph, 2) if mph else None,
            "arrival_after_hours": round(eta, 2),
            "combined_with_fuel_stop": stop_no_at_mile.get(round(r.mile, 6)) if r.at_fuel_stop else None,
            "station": {**sor.station.as_dict(), "miles_off_route": round(sor.offset_miles, 1)} if sor else None,
        })

    total_gallons = plan.total_gallons
    total_cost = plan.total_cost
    geometry = _thin(route.points, MAX_GEOMETRY_POINTS)
    line = [[round(lng, 5), round(lat, 5)] for lat, lng in geometry]

    features = [
        {"type": "Feature", "geometry": {"type": "LineString", "coordinates": line},
         "properties": {"kind": "route", "distance_miles": round(route.distance_miles, 1)}},
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [start.lng, start.lat]},
         "properties": {"kind": "start", "label": start.label}},
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [finish.lng, finish.lat]},
         "properties": {"kind": "finish", "label": finish.label}},
    ] + [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [v.lng, v.lat]},
         "properties": {"kind": "via", "order": i, "label": v.label}}
        for i, v in enumerate(stops_via, 1)
    ] + [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [s["lng"], s["lat"]]},
         "properties": {"kind": "fuel_stop", **{k: v for k, v in s.items() if k not in ("lat", "lng")}}}
        for s in stops
    ] + [
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [r["station"]["lng"], r["station"]["lat"]]},
         "properties": {"kind": "rest_stop", "type": r["type"], "mile_marker": r["mile_marker"],
                        "combined_with_fuel_stop": r["combined_with_fuel_stop"], "name": r["station"]["name"]}}
        for r in rest_stops if r["station"]
    ]

    corridor_avg = sum(s.station.price for s in nearby) / len(nearby) if nearby else None
    savings = round(total_gallons * corridor_avg - total_cost, 2) if corridor_avg else None

    result = {
        "start": start.as_dict(),
        "finish": finish.as_dict(),
        "via": [v.as_dict() for v in stops_via],
        "route": {
            "distance_miles": round(route.distance_miles, 1),
            "duration_hours": round(route.duration_hours, 2),
            "provider": route.provider,
            "leg_miles": [round(m, 1) for m in getattr(route, "leg_miles", ())],
            "geometry": {"type": "LineString", "coordinates": line},
        },
        "fuel_stops": stops,
        "summary": {
            "total_distance_miles": round(route.distance_miles, 1),
            "total_gallons": round(total_gallons, 2),
            "total_fuel_cost": round(total_cost, 2),
            "number_of_stops": len(stops),
            "average_price_per_gallon": round(total_cost / total_gallons, 3) if total_gallons else None,
            "mpg": opts.mpg,
            "max_range_miles": opts.max_range_miles,
            "reserve_miles": opts.reserve_miles,
            "start_fuel_miles": round(start_fuel, 1),
            "starting_fuel_gallons": round(start_fuel / opts.mpg, 2),
            "fuel_burned_gallons": round(route.distance_miles / opts.mpg, 2),
            "arrival_fuel_gallons": round((start_fuel - route.distance_miles) / opts.mpg + total_gallons, 2),
            "fuel_cost_per_mile": round(total_cost / route.distance_miles, 3) if route.distance_miles else None,
            "stop_cost_usd": opts.stop_cost,
            "stations_considered": len(nearby),
            "corridor_average_price_per_gallon": round(corridor_avg, 3) if corridor_avg else None,
            "savings_vs_corridor_average": savings,
            "estimated_co2_kg": round(route.distance_miles / opts.mpg * CO2_KG_PER_GALLON_DIESEL, 1),
        },
        "notes": notes,
        "rest_stops": rest_stops,
        "hours_of_service": {
            **hours_of_service(route.duration_hours),
            "duty_periods": 1 + sum(r.kind == "reset" for r in rests),
            "ten_hour_resets": sum(r.kind == "reset" for r in rests),
            "thirty_minute_breaks": sum(r.kind == "break" for r in rests),
            "breaks_combined_with_fuel": sum(r.at_fuel_stop for r in rests),
            "estimated_trip_hours": round(trip_hours, 2),
            "rule": "FMCSA: 11 h driving per duty period, 30-min break by 8 h of driving, 10 h off between "
                    "periods; fuel stops add 15 min. Not modelled: 14-h window, 70-h week, sleeper split.",
        },
        "map": {"type": "FeatureCollection", "features": features},
        "meta": {
            "external_api_calls": len(external_calls),
            "external_apis": external_calls,
            "route_from_cache": cached,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        },
    }
    if include_corridor:
        # Every station the optimizer could choose from, for the price layer on the map.
        chosen = {p.ref.station.opis_id for p in plan.purchases}
        pool = sorted(nearby, key=lambda s: s.mile)
        if len(pool) > MAX_CORRIDOR_STATIONS:
            step = len(pool) / MAX_CORRIDOR_STATIONS
            pool = [pool[int(i * step)] for i in range(MAX_CORRIDOR_STATIONS)]
        result["corridor_stations"] = [
            {"name": s.station.name, "city": s.station.city, "state": s.station.state,
             "price_per_gallon": round(s.station.price, 3), "lat": s.station.lat, "lng": s.station.lng,
             "mile_marker": round(s.mile, 1), "chosen": s.station.opis_id in chosen}
            for s in pool
        ]
    return result


__all__ = ["PlanOptions", "plan_trip", "InfeasibleRoute"]
