"""Hours-of-service aware rest stops for one driver.

Simplified FMCSA property-carrying rules:

* at most 11 hours driving per duty period, then 10 consecutive hours off;
* a 30-minute break once 8 hours of driving have built up since the last
  break. Since 2020 the break can be on-duty, not driving, so a fuel stop of
  30 minutes counts.

Not modelled: the 14-hour window, the 60/70-hour weekly cap, sleeper-berth
splits and team drivers. Drive time comes from the router's average speed.

The planner walks the route and, for each limit, stops at the last truck stop
it can reach in time, preferring a planned fuel stop close to the limit so one
stop does both jobs.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, Sequence, TypeVar

T = TypeVar("T")

DRIVING_LIMIT_H = 11.0
BREAK_AFTER_H = 8.0
BREAK_H = 0.5
RESET_H = 10.0
FUEL_DWELL_H = 0.25
# A fuel stop up to this much driving before a limit is close enough to reuse.
# Taking a 10-hour reset early costs more than taking a short break early.
REUSE_FUEL_STOP_WITHIN_H = {"break": 2.0, "reset": 1.0}


@dataclass(frozen=True)
class Spot(Generic[T]):
    mile: float
    ref: T | None = None


@dataclass(frozen=True)
class RestStop(Generic[T]):
    kind: str            # "break" | "reset"
    mile: float
    deadline_mile: float  # the latest mile the rule allows
    ref: T | None         # truck stop where it happens; None = no stop in reach
    at_fuel_stop: bool


def _latest(spots: Sequence[Spot[T]], lo: float, hi: float) -> Spot[T] | None:
    best = None
    for s in spots:
        if lo < s.mile <= hi:
            best = s
        elif s.mile > hi:
            break
    return best


def plan_rest_stops(
    route_miles: float,
    drive_hours: float,
    fuel_stops: Sequence[Spot[T]],
    truck_stops: Sequence[Spot[T]],
) -> list[RestStop[T]]:
    if drive_hours <= 0 or route_miles <= 0:
        return []
    mph = route_miles / drive_hours
    fuel = sorted(fuel_stops, key=lambda s: s.mile)
    trucks = sorted(truck_stops, key=lambda s: s.mile)
    out: list[RestStop[T]] = []
    period_start = clock_start = 0.0  # miles where the 11-hour and 8-hour clocks started
    while True:
        reset_by = period_start + DRIVING_LIMIT_H * mph
        break_by = clock_start + BREAK_AFTER_H * mph
        kind, deadline = ("reset", reset_by) if reset_by <= break_by else ("break", break_by)
        if deadline >= route_miles:
            return out
        window = REUSE_FUEL_STOP_WITHIN_H[kind] * mph
        spot = (
            _latest(fuel, max(clock_start, deadline - window), deadline)
            or _latest(trucks, clock_start, deadline)
            or Spot(deadline)
        )
        at_fuel = any(abs(f.mile - spot.mile) < 1e-6 for f in fuel)
        out.append(RestStop(kind, spot.mile, deadline, spot.ref, at_fuel))
        clock_start = spot.mile
        if kind == "reset":
            period_start = spot.mile


def timeline(
    drive_hours: float, route_miles: float, fuel_miles: Sequence[float], rests: Sequence[RestStop]
) -> tuple[list[float], list[float], float]:
    """Hours from departure to the arrival at each fuel stop and each rest stop (in the
    order given), and the whole trip, counting driving, fuelling, breaks and resets.
    A fuel stop that is also a rest stop costs only the rest."""
    mph = route_miles / drive_hours if drive_hours > 0 else 1.0
    combined = {round(r.mile, 6) for r in rests if r.at_fuel_stop}
    events = sorted(
        [(m, 0, i) for i, m in enumerate(fuel_miles)] + [(r.mile, 1, i) for i, r in enumerate(rests)]
    )
    paused = 0.0
    fuel_eta = [0.0] * len(fuel_miles)
    rest_eta = [0.0] * len(rests)
    for mile, kind, i in events:
        arrive = mile / mph + paused
        if kind == 0:
            fuel_eta[i] = arrive
            if round(mile, 6) not in combined:
                paused += FUEL_DWELL_H
        else:
            rest_eta[i] = arrive
            paused += RESET_H if rests[i].kind == "reset" else BREAK_H
    return fuel_eta, rest_eta, drive_hours + paused
