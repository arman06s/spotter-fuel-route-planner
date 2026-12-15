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
) -> FuelPlan[T]:
    """Return the cheapest set of fuel purchases for the route.

    The vehicle leaves with ``reserve_miles`` of fuel and must arrive with the
    same reserve, so the fuel bought equals the fuel burned on the trip.
    """
    if max_range_miles <= 0 or mpg <= 0:
        raise ValueError("max_range_miles and mpg must be positive")
    if not 0 <= reserve_miles <= max_range_miles:
        raise ValueError("reserve_miles must be between 0 and max_range_miles")

    cap = max_range_miles
    stations = sorted((c for c in candidates if 0 <= c.mile <= route_miles), key=lambda c: (c.mile, c.price))
    # Node list: stations, then the destination as a free "station" placed a
    # reserve's distance past the end (arriving there empty == arriving at the
    # real destination with the reserve still in the tank).
    miles = [c.mile for c in stations] + [route_miles + reserve_miles]
    prices = [c.price for c in stations] + [0.0]
    dest = len(miles) - 1

    plan: FuelPlan[T] = FuelPlan()

    # Leave the origin with the reserve and drive to the first node.
    if miles[0] > reserve_miles + EPS:
        raise InfeasibleRoute(
            f"No fuel station within the first {reserve_miles:.0f} miles of the route.", at_mile=0.0
        )
    i, fuel = 0, reserve_miles - miles[0]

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
        return plan_fuel_stops(candidates, route_miles, max_range_miles, mpg, reserve_miles)

    q = resolution_miles
    cap = int(round(max_range_miles / q))
    stations = sorted((c for c in candidates if 0 <= c.mile <= route_miles), key=lambda c: (c.mile, c.price))
    pos = [int(round(c.mile / q)) for c in stations]
    end = int(round((route_miles + reserve_miles) / q))
    reserve = int(round(reserve_miles / q))
    if not stations or pos[0] > reserve:
        raise InfeasibleRoute(
            f"No fuel station within the first {reserve_miles:.0f} miles of the route.", at_mile=0.0
        )
    INF = float("inf")
    n = len(stations)
    unit_price = [c.price * q / mpg for c in stations]  # dollars per fuel unit
    stop_costs = [stop_cost if c.stop_cost is None else c.stop_cost for c in stations]

    # value[i][f]: min cost from station i arriving with f units; choice[i][f]: units held on leaving.
    value: list[list[float]] = [None] * n  # type: ignore[list-item]
    choice: list[list[int]] = [None] * n  # type: ignore[list-item]
    for i in range(n - 1, -1, -1):
        gap = (pos[i + 1] if i + 1 < n else end) - pos[i]
        nxt = value[i + 1] if i + 1 < n else None

        def after(g: int) -> float:  # cost from the next node leaving here with g units
            left = g - gap
            if left < 0:
                return INF
            if nxt is None:
                return 0.0
            return nxt[left]

        p = unit_price[i]
        # suffix minimum of p*g + after(g) for g in [f+1, cap]
        tail = [INF] * (cap + 2)
        tail_arg = [-1] * (cap + 2)
        for g in range(cap, -1, -1):
            v = p * g + after(g)
            if v < tail[g + 1]:
                tail[g], tail_arg[g] = v, g
            else:
                tail[g], tail_arg[g] = tail[g + 1], tail_arg[g + 1]
        row, pick = [INF] * (cap + 1), [0] * (cap + 1)
        for f in range(cap + 1):
            best, arg = after(f), f
            if f < cap and tail[f + 1] < INF:
                buy = stop_costs[i] + tail[f + 1] - p * f
                if buy < best - 1e-12:
                    best, arg = buy, tail_arg[f + 1]
            row[f], pick[f] = best, arg
        value[i], choice[i] = row, pick

    fuel = reserve - pos[0]
    if value[0][fuel] == INF:
        # Report the first gap the tank cannot span, as the greedy does.
        plan_fuel_stops(candidates, route_miles, max_range_miles, mpg, reserve_miles)
        raise InfeasibleRoute("No feasible fuel plan for this route.", at_mile=0.0)

    plan: FuelPlan[T] = FuelPlan()
    for i in range(n):
        g = choice[i][fuel]
        if g > fuel:
            gallons = (g - fuel) * q / mpg
            c = stations[i]
            plan.purchases.append(Purchase(c.ref, c.mile, c.price, gallons, gallons * c.price, fuel * q / mpg))
        gap = (pos[i + 1] if i + 1 < n else end) - pos[i]
        fuel = g - gap
    return plan
