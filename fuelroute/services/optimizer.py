"""Cheapest refuelling plan along a fixed route.

This is the classic "gas station problem" on a line, solved greedily:

* At a station, look ahead as far as a full tank reaches.
* If a cheaper station is in reach, buy only enough to get to the first one.
* Otherwise fill the tank and move to the cheapest station in reach.

For a single route with a fixed tank size this greedy rule is optimal (it is
checked against an exhaustive search in the tests). It runs in O(n * k) for n
stations and k stations per tank-length, which is a few hundred operations for
a cross-country trip.

All internal quantities are in *miles of range*; gallons are derived at the end.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Generic, Sequence, TypeVar

import numpy as np

T = TypeVar("T")
EPS = 1e-9


class InfeasibleRoute(Exception):
    """No sequence of stops can cover the route with the given tank size."""

    def __init__(self, message: str, at_mile: float):
        super().__init__(message)
        self.at_mile = at_mile


@dataclass(frozen=True)
class Candidate(Generic[T]):
    mile: float
    price: float  # per gallon
    ref: T
    # Overrides the plan-wide stop cost here, e.g. 0 where the driver stops anyway.
    stop_cost: float | None = None


@dataclass
class Purchase(Generic[T]):
    ref: T
    mile: float
    price: float
    gallons: float
    cost: float
    fuel_on_arrival_gallons: float


@dataclass
class FuelPlan(Generic[T]):
    purchases: list[Purchase[T]] = field(default_factory=list)

    @property
    def total_gallons(self) -> float:
        return sum(p.gallons for p in self.purchases)

    @property
    def total_cost(self) -> float:
        return sum(p.cost for p in self.purchases)


def plan_fuel_stops(
    candidates: Sequence[Candidate[T]],
    route_miles: float,
    max_range_miles: float,
    mpg: float,
    reserve_miles: float = 0.0,
    start_fuel_miles: float | None = None,
) -> FuelPlan[T]:
    """Return the cheapest set of fuel purchases for the route.

    The vehicle leaves with ``start_fuel_miles`` of fuel (default: the reserve)
    and must arrive with ``reserve_miles`` left, so with the default the fuel
    bought equals the fuel burned on the trip.
    """
    if max_range_miles <= 0 or mpg <= 0:
        raise ValueError("max_range_miles and mpg must be positive")
    if not 0 <= reserve_miles <= max_range_miles:
        raise ValueError("reserve_miles must be between 0 and max_range_miles")
    start = reserve_miles if start_fuel_miles is None else start_fuel_miles
    if not 0 <= start <= max_range_miles:
        raise ValueError("start_fuel_miles must be between 0 and max_range_miles")

    cap = max_range_miles
    stations = sorted((c for c in candidates if 0 <= c.mile <= route_miles), key=lambda c: (c.mile, c.price))
    # Node list: stations, then the destination as a free "station" placed a
    # reserve's distance past the end (arriving there empty == arriving at the
    # real destination with the reserve still in the tank).
    miles = [c.mile for c in stations] + [route_miles + reserve_miles]
    prices = [c.price for c in stations] + [0.0]
    dest = len(miles) - 1

    plan: FuelPlan[T] = FuelPlan()

    # Leave the origin with the starting fuel and drive to the first node.
    if miles[0] > start + EPS:
        raise InfeasibleRoute(
            f"No fuel station within the first {start:.0f} miles of the route.", at_mile=0.0
        )
    i, fuel = 0, start - miles[0]

    while i != dest:
        here = miles[i]
        # Nodes reachable on a full tank from here.
        j = i + 1
        reach_end = i
        while j <= dest and miles[j] - here <= cap + EPS:
            reach_end = j
            j += 1
        if reach_end == i:
            raise InfeasibleRoute(
                f"Gap of {miles[i + 1] - here:.0f} miles after mile {here:.0f} exceeds the "
                f"{cap:.0f}-mile range.",
                at_mile=here,
            )

        cheaper = next((k for k in range(i + 1, reach_end + 1) if prices[k] < prices[i]), None)
        if cheaper is not None:
            nxt = cheaper
            buy = max(0.0, (miles[nxt] - here) - fuel)
        else:
            nxt = min(range(i + 1, reach_end + 1), key=lambda k: (prices[k], -miles[k]))
            buy = cap - fuel

        if buy > EPS:
            gallons = buy / mpg
            plan.purchases.append(
                Purchase(
                    ref=stations[i].ref,
                    mile=here,
                    price=prices[i],
                    gallons=gallons,
                    cost=gallons * prices[i],
                    fuel_on_arrival_gallons=fuel / mpg,
                )
            )
            fuel += buy
        fuel -= miles[nxt] - here
        i = nxt

    return plan


def plan_fuel_stops_with_stop_cost(
    candidates: Sequence[Candidate[T]],
    route_miles: float,
    max_range_miles: float,
    mpg: float,
    reserve_miles: float = 0.0,
    stop_cost: float = 0.0,
    resolution_miles: float = 0.5,
    start_fuel_miles: float | None = None,
) -> FuelPlan[T]:
    """Cheapest plan when every stop also carries a fixed cost (time, detour).

    The pure greedy plan above is cheapest on fuel alone, but it happily stops
    for half a gallon to save a cent. Charging ``stop_cost`` dollars per stop
    removes those top-ups. Solved exactly by dynamic programming over fuel
    levels in ``resolution_miles`` steps: for each station, best cost to finish
    given the fuel on arrival. A suffix minimum keeps each station O(levels).
    The reported cost and gallons exclude ``stop_cost``; it only shapes the plan.
    """
    if stop_cost <= 0:
        return plan_fuel_stops(candidates, route_miles, max_range_miles, mpg, reserve_miles, start_fuel_miles)

    start_miles = reserve_miles if start_fuel_miles is None else start_fuel_miles
    q = resolution_miles
    cap = int(round(max_range_miles / q))
    stations = sorted((c for c in candidates if 0 <= c.mile <= route_miles), key=lambda c: (c.mile, c.price))
    pos = [int(round(c.mile / q)) for c in stations]
    end = int(round((route_miles + reserve_miles) / q))
    start = min(cap, int(round(start_miles / q)))
    if start >= end:
        return FuelPlan()  # the starting fuel already covers the trip and the reserve
    if not stations or pos[0] > start:
        raise InfeasibleRoute(
            f"No fuel station within the first {start_miles:.0f} miles of the route.", at_mile=0.0
        )
    INF = np.inf
    n = len(stations)
    unit_price = [c.price * q / mpg for c in stations]  # dollars per fuel unit
    stop_costs = [stop_cost if c.stop_cost is None else c.stop_cost for c in stations]
    levels = np.arange(cap + 1, dtype=float)

    # Backward pass, one fuel-level array per station (NumPy does the inner loop).
    # after[i][g]: min cost from the next node when leaving station i with g units
    # (inf when g can't cover the gap). value[i][f]: min cost from station i when
    # arriving with f units, either driving on (after[f]) or stopping and leaving
    # with the best g > f: stop_cost + min over g of (price * (g - f) + after[g]).
    # The min over g >= f+1 is a suffix minimum, so each station costs O(levels).
    after: list[np.ndarray] = [None] * n  # type: ignore[list-item]
    nxt: np.ndarray | None = None
    for i in range(n - 1, -1, -1):
        gap = (pos[i + 1] if i + 1 < n else end) - pos[i]
        a = np.full(cap + 1, INF)
        if gap <= cap:
            a[gap:] = 0.0 if nxt is None else nxt[: cap + 1 - gap]
        tail = np.minimum.accumulate((unit_price[i] * levels + a)[::-1])[::-1]
        buy = np.full(cap + 1, INF)
        buy[:-1] = stop_costs[i] + tail[1:] - unit_price[i] * levels[:-1]
        after[i] = a
        nxt = np.where(buy < a - 1e-12, buy, a)

    fuel = start - pos[0]
    if nxt[fuel] == INF:
        # Report the first gap the tank cannot span, as the greedy does.
        plan_fuel_stops(candidates, route_miles, max_range_miles, mpg, reserve_miles, start_fuel_miles)
        raise InfeasibleRoute("No feasible fuel plan for this route.", at_mile=0.0)

    # Forward pass: follow the optimal choices from the start.
    plan: FuelPlan[T] = FuelPlan()
    for i in range(n):
        a, p = after[i], unit_price[i]
        if fuel < cap:
            leave = unit_price[i] * levels[fuel + 1:] + a[fuel + 1:]
            g = cap - int(np.argmin(leave[::-1]))  # largest g on ties, as before
            if stop_costs[i] + leave[g - fuel - 1] - p * fuel < a[fuel] - 1e-12:
                gallons = (g - fuel) * q / mpg
                c = stations[i]
                plan.purchases.append(Purchase(c.ref, c.mile, c.price, gallons, gallons * c.price, fuel * q / mpg))
                fuel = g
        gap = (pos[i + 1] if i + 1 < n else end) - pos[i]
        fuel -= gap
    return plan
