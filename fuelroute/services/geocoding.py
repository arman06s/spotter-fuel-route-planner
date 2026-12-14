"""Turn user input into coordinates, without an external call when possible.

Accepted forms, resolved locally from bundled US ZIP code data:
    "41.8781,-87.6298"       latitude,longitude
    "60601"                  5-digit ZIP code
    "Chicago, IL"            city and state code
    "Chicago, Illinois"      city and state name
Anything else falls back to Nominatim (OpenStreetMap), if enabled.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache

import requests
import zipcodes
from django.conf import settings
from django.core.cache import cache

from .geo import LatLng, in_usa

logger = logging.getLogger(__name__)

_LATLNG = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
_ZIP = re.compile(r"^\s*(\d{5})(?:-\d{4})?\s*$")

STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "district of columbia": "DC",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}
STATE_CODES = set(STATE_NAMES.values())


class GeocodingError(ValueError):
    pass


@dataclass(frozen=True)
class Place:
    query: str
    label: str
    lat: float
    lng: float
    source: str  # "coordinates" | "zip" | "city" | "nominatim"

    @property
    def point(self) -> LatLng:
        return (self.lat, self.lng)

    def as_dict(self) -> dict:
        return {"query": self.query, "label": self.label, "lat": round(self.lat, 6),
                "lng": round(self.lng, 6), "resolved_by": self.source}


def normalize_city(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"^(saint|st\.?)\s+", "st ", s)
    s = re.sub(r"^(mount|mt\.?)\s+", "mt ", s)
    s = re.sub(r"^(fort|ft\.?)\s+", "ft ", s)
    return re.sub(r"[^a-z0-9]", "", s)


@lru_cache(maxsize=1)
def city_centroids() -> dict[tuple[str, str], LatLng]:
    """(normalized city, state) -> mean coordinate of the city's ZIP codes."""
    acc: dict[tuple[str, str], list[LatLng]] = defaultdict(list)
    for z in zipcodes.list_all():
        if z.get("zip_code_type") == "MILITARY" or not z.get("lat"):
            continue
        pt = (float(z["lat"]), float(z["long"]))
        for city in [z["city"], *z.get("acceptable_cities", [])]:
            acc[(normalize_city(city), z["state"])].append(pt)
    return {
        key: (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
        for key, pts in acc.items()
    }


def _state_code(text: str) -> str | None:
    t = text.strip().rstrip(".")
    if t.upper() in STATE_CODES:
        return t.upper()
    return STATE_NAMES.get(t.lower())


def _local(query: str) -> Place | None:
    if m := _LATLNG.match(query):
        lat, lng = float(m.group(1)), float(m.group(2))
        if not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise GeocodingError(f"'{query}' is not a valid latitude,longitude pair.")
        return Place(query, f"{lat:.5f},{lng:.5f}", lat, lng, "coordinates")
    if m := _ZIP.match(query):
        hits = [z for z in zipcodes.matching(m.group(1)) if z.get("lat")]
        if hits:
            z = hits[0]
            return Place(query, f"{z['city']}, {z['state']} {z['zip_code']}", float(z["lat"]), float(z["long"]), "zip")
        return None
    if "," in query:
        city, _, state = query.rpartition(",")
        code = _state_code(state)
        if code and city.strip():
            pt = city_centroids().get((normalize_city(city), code))
            if pt:
                return Place(query, f"{city.strip().title()}, {code}", pt[0], pt[1], "city")
    return None


def _nominatim(query: str) -> Place | None:
    cfg = settings.FUEL_ROUTE
    key = f"geocode:nominatim:{query.lower().strip()}"
    cached = cache.get(key)
    if cached is not None:
        return cached or None
    resp = requests.get(
        cfg["NOMINATIM_URL"],
        params={"q": query, "format": "jsonv2", "countrycodes": "us", "limit": 1},
        headers={"User-Agent": cfg["USER_AGENT"]},
        timeout=cfg["HTTP_TIMEOUT_SECONDS"],
    )
    resp.raise_for_status()
    data = resp.json()
    place = None
    if data:
        hit = data[0]
        place = Place(query, hit.get("display_name", query), float(hit["lat"]), float(hit["lon"]), "nominatim")
    cache.set(key, place or False, 60 * 60 * 24 * 7)
    return place


def geocode(query: str, counter: list[str] | None = None) -> Place:
    """Resolve ``query`` to a US location. ``counter`` collects external calls made."""
    if not query or not query.strip():
        raise GeocodingError("Location is required.")
    query = query.strip()
    place = _local(query)
    if place is None and settings.FUEL_ROUTE["ENABLE_NOMINATIM_FALLBACK"]:
        try:
            if counter is not None:
                counter.append("nominatim")
            place = _nominatim(query)
        except requests.RequestException as exc:
            logger.warning("Nominatim lookup failed for %r: %s", query, exc)
            raise GeocodingError(f"Could not look up '{query}'. Try 'City, ST', a ZIP code or 'lat,lng'.") from exc
    if place is None:
        raise GeocodingError(f"Could not find '{query}'. Try 'City, ST', a ZIP code or 'lat,lng'.")
    if not in_usa(place.point):
        raise GeocodingError(f"'{query}' is outside the USA.")
    return place
