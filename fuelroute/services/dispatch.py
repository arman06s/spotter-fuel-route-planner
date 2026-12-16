"""Fleet dispatch: plan each truck's run as a chain of loads, so trucks drive as
few empty miles as possible and drivers get home on time.

Empty ("deadhead") miles earn nothing but still burn fuel, driver hours and
tyres; US fleets run roughly 15-35% of their miles empty. A dispatcher fights
that in three ways, and this module does all three for a whole board at once:

* Chain loads. When truck T1 drops a load in P2 and the next pickup P3 is near
  P2, T1 takes it instead of another truck driving there empty.
* Backhauls. A truck with a home base must get back there. The drive home
  counts as empty miles, so a load heading toward home is worth more to that
  truck than to any other.
* Practical limits. Each truck may drive at most `max_empty_miles` empty to a
  pickup, carry at most `max_loads_per_truck` loads, and be home within
  `max_days`, counting US hours-of-service rest and two hours at every pickup
  and drop-off.

How: regret insertion builds the runs (the load with the most to lose if it
waits goes first, into the cheapest feasible slot of any truck), then local
search moves and swaps loads between trucks while that lowers empty miles. The
answer is compared with what a dispatcher does by hand (each load to the
nearest truck, in the order it came in) and with one load per truck.

Distances come from one OSRM table call. Then each truck's run is routed on
real roads, one call per truck, and given a fuel plan at the cheapest stations
along it, the same optimizer the single-trip API uses.
"""
from __future__ import annotations

import hashlib
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from django.conf import settings
from django.core.cache import cache

from .geo import cumulative_distances, haversine_miles
from .geocoding import GeocodingError, Place, geocode
from .optimizer import InfeasibleRoute
from .routing import RoutingError, get_routing_client

ROAD_FACTOR = 1.2           # US road miles are ~1.2x straight-line miles
MAX_POINTS = 100            # OSRM's public table limit
UNSERVED_PENALTY = 1e6      # an unserved load costs more than any real plan
AVG_MPH = 50.0              # loaded truck average, highway and town
DWELL_HOURS = 2.0           # at each pickup and each drop-off
MAX_LOCAL_SEARCH_PASSES = 30
MAX_FUEL_RUNS = 12          # runs routed and fuel-planned per request (one routing call each)


class DispatchError(ValueError):
    pass


@dataclass
class Truck:
    id: str
    at: Place                    # where the truck is, or will be, when free
    home: Place | None = None    # base the driver must get back to


@dataclass
class Load:
    id: str
    pickup: Place
    dropoff: Place


@dataclass
class Board:
    trucks: list[Truck]
    loads: list[Load]
    max_empty_miles: float       # farthest a truck drives empty to one pickup
    mpg: float
    diesel_price: float
    external_calls: list[str] = field(default_factory=list)
    max_days: float = 5.0        # driver home (or run finished) within this many days
    max_loads_per_truck: int = 4
    plan_fuel: bool = True       # route each run on real roads and plan its fuel stops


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




def _elapsed_hours(drive_miles: float, n_loads: int) -> float:
    """Clock hours for a run: driving at AVG_MPH plus hours-of-service rest, plus
    DWELL_HOURS at every pickup and drop-off."""
    from .planner import hours_of_service
    drive_h = drive_miles / AVG_MPH
    return hours_of_service(drive_h)["estimated_trip_hours"] + 2 * DWELL_HOURS * n_loads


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
    nt, nl = len(trucks), len(loads)
    limit_h = board.max_days * 24
    INF = math.inf

    def loaded(li): return D[l_pick[li]][l_drop[li]]

    memo: dict[tuple[int, tuple[int, ...]], tuple[bool, float, float, float]] = {}

    def run(ti: int, seq: tuple[int, ...]) -> tuple[bool, float, float, float]:
        """(feasible, empty miles, loaded miles, clock hours) for truck ti doing seq."""
        key = (ti, seq)
        if key not in memo:
            pos, empty, load_mi = t_at[ti], 0.0, 0.0
            ok = len(seq) <= board.max_loads_per_truck
            for li in seq:
                leg = D[pos][l_pick[li]]
                ok = ok and leg <= board.max_empty_miles + 1e-9
                empty += leg
                load_mi += loaded(li)
                pos = l_drop[li]
            if t_home[ti] is not None:
                empty += D[pos][t_home[ti]]
            hours = _elapsed_hours(empty + load_mi, len(seq)) if seq else 0.0
            ok = ok and hours <= limit_h + 1e-9
            memo[key] = (ok, empty, load_mi, hours)
        return memo[key]

    def cost(ti, seq) -> float:
        ok, empty, _, _ = run(ti, seq)
        return empty if ok else INF

    def insertions(routes, li):
        """Cheapest feasible slot on each truck for load li: [(extra empty miles, truck, position)]."""
        out = []
        for ti, r in enumerate(routes):
            base = cost(ti, r)
            best = None
            for p in range(len(r) + 1):
                c = cost(ti, r[:p] + (li,) + r[p:])
                if c < INF and (best is None or c - base < best[0]):
                    best = (c - base, ti, p)
            if best:
                out.append(best)
        return sorted(out)

    def insert(routes, ti, p, li):
        routes = list(routes)
        routes[ti] = routes[ti][:p] + (li,) + routes[ti][p:]
        return routes

    def total(routes) -> float:
        served = sum(len(r) for r in routes)
        return sum(cost(ti, r) for ti, r in enumerate(routes)) + UNSERVED_PENALTY * (nl - served)

    # 1. Regret insertion: place first the load that loses most if its best
    #    truck goes to someone else.
    def build() -> list[tuple[int, ...]]:
        routes: list[tuple[int, ...]] = [()] * nt
        pending = list(range(nl))
        while pending:
            pick = None
            for li in pending:
                opts = insertions(routes, li)
                if not opts:
                    continue
                regret = opts[1][0] - opts[0][0] if len(opts) > 1 else INF
                key = (regret, -opts[0][0])
                if pick is None or key > pick[0]:
                    pick = (key, li, opts[0])
            if pick is None:
                break
            _, li, (_, ti, p) = pick
            routes = insert(routes, ti, p, li)
            pending.remove(li)
        return routes

    # 2. Local search: move one load, or swap two, while it saves empty miles.
    def improve(routes):
        for _ in range(MAX_LOCAL_SEARCH_PASSES):
            better = _improving_move(routes)
            if better is None:
                break
            routes = better
        return routes

    def _try_unserved(routes):
        served = {li for r in routes for li in r}
        for li in range(nl):
            if li not in served:
                opts = insertions(routes, li)
                if opts:
                    _, ti, p = opts[0]
                    return insert(routes, ti, p, li)
        return None

    def _improving_move(routes):
        now = total(routes)
        added = _try_unserved(routes)
        if added is not None:
            return added
        for ti, r in enumerate(routes):
            for p, li in enumerate(r):
                trial = list(routes)
                trial[ti] = r[:p] + r[p + 1:]
                for _, tj, q in insertions(trial, li):
                    cand = insert(trial, tj, q, li)
                    if total(cand) < now - 1e-6:
                        return cand
        for ta in range(nt):
            for tb in range(ta + 1, nt):
                ra, rb = routes[ta], routes[tb]
                for pa, la in enumerate(ra):
                    for pb, lb in enumerate(rb):
                        na = ra[:pa] + (lb,) + ra[pa + 1:]
                        nb = rb[:pb] + (la,) + rb[pb + 1:]
                        if cost(ta, na) + cost(tb, nb) < cost(ta, ra) + cost(tb, rb) - 1e-6:
                            cand = list(routes)
                            cand[ta], cand[tb] = na, nb
                            return cand
        return None

    # What a dispatcher does by hand: loads in the order they came in, each to
    # the truck that is nearest to the pickup once it finishes what it has.
    def by_hand() -> list[tuple[int, ...]]:
        routes: list[tuple[int, ...]] = [()] * nt
        for li in range(nl):
            ok = []
            for ti, r in enumerate(routes):
                end = l_drop[r[-1]] if r else t_at[ti]
                if run(ti, r + (li,))[0]:
                    ok.append((D[end][l_pick[li]], ti))
            if ok:
                _, ti = min(ok)
                routes[ti] = routes[ti] + (li,)
        return routes

    # One load per truck, solved exactly (Hungarian method): the best you can do
    # without chaining.
    def one_each() -> list[tuple[int, ...]]:
        n = nt + nl
        m = [[0.0] * n for _ in range(n)]
        for ti in range(nt):
            for li in range(nl):
                c = cost(ti, (li,))
                m[ti][li] = c - loaded(li) if c < INF else UNSERVED_PENALTY * 10
            for c in range(nl, n):
                m[ti][c] = cost(ti, ())
        for r in range(nt, n):
            for li in range(nl):
                m[r][li] = UNSERVED_PENALTY
        cols = hungarian(m)
        return [(cols[ti],) if cols[ti] < nl and cost(ti, (cols[ti],)) < INF else () for ti in range(nt)]

    def score(routes) -> dict:
        served = sum(len(r) for r in routes)
        empty = sum(run(ti, r)[1] for ti, r in enumerate(routes))
        load_mi = sum(run(ti, r)[2] for ti, r in enumerate(routes))
        miles = empty + load_mi
        return {
            "loads_served": served,
            "trucks_used": sum(1 for r in routes if r),
            "loaded_miles": round(load_mi, 1),
            "empty_miles": round(empty, 1),
            "empty_share": round(empty / miles, 3) if miles else 0.0,
            "utilization": round(load_mi / miles, 3) if miles else 0.0,
            "empty_fuel_cost": round(empty / board.mpg * board.diesel_price, 2),
        }

    def rank(routes):
        s = score(routes)
        return (-s["loads_served"], s["empty_miles"])

    def _legs(ti, r) -> list[dict]:
        out, pos, here = [], t_at[ti], trucks[ti].at
        for li in r:
            l = loads[li]
            out.append({"kind": "empty", "load": l.id, "from": here.label, "to": l.pickup.label,
                        "miles": round(D[pos][l_pick[li]], 1), "path": [_point(here), _point(l.pickup)]})
            out.append({"kind": "loaded", "load": l.id, "from": l.pickup.label, "to": l.dropoff.label,
                        "miles": round(loaded(li), 1), "path": [_point(l.pickup), _point(l.dropoff)]})
            pos, here = l_drop[li], l.dropoff
        home = trucks[ti].home
        if home:
            out.append({"kind": "empty", "load": None, "from": here.label, "to": home.label,
                        "miles": round(D[pos][t_home[ti]], 1), "path": [_point(here), _point(home)]})
        return out

    manual, single = by_hand(), one_each()
    best = improve(build())
    for alt in (manual, single):  # never worse than a baseline
        if rank(alt) < rank(best):
            best = alt
    plans = {"optimized": score(best), "nearest_truck_by_hand": score(manual), "one_load_per_truck": score(single)}
    opt, hand = plans["optimized"], plans["nearest_truck_by_hand"]

    runs = [_describe_run(trucks[ti], [loads[li] for li in r], [loaded(li) for li in r],
                          _legs(ti, r), run(ti, r)) for ti, r in enumerate(best) if r]
    if board.plan_fuel and runs:
        _plan_fuel(runs, [(trucks[ti], [loads[li] for li in r]) for ti, r in enumerate(best) if r], board)

    served = {li for r in best for li in r}
    idle_trucks = [{"truck": trucks[ti].id, "at": trucks[ti].at.label,
                    "home": trucks[ti].home.label if trucks[ti].home else None,
                    "empty_back_home_miles": round(run(ti, ())[1], 1),
                    "points": {"truck": [trucks[ti].at.lat, trucks[ti].at.lng],
                               "home": [trucks[ti].home.lat, trucks[ti].home.lng] if trucks[ti].home else None}}
                   for ti in range(nt) if not best[ti]]
    unserved = []
    for li in range(nl):
        if li in served:
            continue
        near = min(D[t_at[ti]][l_pick[li]] for ti in range(nt))
        why = (f"No truck within {board.max_empty_miles:.0f} empty miles of the pickup."
               if near > board.max_empty_miles else
               f"Every truck that could reach it would then be out longer than {board.max_days:g} days "
               f"or carry more than {board.max_loads_per_truck} loads.")
        unserved.append({"load": loads[li].id, "pickup": loads[li].pickup.label,
                         "dropoff": loads[li].dropoff.label, "reason": why})

    fuel_runs = [r["fuel"] for r in runs if r.get("fuel") and "error" not in r["fuel"]]
    gallons = sum(f["gallons_bought"] for f in fuel_runs)
    bought = sum(f["fuel_cost"] for f in fuel_runs)
    saved_mi = max(0.0, hand["empty_miles"] - opt["empty_miles"])
    return {
        "runs": runs,
        "idle_trucks": idle_trucks,
        "unserved_loads": unserved,
        "comparison": plans,
        "summary": {
            "loads_served": opt["loads_served"],
            "loads_total": nl,
            "trucks_used": opt["trucks_used"],
            "trucks_total": nt,
            "empty_miles": opt["empty_miles"],
            "utilization": opt["utilization"],
            "empty_miles_saved_vs_by_hand": round(saved_mi, 1),
            "fuel_saved_vs_by_hand": round(saved_mi / board.mpg * board.diesel_price, 2),
            "extra_loads_vs_by_hand": opt["loads_served"] - hand["loads_served"],
            "utilization_by_hand": hand["utilization"],
            "extra_loads_vs_one_load_per_truck": opt["loads_served"] - plans["one_load_per_truck"]["loads_served"],
            "fuel_bought_cost": round(bought, 2) if fuel_runs else None,
            "fuel_bought_gallons": round(gallons, 1) if fuel_runs else None,
            "fuel_saved_vs_median_price": round(gallons * board.diesel_price - bought, 2) if fuel_runs else None,
        },
        "assumptions": {
            "distances": method,
            "mpg": board.mpg,
            "diesel_price_per_gallon": round(board.diesel_price, 3),
            "max_empty_miles_to_pickup": board.max_empty_miles,
            "max_days_out": board.max_days,
            "max_loads_per_truck": board.max_loads_per_truck,
            "average_speed_mph": AVG_MPH,
            "hours_at_each_pickup_and_dropoff": DWELL_HOURS,
            "rest_rules": "FMCSA 11 h driving, 30-min break by 8 h, 10 h off between driving periods",
            "fuel": "each run starts on a full tank; fuel bought at the cheapest stations along its road route",
        },
        "meta": {"external_api_calls": len(board.external_calls), "external_apis": board.external_calls},
    }



def _point(p: Place) -> list[float]:
    return [round(p.lat, 5), round(p.lng, 5)]


def _describe_run(truck: Truck, seq: list[Load], loaded_each: list[float], legs: list[dict], stats) -> dict:
    _, empty, load_mi, hours = stats
    stops = [{"kind": "start", "label": truck.at.label, "point": _point(truck.at)}]
    for l in seq:
        stops.append({"kind": "pickup", "load": l.id, "label": l.pickup.label, "point": _point(l.pickup)})
        stops.append({"kind": "dropoff", "load": l.id, "label": l.dropoff.label, "point": _point(l.dropoff)})
    if truck.home:
        stops.append({"kind": "home", "label": truck.home.label, "point": _point(truck.home)})
    miles = empty + load_mi
    return {
        "truck": truck.id,
        "home": truck.home.label if truck.home else None,
        "loads": [l.id for l in seq],
        "stops": stops,
        "legs": legs,
        "loaded_miles": round(load_mi, 1),
        "empty_miles": round(empty, 1),
        "utilization": round(load_mi / miles, 3) if miles else 0.0,
        "estimated_hours": round(hours, 1),
        "back_by_day": max(1, math.ceil(hours / 24 - 1e-9)),
    }


def _split_geometry(coords: list[list[float]], leg_miles: list[float], total_miles: float) -> list[list[list[float]]]:
    """Cut a route polyline ([lng, lat] pairs) into one piece per leg, using the
    router's leg distances. Returns [lat, lng] pieces."""
    pts = [(lat, lng) for lng, lat in coords]
    cum = cumulative_distances(pts)
    scale = total_miles / cum[-1] if cum and cum[-1] > 0 else 1.0
    cum = [c * scale for c in cum]
    pieces, start, edge = [], 0, 0.0
    for k, leg in enumerate(leg_miles):
        edge += leg
        end = len(pts) - 1 if k == len(leg_miles) - 1 else start
        while end < len(pts) - 1 and cum[end] < edge:
            end += 1
        pieces.append([[round(a, 5), round(b, 5)] for a, b in pts[start:end + 1]] or [list(pts[start])])
        start = end
    return pieces


def _exit_point(coords: list[list[float]], total_miles: float, mile: float, station: tuple[float, float],
                window: float = 25.0) -> list[float] | None:
    """Where the truck leaves the road route for an off-route fuel stop: the
    route vertex nearest the station, looked for only near the stop's mile
    marker so a run that passes the same town twice picks the right pass."""
    if not coords:
        return None
    pts = [(lat, lng) for lng, lat in coords]
    cum = cumulative_distances(pts)
    scale = total_miles / cum[-1] if cum and cum[-1] > 0 else 1.0
    best, best_d = None, float("inf")
    for (lat, lng), c in zip(pts, cum):
        if abs(c * scale - mile) > window:
            continue
        d = haversine_miles((lat, lng), station)
        if d < best_d:
            best, best_d = (lat, lng), d
    return [round(best[0], 5), round(best[1], 5)] if best else None


def _run_fuel_plan(truck: Truck, seq: list[Load], mpg: float) -> dict:
    from dataclasses import replace
    from .planner import PlanOptions, plan_trip
    via = []
    for l in seq:
        via += [l.pickup, l.dropoff]
    finish = truck.home or via.pop()
    opts = replace(PlanOptions.defaults(), mpg=mpg)
    return plan_trip(truck.at, finish, opts, via=via)


def _plan_fuel(runs: list[dict], work: list[tuple[Truck, list[Load]]], board: Board) -> None:
    """Route each run on real roads (one routing call per truck, cached) and plan
    its fuel stops. A run whose route fails keeps straight-line legs."""
    def one(item):
        truck, seq = item
        try:
            return _run_fuel_plan(truck, seq, board.mpg), None
        except (RoutingError, InfeasibleRoute, GeocodingError) as exc:
            return None, str(exc)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(one, work[:MAX_FUEL_RUNS]))
    for run in runs[MAX_FUEL_RUNS:]:
        run["fuel"] = {"error": f"Only the first {MAX_FUEL_RUNS} runs get a road route and fuel plan per request."}
    for run, (res, err) in zip(runs, results):
        if err:
            run["fuel"] = {"error": err}
            continue
        board.external_calls.extend(res["meta"]["external_apis"])
        route = res["route"]
        legs = route.get("leg_miles") or []
        if len(legs) == len(run["legs"]):
            for leg, piece, mi in zip(run["legs"], _split_geometry(route["geometry"]["coordinates"], legs,
                                                                  route["distance_miles"]), legs):
                leg["path"] = piece
                leg["road_miles"] = round(mi, 1)
            # Put each stop where the road route actually reaches it, so the
            # markers sit on the line at street zoom (OSRM snaps to the road).
            if len(run["stops"]) == len(run["legs"]) + 1:
                run["stops"][0]["point"] = run["legs"][0]["path"][0]
                for stop, leg in zip(run["stops"][1:], run["legs"]):
                    stop["point"] = leg["path"][-1]
        s = res["summary"]
        coords = route.get("geometry", {}).get("coordinates") or []
        run["fuel"] = {
            "route_miles": route["distance_miles"],
            "fuel_cost": s["total_fuel_cost"],
            "gallons_bought": s["total_gallons"],
            "stops": [{"name": f["name"], "city": f["city"], "state": f["state"],
                       "price_per_gallon": f["price_per_gallon"], "gallons": f["gallons"], "cost": f["cost"],
                       "mile_marker": f["mile_marker"], "point": [f["lat"], f["lng"]],
                       "miles_off_route": f.get("miles_off_route", 0.0),
                       "route_point": _exit_point(coords, route["distance_miles"], f["mile_marker"],
                                                  (f["lat"], f["lng"]))}
                      for f in res["fuel_stops"]],
            "average_price_per_gallon": s["average_price_per_gallon"],
            "savings_vs_corridor_average": s["savings_vs_corridor_average"],
            "rest_stops": len(res["rest_stops"]),
            "estimated_hours": round(res["hours_of_service"]["estimated_trip_hours"]
                                     + 2 * DWELL_HOURS * len(run["loads"]), 1),
        }
        run["estimated_hours"] = run["fuel"]["estimated_hours"]
        run["back_by_day"] = max(1, math.ceil(run["estimated_hours"] / 24 - 1e-9))


def _place(value, what: str, calls: list[str]) -> Place:
    text = str(value or "").strip()
    if not text:
        raise DispatchError(f"{what} is missing.")
    return geocode(text, calls)


def _number(data: dict, key: str, default: float, lo: float, hi: float) -> float:
    raw = data.get(key)
    try:
        value = default if raw in (None, "") else float(raw)
    except (TypeError, ValueError) as exc:
        raise DispatchError(f"'{key}' must be a number.") from exc
    if not lo <= value <= hi:
        raise DispatchError(f"'{key}' must be between {lo:g} and {hi:g}.")
    return value


def build_board(data: dict, mpg: float, diesel_price: float) -> Board:
    """Read {"trucks": [{id, at, home?}], "loads": [{id, pickup, dropoff}],
    "max_empty_miles"?, "max_days"?, "max_loads_per_truck"?, "plan_fuel"?}."""
    trucks_in, loads_in = data.get("trucks"), data.get("loads")
    if not isinstance(trucks_in, list) or not isinstance(loads_in, list):
        raise DispatchError("Send 'trucks' and 'loads' as lists.")
    if len(trucks_in) > 25 or len(loads_in) > 40:
        raise DispatchError("Up to 25 trucks and 40 loads per request.")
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
    plan_fuel = data.get("plan_fuel", True)
    if isinstance(plan_fuel, str):
        plan_fuel = plan_fuel.lower() not in ("0", "false", "no", "off")
    return Board(
        trucks, loads,
        max_empty_miles=_number(data, "max_empty_miles", 600, 10, 3000),
        mpg=mpg, diesel_price=diesel_price, external_calls=calls,
        max_days=_number(data, "max_days", 5, 0.5, 14),
        max_loads_per_truck=int(_number(data, "max_loads_per_truck", 4, 1, 8)),
        plan_fuel=bool(plan_fuel),
    )
