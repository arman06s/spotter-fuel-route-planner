"""Driving route from the free OSRM API: exactly one HTTP call per route."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import requests
from django.conf import settings

from .geo import LatLng

logger = logging.getLogger(__name__)
METERS_PER_MILE = 1609.344


class RoutingError(RuntimeError):
    pass


@dataclass(frozen=True)
class Route:
    points: list[LatLng]   # (lat, lng) vertices of the full-resolution route
    distance_miles: float
    duration_hours: float
    provider: str = "osrm"
    leg_miles: tuple[float, ...] = ()   # one entry per leg between waypoints


class OSRMClient:
    def __init__(self, base_url: str | None = None, timeout: float | None = None):
        cfg = settings.FUEL_ROUTE
        self.base_url = (base_url or cfg["OSRM_BASE_URL"]).rstrip("/")
        self.timeout = timeout or cfg["HTTP_TIMEOUT_SECONDS"]
        self.session = requests.Session()
        self.session.headers["User-Agent"] = cfg["USER_AGENT"]

    def route(self, start: LatLng, finish: LatLng, via: tuple[LatLng, ...] = ()) -> Route:
        """One call, through any waypoints in order (a truck's chained loads)."""
        coords = ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng in (start, *via, finish))
        url = f"{self.base_url}/route/v1/driving/{coords}"
        params = {"overview": "full", "geometries": "geojson", "alternatives": "false", "steps": "false"}
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            logger.warning("OSRM request failed: %s", exc)
            raise RoutingError("Routing service is unreachable right now. Please try again.") from exc
        if resp.status_code != 200:
            raise RoutingError(f"Routing service returned HTTP {resp.status_code}")
        body = resp.json()
        if body.get("code") != "Ok" or not body.get("routes"):
            raise RoutingError(f"No drivable route found ({body.get('code', 'unknown')}).")
        best = body["routes"][0]
        points = [(lat, lng) for lng, lat in best["geometry"]["coordinates"]]
        return Route(
            points=points,
            distance_miles=best["distance"] / METERS_PER_MILE,
            duration_hours=best["duration"] / 3600.0,
            leg_miles=tuple(leg["distance"] / METERS_PER_MILE for leg in best.get("legs", [])),
        )


    def table(self, points: list[LatLng]) -> list[list[float | None]]:
        """Road distances in miles between every pair of points, in one call
        (OSRM's table service). None where no road connects two points."""
        coords = ";".join(f"{lng:.6f},{lat:.6f}" for lat, lng in points)
        url = f"{self.base_url}/table/v1/driving/{coords}"
        try:
            resp = self.session.get(url, params={"annotations": "distance"}, timeout=self.timeout)
        except requests.RequestException as exc:
            logger.warning("OSRM table request failed: %s", exc)
            raise RoutingError("Routing service is unreachable right now.") from exc
        if resp.status_code != 200:
            raise RoutingError(f"Routing service returned HTTP {resp.status_code}")
        body = resp.json()
        if body.get("code") != "Ok" or "distances" not in body:
            raise RoutingError(f"No distance table ({body.get('code', 'unknown')}).")
        return [[None if d is None else d / METERS_PER_MILE for d in row] for row in body["distances"]]


def get_routing_client() -> OSRMClient:
    return OSRMClient()
