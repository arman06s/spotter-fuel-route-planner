"""Small, dependency-free geometry helpers (WGS84, miles)."""
from __future__ import annotations

import math
from bisect import bisect_left
from typing import Sequence

EARTH_RADIUS_MILES = 3958.7613

LatLng = tuple[float, float]


def haversine_miles(a: LatLng, b: LatLng) -> float:
    lat1, lng1 = map(math.radians, a)
    lat2, lng2 = map(math.radians, b)
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_RADIUS_MILES * math.asin(min(1.0, math.sqrt(h)))


def cumulative_distances(points: Sequence[LatLng]) -> list[float]:
    """Distance in miles from the first point to each point along the line."""
    out = [0.0]
    for prev, cur in zip(points, points[1:]):
        out.append(out[-1] + haversine_miles(prev, cur))
    return out


def resample(points: Sequence[LatLng], step_miles: float) -> tuple[list[LatLng], list[float]]:
    """Return points spaced roughly every ``step_miles`` along the line.

    Interpolation is linear in lat/lng between the original vertices, which is
    accurate enough at the scale of a single road segment. The last point is
    always kept so the route ends exactly at the destination.
    """
    if len(points) < 2:
        return list(points), [0.0] * len(points)
    cum = cumulative_distances(points)
    total = cum[-1]
    if total == 0:
        return [points[0], points[-1]], [0.0, 0.0]
    n = max(1, int(total // step_miles))
    targets = [i * step_miles for i in range(n + 1)]
    if targets[-1] < total:
        targets.append(total)
    out: list[LatLng] = []
    for t in targets:
        j = bisect_left(cum, t)
        if j == 0:
            out.append(points[0])
            continue
        if j >= len(cum):
            out.append(points[-1])
            continue
        seg = cum[j] - cum[j - 1]
        f = 0.0 if seg == 0 else (t - cum[j - 1]) / seg
        (la, lo), (lb, lob) = points[j - 1], points[j]
        out.append((la + (lb - la) * f, lo + (lob - lo) * f))
    return out, targets


def in_usa(point: LatLng) -> bool:
    """Rough bounding boxes for the contiguous US, Alaska and Hawaii."""
    lat, lng = point
    contiguous = 24.3 <= lat <= 49.5 and -125.0 <= lng <= -66.8
    alaska = 51.0 <= lat <= 71.6 and -180.0 <= lng <= -129.9
    hawaii = 18.8 <= lat <= 22.4 and -160.4 <= lng <= -154.7
    return contiguous or alaska or hawaii
