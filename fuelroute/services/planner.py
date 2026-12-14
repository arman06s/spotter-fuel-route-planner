"""Glue: places in, route + cheapest fuel plan out."""
from __future__ import annotations

import time
from dataclasses import dataclass

from django.conf import settings
from django.core.cache import cache

from .geo import LatLng, resample
from .geocoding import Place, geocode
from .optimizer import Candidate, InfeasibleRoute, plan_fuel_stops_with_stop_cost
from .routing import Route, get_routing_client
from .stations import StationOnRoute, get_station_index

MAX_GEOMETRY_POINTS = 1500


@dataclass(frozen=True)
class PlanOptions:
    corridor_miles: float
    reserve_miles: float
    max_range_miles: float
    mpg: float
    stop_cost: float = 0.0

    @classmethod
    def defaults(cls) -> "PlanOptions":
        cfg = settings.FUEL_ROUTE
        return cls(cfg["CORRIDOR_MILES"], cfg["RESERVE_MILES"], cfg["MAX_RANGE_MILES"], cfg["MPG"], cfg["STOP_COST_USD"])


def _route_cache_key(a: LatLng, b: LatLng) -> str:
    return "route:v1:%.4f,%.4f:%.4f,%.4f" % (a[0], a[1], b[0], b[1])


def get_route(start: Place, finish: Place, external_calls: list[str]) -> tuple[Route, bool]:
    key = _route_cache_key(start.point, finish.point)
    route = cache.get(key)
    if route is not None:
        return route, True
    external_calls.append("osrm")
    route = get_routing_client().route(start.point, finish.point)
    cache.set(key, route, settings.FUEL_ROUTE["ROUTE_CACHE_SECONDS"])
    return route, False


def _thin(points: list[LatLng], limit: int) -> list[LatLng]:
    if len(points) <= limit:
        return points
    step = (len(points) - 1) / (limit - 1)
    return [points[round(i * step)] for i in range(limit)]


def plan_trip(start_query: str, finish_query: str, options: PlanOptions | None = None) -> dict:
    opts = options or PlanOptions.defaults()
    t0 = time.perf_counter()
    external_calls: list[str] = []

    start = geocode(start_query, external_calls)
    finish = geocode(finish_query, external_calls)
    route, cached = get_route(start, finish, external_calls)

    samples, sample_miles = resample(route.points, step_miles=1.0)
    # Scale sampled miles to the router's road distance so mile markers line up
    # with what a driver sees (the polyline length differs by a fraction).
    poly_len = sample_miles[-1] if sample_miles else 0.0
    scale = route.distance_miles / poly_len if poly_len > 0 else 1.0
    sample_miles = [m * scale for m in sample_miles]

    nearby = get_station_index().near_route(samples, sample_miles, opts.corridor_miles)
    candidates = [Candidate(mile=s.mile, price=s.station.price, ref=s) for s in nearby]
    plan = plan_fuel_stops_with_stop_cost(
        candidates,
        route_miles=route.distance_miles,
        max_range_miles=opts.max_range_miles,
        mpg=opts.mpg,
        reserve_miles=opts.reserve_miles,
        stop_cost=opts.stop_cost,
    )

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
        {"type": "Feature", "geometry": {"type": "Point", "coordinates": [s["lng"], s["lat"]]},
         "properties": {"kind": "fuel_stop", **{k: v for k, v in s.items() if k not in ("lat", "lng")}}}
        for s in stops
    ]

    return {
        "start": start.as_dict(),
        "finish": finish.as_dict(),
        "route": {
            "distance_miles": round(route.distance_miles, 1),
            "duration_hours": round(route.duration_hours, 2),
            "provider": route.provider,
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
            "stop_cost_usd": opts.stop_cost,
            "stations_considered": len(nearby),
        },
        "map": {"type": "FeatureCollection", "features": features},
        "meta": {
            "external_api_calls": len(external_calls),
            "external_apis": external_calls,
            "route_from_cache": cached,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
        },
    }


__all__ = ["PlanOptions", "plan_trip", "InfeasibleRoute"]
