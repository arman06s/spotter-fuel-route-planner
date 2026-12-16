"""Fleet dispatch: give each waiting load to the truck that drives the fewest
empty miles to serve it.

Empty ("deadhead") miles earn nothing but cost fuel, driver hours and wear,
and US fleets run roughly 15-35% of their miles empty. This module answers the
dispatcher's question "which truck should take this load?" for a whole board
of trucks and loads at once:

* A truck is wherever it will be free next: where it is parked, or the drop-off
  of the load it is carrying now. That is how a truck finishing in Dallas gets
  the Dallas pickup instead of a truck sent empty from Atlanta.
* A truck may have a home base. Then the miles from the load's drop-off back
  home count as empty too, so a load that ends near home (a backhaul) wins.
* Every truck takes at most one next load, and the board is solved together
  (the Hungarian method), not first come first served, because the nearest
  truck for one load is often the only good truck for another.

Distances: one call to OSRM's table service gives road miles between every
pair of points. If that call fails, straight-line miles times a 1.2 road factor
are used instead and the response says so.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from django.conf import settings
from django.core.cache import cache

from .geo import haversine_miles
from .geocoding import Place, geocode
from .routing import RoutingError, get_routing_client

ROAD_FACTOR = 1.2           # US road miles are ~1.2x straight-line miles
MAX_POINTS = 100            # OSRM's public table limit
UNSERVED_PENALTY = 1e6      # an unserved load costs more than any real assignment


class DispatchError(ValueError):
    pass


@dataclass
class Truck:
    id: str
    at: Place                    # where the truck is, or will be, when free
    home: Place | None = None    # optional base it returns to after the load


@dataclass
class Load:
    id: str
    pickup: Place
    dropoff: Place


@dataclass
class Board:
    trucks: list[Truck]
    loads: list[Load]
    max_empty_miles: float       # a truck farther than this from a pickup won't be sent
    mpg: float
    diesel_price: float
    external_calls: list[str] = field(default_factory=list)


def hungarian(cost: list[list[float]]) -> list[int]:
    """Minimum-cost assignment for a square matrix: returns col for each row.

    Kuhn-Munkres with potentials, O(n^3). For a board of 50 trucks and 50 loads
    that is about 1M steps, a few milliseconds.
    """
    n = len(cost)
    INF = float("inf")
    u, v = [0.0] * (n + 1), [0.0] * (n + 1)
    p, way = [0] * (n + 1), [0] * (n + 1)   # p[j]: row matched to column j (1-based)
    for i in range(1, n + 1):
        p[0], j0 = i, 0
        minv, used = [INF] * (n + 1), [False] * (n + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = p[j0], INF, 0
            row = cost[i0 - 1]
            for j in range(1, n + 1):
                if not used[j]:
                    cur = row[j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j], way[j] = cur, j0
                    if minv[j] < delta:
                        delta, j1 = minv[j], j
            for j in range(n + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while j0:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
    out = [0] * n
    for j in range(1, n + 1):
        out[p[j] - 1] = j - 1
    return out


def _distances(points: list[Place], external_calls: list[str]) -> tuple[list[list[float]], str]:
    pts = [p.point for p in points]
    key = "table:v1:" + hashlib.sha1(repr([(round(a, 4), round(b, 4)) for a, b in pts]).encode()).hexdigest()
    table = cache.get(key)
    if table is None and len(pts) <= MAX_POINTS:
        try:
            external_calls.append("osrm_table")
            table = get_routing_client().table(pts)
            cache.set(key, table, settings.FUEL_ROUTE["ROUTE_CACHE_SECONDS"])
        except RoutingError:
            table = None
    if table is not None:
        est = [[d if d is not None else haversine_miles(a, b) * ROAD_FACTOR for d, b in zip(row, pts)]
               for row, a in zip(table, pts)]
        return est, "road miles from one OSRM table call"
    return ([[haversine_miles(a, b) * ROAD_FACTOR for b in pts] for a in pts],
            f"straight-line miles x {ROAD_FACTOR} (routing service unavailable)")


def solve(board: Board) -> dict:
    trucks, loads = board.trucks, board.loads
    if not trucks or not loads:
        raise DispatchError("Add at least one truck and one load.")

    # One distance table over every distinct place on the board.
    places: list[Place] = []
    index: dict[tuple[float, float], int] = {}

    def idx(p: Place) -> int:
        k = (round(p.lat, 5), round(p.lng, 5))
        if k not in index:
            index[k] = len(places)
            places.append(p)
        return index[k]

    t_at = [idx(t.at) for t in trucks]
    t_home = [idx(t.home) if t.home else None for t in trucks]
    l_pick = [idx(l.pickup) for l in loads]
    l_drop = [idx(l.dropoff) for l in loads]
    D, method = _distances(places, board.external_calls)

    def to_pickup(ti, li): return D[t_at[ti]][l_pick[li]]
    def loaded(li): return D[l_pick[li]][l_drop[li]]
    def back_home(ti, li): return 0.0 if t_home[ti] is None else D[l_drop[li]][t_home[ti]]
    def idle(ti): return 0.0 if t_home[ti] is None else D[t_at[ti]][t_home[ti]]
    def empty(ti, li): return to_pickup(ti, li) + back_home(ti, li)
    def allowed(ti, li): return to_pickup(ti, li) <= board.max_empty_miles

    nt, nl = len(trucks), len(loads)
    # Square matrix: rows are trucks, then one "nobody" row per load; columns are
    # loads, then one "no load" column per truck. A truck with no load goes home
    # empty (idle cost); a load given to "nobody" is unserved.
    n = nt + nl
    cost = [[0.0] * n for _ in range(n)]
    for ti in range(nt):
        for li in range(nl):
            # empty - loaded: with every load served the loaded miles are fixed, so
            # this is "fewest empty miles"; when trucks run short it prefers the
            # loads that pay (more loaded miles per empty mile).
            cost[ti][li] = empty(ti, li) - loaded(li) if allowed(ti, li) else UNSERVED_PENALTY * 10
        for c in range(nl, n):
            cost[ti][c] = idle(ti)
    for r in range(nt, n):
        for li in range(nl):
            cost[r][li] = UNSERVED_PENALTY
    cols = hungarian(cost)
    best = {ti: cols[ti] for ti in range(nt) if cols[ti] < nl and allowed(ti, cols[ti])}

    def fifo() -> dict[int, int]:
        # The common manual rule: loads in the order they came in, each to the
        # first free truck on the list that is within reach.
        out, free = {}, list(range(nt))
        for li in range(nl):
            ti = next((t for t in free if allowed(t, li)), None)
            if ti is not None:
                out[ti] = li
                free.remove(ti)
        return out

    def nearest() -> dict[int, int]:
        # Loads in order, each to the nearest free truck: better, still greedy.
        out, free = {}, list(range(nt))
        for li in range(nl):
            ok = [t for t in free if allowed(t, li)]
            if ok:
                ti = min(ok, key=lambda t: empty(t, li))
                out[ti] = li
                free.remove(ti)
        return out

    def score(assign: dict[int, int]) -> dict:
        loaded_mi = sum(loaded(li) for li in assign.values())
        empty_mi = sum(empty(ti, li) for ti, li in assign.items()) + sum(idle(ti) for ti in range(nt) if ti not in assign)
        total = loaded_mi + empty_mi
        empty_cost = empty_mi / board.mpg * board.diesel_price
        return {
            "loads_served": len(assign),
            "loaded_miles": round(loaded_mi, 1),
            "empty_miles": round(empty_mi, 1),
            "empty_share": round(empty_mi / total, 3) if total else 0.0,
            "utilization": round(loaded_mi / total, 3) if total else 0.0,
            "empty_fuel_cost": round(empty_cost, 2),
        }

    plans = {"optimized": score(best), "nearest_truck": score(nearest()), "first_come_first_served": score(fifo())}
    base = plans["first_come_first_served"]
    opt = plans["optimized"]
    saved_miles = base["empty_miles"] - opt["empty_miles"]
    if opt["loads_served"] < base["loads_served"]:  # never trade a served load for miles
        best = fifo()
        plans["optimized"] = opt = score(best)
        saved_miles = 0.0

    assignments = []
    for ti, li in sorted(best.items(), key=lambda x: x[1]):
        t, l = trucks[ti], loads[li]
        e, ld = empty(ti, li), loaded(li)
        assignments.append({
            "truck": t.id, "load": l.id,
            "truck_at": t.at.label, "pickup": l.pickup.label, "dropoff": l.dropoff.label,
            "home": t.home.label if t.home else None,
            "empty_to_pickup_miles": round(to_pickup(ti, li), 1),
            "loaded_miles": round(ld, 1),
            "empty_back_home_miles": round(back_home(ti, li), 1),
            "utilization": round(ld / (ld + e), 3) if ld + e else 0.0,
            "points": {"truck": [t.at.lat, t.at.lng], "pickup": [l.pickup.lat, l.pickup.lng],
                       "dropoff": [l.dropoff.lat, l.dropoff.lng],
                       "home": [t.home.lat, t.home.lng] if t.home else None},
        })
    served = set(best.values())
    idle_trucks = [{"truck": trucks[ti].id, "at": trucks[ti].at.label,
                    "empty_back_home_miles": round(idle(ti), 1),
                    "points": {"truck": [trucks[ti].at.lat, trucks[ti].at.lng],
                               "home": [trucks[ti].home.lat, trucks[ti].home.lng] if trucks[ti].home else None}}
                   for ti in range(nt) if ti not in best]
    unserved = [{"load": loads[li].id, "pickup": loads[li].pickup.label, "dropoff": loads[li].dropoff.label,
                 "reason": "No free truck within %.0f empty miles of the pickup." % board.max_empty_miles}
                for li in range(nl) if li not in served]
    return {
        "assignments": assignments,
        "idle_trucks": idle_trucks,
        "unserved_loads": unserved,
        "comparison": plans,
        "summary": {
            "empty_miles_saved_vs_first_come": round(saved_miles, 1),
            "fuel_saved_vs_first_come": round(saved_miles / board.mpg * board.diesel_price, 2),
            "empty_miles_saved_vs_nearest_truck": round(max(0.0, plans["nearest_truck"]["empty_miles"] - opt["empty_miles"]), 1),
            "utilization": opt["utilization"],
            "utilization_first_come": base["utilization"],
        },
        "assumptions": {
            "distances": method,
            "mpg": board.mpg,
            "diesel_price_per_gallon": round(board.diesel_price, 3),
            "max_empty_miles_to_pickup": board.max_empty_miles,
            "one_load_per_truck": True,
        },
        "meta": {"external_api_calls": len(board.external_calls), "external_apis": board.external_calls},
    }


def _place(value, what: str, calls: list[str]) -> Place:
    text = str(value or "").strip()
    if not text:
        raise DispatchError(f"{what} is missing.")
    return geocode(text, calls)


def build_board(data: dict, mpg: float, diesel_price: float) -> Board:
    """Read {"trucks": [{id, at, home?}], "loads": [{id, pickup, dropoff}], "max_empty_miles"?}."""
    trucks_in, loads_in = data.get("trucks"), data.get("loads")
    if not isinstance(trucks_in, list) or not isinstance(loads_in, list):
        raise DispatchError("Send 'trucks' and 'loads' as lists.")
    if len(trucks_in) > 40 or len(loads_in) > 40:
        raise DispatchError("Up to 40 trucks and 40 loads per request.")
    calls: list[str] = []
    trucks = []
    for i, t in enumerate(trucks_in, 1):
        if not isinstance(t, dict):
            raise DispatchError(f"Truck {i} must be an object.")
        tid = str(t.get("id") or f"T{i}")
        trucks.append(Truck(tid, _place(t.get("at"), f"Location of truck {tid}", calls),
                            _place(t["home"], f"Home of truck {tid}", calls) if t.get("home") else None))
    loads = []
    for i, l in enumerate(loads_in, 1):
        if not isinstance(l, dict):
            raise DispatchError(f"Load {i} must be an object.")
        lid = str(l.get("id") or f"L{i}")
        loads.append(Load(lid, _place(l.get("pickup"), f"Pickup of load {lid}", calls),
                          _place(l.get("dropoff"), f"Drop-off of load {lid}", calls)))
    try:
        max_empty = float(data.get("max_empty_miles") or 600)
    except (TypeError, ValueError) as exc:
        raise DispatchError("'max_empty_miles' must be a number.") from exc
    if not 10 <= max_empty <= 3000:
        raise DispatchError("'max_empty_miles' must be between 10 and 3000.")
    return Board(trucks, loads, max_empty, mpg, diesel_price, calls)
