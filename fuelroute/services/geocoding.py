"""Turn user input into coordinates, without an external call when possible.

Accepted forms, resolved locally from bundled US ZIP code data:
    "41.8781,-87.6298"       latitude,longitude
    "60601"                  5-digit ZIP code
    "Chicago, IL"            city and state code (comma optional)
    "Chicago, Illinois"      city and state name
    "Chicago"                bare city: the largest US city of that name
Anything else falls back to Nominatim (OpenStreetMap), if enabled.

``suggest()`` powers the search box: prefix matches on city names and ZIP
codes, ranked by city size (number of ZIP codes, a cheap population proxy).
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


@dataclass(frozen=True)
class City:
    name: str
    state: str
    lat: float
    lng: float
    size: int  # ZIP codes whose primary city this is

    @property
    def label(self) -> str:
        return f"{self.name}, {self.state}"


@lru_cache(maxsize=1)
def _city_table() -> dict[tuple[str, str], City]:
    """(normalized city, state) -> City, centroid of the city's ZIP codes."""
    pts: dict[tuple[str, str], list[LatLng]] = defaultdict(list)
    primary: dict[tuple[str, str], int] = defaultdict(int)
    names: dict[tuple[str, str], str] = {}
    for z in zipcodes.list_all():
        if z.get("zip_code_type") == "MILITARY" or not z.get("lat"):
            continue
        pt = (float(z["lat"]), float(z["long"]))
        if abs(pt[0]) < 1 and abs(pt[1]) < 1:
            continue  # a few ZIPs carry 0,0 for "unknown"; they pulled Indianapolis to Ohio
        for i, city in enumerate([z["city"], *z.get("acceptable_cities", [])]):
            key = (normalize_city(city), z["state"])
            pts[key].append(pt)
            if i == 0:
                primary[key] += 1
                names.setdefault(key, city.title())
            else:
                names.setdefault(key, city.title())
    return {
        key: City(names[key], key[1], sum(p[0] for p in v) / len(v), sum(p[1] for p in v) / len(v), primary[key])
        for key, v in pts.items()
    }


def city_centroids() -> dict[tuple[str, str], LatLng]:
    return {k: (c.lat, c.lng) for k, c in _city_table().items()}


@lru_cache(maxsize=1)
def _cities_by_name() -> dict[str, list[City]]:
    """normalized city -> its Cities across states, biggest first."""
    out: dict[str, list[City]] = defaultdict(list)
    for (norm, _), city in _city_table().items():
        out[norm].append(city)
    for v in out.values():
        v.sort(key=lambda c: -c.size)
    return dict(out)


@lru_cache(maxsize=1)
def _ranked_cities() -> list[tuple[str, City]]:
    return sorted(((norm, c) for (norm, _), c in _city_table().items()), key=lambda t: (-t[1].size, t[0]))


@lru_cache(maxsize=1)
def _zip_rows() -> list[tuple[str, str, str, float, float]]:
    return [
        (z["zip_code"], z["city"].title(), z["state"], float(z["lat"]), float(z["long"]))
        for z in zipcodes.list_all()
        if z.get("lat") and z.get("zip_code_type") != "MILITARY" and not (abs(float(z["lat"])) < 1 and abs(float(z["long"])) < 1)
    ]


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
    city, code = _split_city_state(query)
    if city and code:
        c = _city_table().get((normalize_city(city), code))
        return Place(query, f"{city.strip().title()}, {code}", c.lat, c.lng, "city") if c else None
    if "," in query:  # "Atlantis, ZZ": the part after the comma is not a state
        return None
    if city and not any(ch.isdigit() for ch in city):
        matches = _cities_by_name().get(normalize_city(city))
        if matches:
            c = matches[0]
            return Place(query, c.label, c.lat, c.lng, "city")
    return None


def _split_city_state(query: str) -> tuple[str, str | None]:
    """'Chicago, IL' / 'Chicago IL' / 'Salt Lake City, Utah' -> (city, code); bare city -> (city, None)."""
    q = query.strip()
    if "," in q:
        city, _, state = q.rpartition(",")
        return city.strip(), _state_code(state)
    words = q.split()
    for n in (2, 1):  # "New York" as a state name, then "NY"
        if len(words) > n:
            code = _state_code(" ".join(words[-n:]))
            if code:
                return " ".join(words[:-n]), code
    return q, None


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


def _not_found(query: str) -> str:
    return f"Couldn't find '{query}'. Try a US city like 'Chicago' or 'Austin, TX', a ZIP code, or 'lat,lng'."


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
            raise GeocodingError(_not_found(query)) from exc
    if place is None:
        raise GeocodingError(_not_found(query))
    if not in_usa(place.point):
        raise GeocodingError(f"'{query}' is outside the USA.")
    return place


def suggest(query: str, limit: int = 8) -> list[dict]:
    """Search-box suggestions for ``query``; cheap, local, no external calls."""
    q = (query or "").strip()
    if not q:
        return []
    if m := _LATLNG.match(q):
        lat, lng = float(m.group(1)), float(m.group(2))
        if -90 <= lat <= 90 and -180 <= lng <= 180 and in_usa((lat, lng)):
            return [{"label": f"{lat:.5f}, {lng:.5f}", "value": f"{lat:.5f},{lng:.5f}", "kind": "coordinates",
                     "lat": lat, "lng": lng}]
        return []
    if q.isdigit():
        if len(q) < 3:
            return []
        out = []
        for zip_code, city, state, lat, lng in _zip_rows():
            if zip_code.startswith(q):
                out.append({"label": f"{zip_code} · {city}, {state}", "value": zip_code, "kind": "zip",
                            "lat": lat, "lng": lng})
                if len(out) >= limit:
                    break
        return out
    city, code = _split_city_state(q)
    if not code and "," not in q:
        city = q
    norm = normalize_city(city)
    if not norm:
        return []
    exact, prefix = [], []
    for name, c in _ranked_cities():
        if (code and c.state != code) or not c.size or not in_usa((c.lat, c.lng)):
            continue
        if name == norm:
            exact.append(c)
        elif name.startswith(norm):
            prefix.append(c)
        if len(exact) >= limit:
            break
    hits = (exact + prefix)[:limit]
    return [{"label": c.label, "value": c.label, "kind": "city", "lat": round(c.lat, 5),
             "lng": round(c.lng, 5)} for c in hits]
