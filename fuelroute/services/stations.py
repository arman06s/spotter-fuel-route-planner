"""Fuel station catalogue and a grid index for "stations near this route"."""
from __future__ import annotations

import csv
import logging
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Sequence

from django.conf import settings

from .geo import LatLng, haversine_miles

logger = logging.getLogger(__name__)

CELL_DEGREES = 0.25  # ~17 miles of latitude per cell


@dataclass(frozen=True, slots=True)
class Station:
    opis_id: int
    name: str
    address: str
    city: str
    state: str
    price: float
    lat: float
    lng: float

    @property
    def point(self) -> LatLng:
        return (self.lat, self.lng)

    def as_dict(self) -> dict:
        return {
            "opis_id": self.opis_id,
            "name": self.name,
            "address": self.address,
            "city": self.city,
            "state": self.state,
            "price_per_gallon": round(self.price, 3),
            "lat": self.lat,
            "lng": self.lng,
        }


@dataclass(frozen=True, slots=True)
class StationOnRoute:
    station: Station
    mile: float            # distance from the start along the route
    offset_miles: float    # straight-line distance from the route line


def _cell(lat: float, lng: float) -> tuple[int, int]:
    return (math.floor(lat / CELL_DEGREES), math.floor(lng / CELL_DEGREES))


class StationIndex:
    def __init__(self, stations: Iterable[Station]):
        self.stations: list[Station] = list(stations)
        self._grid: dict[tuple[int, int], list[Station]] = {}
        for s in self.stations:
            self._grid.setdefault(_cell(s.lat, s.lng), []).append(s)

    def __len__(self) -> int:
        return len(self.stations)

    @classmethod
    def from_csv(cls, path: Path) -> "StationIndex":
        best: dict[int, Station] = {}
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                try:
                    st = Station(
                        opis_id=int(row["opis_id"]),
                        name=row["name"].strip(),
                        address=row["address"].strip(),
                        city=row["city"].strip(),
                        state=row["state"].strip(),
                        price=float(row["price"]),
                        lat=float(row["lat"]),
                        lng=float(row["lng"]),
                    )
                except (KeyError, ValueError):
                    logger.warning("Skipping malformed station row: %s", row)
                    continue
                # The source lists some truck stops more than once; keep the cheapest.
                cur = best.get(st.opis_id)
                if cur is None or st.price < cur.price:
                    best[st.opis_id] = st
        return cls(best.values())

    def near_route(
        self, samples: Sequence[LatLng], sample_miles: Sequence[float], corridor_miles: float
    ) -> list[StationOnRoute]:
        """Stations within ``corridor_miles`` of the route, with their mile marker.

        ``samples`` should be densely spaced (about a mile apart). Each station is
        matched to its closest sample point, which gives both the off-route
        distance and how far along the route it is.
        """
        if not samples:
            return []
        reach = max(1, math.ceil(corridor_miles / 69.0 / CELL_DEGREES)) + 1

        # Bucket route samples by grid cell.
        sample_grid: dict[tuple[int, int], list[int]] = {}
        for i, (lat, lng) in enumerate(samples):
            sample_grid.setdefault(_cell(lat, lng), []).append(i)

        # Candidate stations: anything in a cell near a cell the route touches.
        candidates: dict[int, Station] = {}
        for ci, cj in sample_grid:
            for di in range(-reach, reach + 1):
                for dj in range(-reach, reach + 1):
                    for st in self._grid.get((ci + di, cj + dj), ()):
                        candidates[st.opis_id] = st

        out: list[StationOnRoute] = []
        for st in candidates.values():
            ci, cj = _cell(st.lat, st.lng)
            kx = 69.0 * math.cos(math.radians(st.lat))
            best_i, best_d2 = -1, float("inf")
            for di in range(-reach, reach + 1):
                for dj in range(-reach, reach + 1):
                    for i in sample_grid.get((ci + di, cj + dj), ()):
                        lat, lng = samples[i]
                        dy = (lat - st.lat) * 69.0
                        dx = (lng - st.lng) * kx
                        d2 = dx * dx + dy * dy
                        if d2 < best_d2:
                            best_i, best_d2 = i, d2
            if best_i < 0:
                continue
            d = haversine_miles(samples[best_i], st.point)
            if d <= corridor_miles:
                out.append(StationOnRoute(st, sample_miles[best_i], d))
        out.sort(key=lambda s: (s.mile, s.station.price))
        return out


@lru_cache(maxsize=1)
def get_station_index() -> StationIndex:
    cfg = settings.FUEL_ROUTE
    index = StationIndex.from_csv(Path(cfg["STATIONS_CSV"]))
    logger.info("Loaded %d fuel stations", len(index))
    return index
