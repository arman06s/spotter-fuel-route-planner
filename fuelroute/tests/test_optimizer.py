import random
from functools import lru_cache

from django.test import SimpleTestCase

from fuelroute.services.optimizer import (
    Candidate,
    InfeasibleRoute,
    plan_fuel_stops,
    plan_fuel_stops_with_stop_cost,
)


def brute_force_cost(stations, route_miles, cap, reserve):
    """Exact minimum cost by dynamic programming over integer fuel levels.

    Fuel is measured in miles of range; buying 1 mile costs price/mpg with
    mpg=1 here. Positions are integers, so the optimum is reached at integer
    purchase amounts.
    """
    nodes = sorted(stations) + [(route_miles + reserve, 0.0)]
    if nodes[0][0] > reserve:
        return None

    @lru_cache(maxsize=None)
    def best(i, fuel):
        if i == len(nodes) - 1:
            return 0.0
        mile, price = nodes[i]
        gap = nodes[i + 1][0] - mile
        out = None
        for buy in range(0, cap - fuel + 1):
            left = fuel + buy - gap
            if left < 0:
                continue
            rest = best(i + 1, left)
            if rest is not None:
                c = buy * price + rest
                out = c if out is None or c < out else out
        return out

    return best(0, reserve - nodes[0][0])


def plan(stations, route_miles, cap, reserve=0, mpg=1):
    cands = [Candidate(mile=m, price=p, ref=(m, p)) for m, p in stations]
    return plan_fuel_stops(cands, route_miles, cap, mpg, reserve)


class OptimizerTests(SimpleTestCase):
    def test_short_trip_buys_only_what_it_burns(self):
        p = plan([(0, 3.0)], route_miles=120, cap=500, reserve=0, mpg=10)
        self.assertEqual(len(p.purchases), 1)
        self.assertAlmostEqual(p.total_gallons, 12.0)
        self.assertAlmostEqual(p.total_cost, 36.0)

    def test_buys_just_enough_to_reach_cheaper_station(self):
        p = plan([(0, 4.0), (100, 3.0)], route_miles=300, cap=500)
        self.assertEqual([(x.mile, round(x.gallons, 6)) for x in p.purchases], [(0, 100), (100, 200)])
        self.assertAlmostEqual(p.total_cost, 100 * 4 + 200 * 3)

    def test_fills_up_when_cheapest_in_reach(self):
        p = plan([(0, 3.0), (400, 5.0), (450, 4.0)], route_miles=800, cap=500)
        # Fill 500 at $3, reach 450 with 50 left, buy 300 at $4 to finish.
        self.assertAlmostEqual(p.total_cost, 500 * 3 + 300 * 4)

    def test_reserve_is_restored_on_arrival(self):
        p = plan([(10, 3.0)], route_miles=200, cap=500, reserve=50)
        # Burns 200 miles worth; leaves with 50, arrives with 50.
        self.assertAlmostEqual(p.total_gallons, 200)

    def test_gap_longer_than_range_is_infeasible(self):
        with self.assertRaises(InfeasibleRoute) as ctx:
            plan([(0, 3.0), (600, 3.0)], route_miles=900, cap=500)
        self.assertEqual(ctx.exception.at_mile, 0)

    def test_no_station_near_start_is_infeasible(self):
        with self.assertRaises(InfeasibleRoute):
            plan([(80, 3.0)], route_miles=300, cap=500, reserve=50)

    def test_extra_starting_fuel_reaches_a_far_first_station(self):
        cands = [Candidate(mile=80, price=3.0, ref=0)]
        for fn in (plan_fuel_stops, lambda *a, **k: plan_fuel_stops_with_stop_cost(*a, stop_cost=10, **k)):
            p = fn(cands, 300, 500, 1, 50, start_fuel_miles=130)
            # Bought: 300 miles driven + 50 reserve on arrival - 130 brought along.
            self.assertAlmostEqual(p.total_gallons, 220)
            self.assertAlmostEqual(p.purchases[0].fuel_on_arrival_gallons, 50)

    def test_matches_exhaustive_search_on_random_routes(self):
        rng = random.Random(7)
        checked = 0
        for _ in range(250):
            cap = rng.randint(20, 40)
            reserve = rng.randint(0, 5)
            route = rng.randint(30, 140)
            n = rng.randint(1, 12)
            stations = [(rng.randint(0, route), round(rng.uniform(2.5, 5.0), 2)) for _ in range(n)]
            stations.append((0, round(rng.uniform(2.5, 5.0), 2)))
            expected = brute_force_cost(stations, route, cap, reserve)
            if expected is None:
                with self.assertRaises(InfeasibleRoute):
                    plan(stations, route, cap, reserve)
                continue
            got = plan(stations, route, cap, reserve).total_cost
            self.assertAlmostEqual(got, expected, places=6, msg=(stations, route, cap, reserve))
            checked += 1
        self.assertGreater(checked, 100)


class StopCostTests(SimpleTestCase):
    def test_tiny_stop_cost_matches_exhaustive_search(self):
        rng = random.Random(11)
        for _ in range(200):
            cap, reserve, route = rng.randint(20, 40), rng.randint(0, 5), rng.randint(30, 140)
            stations = [(rng.randint(0, route), round(rng.uniform(2.5, 5.0), 2)) for _ in range(rng.randint(1, 12))]
            stations.append((0, 3.0))
            expected = brute_force_cost(stations, route, cap, reserve)
            cands = [Candidate(m, p, (m, p)) for m, p in stations]
            if expected is None:
                with self.assertRaises(InfeasibleRoute):
                    plan_fuel_stops_with_stop_cost(cands, route, cap, 1, reserve, stop_cost=1e-9, resolution_miles=1)
                continue
            got = plan_fuel_stops_with_stop_cost(cands, route, cap, 1, reserve, stop_cost=1e-9, resolution_miles=1)
            self.assertAlmostEqual(got.total_cost, expected, places=6)

    def test_stop_cost_drops_small_top_ups(self):
        # A slightly cheaper station 5 miles on tempts the pure plan into a tiny top-up.
        stations = [(0, 3.06), (180, 3.02), (185, 2.99), (400, 2.95), (520, 2.80)]
        pure = plan(stations, 900, 500, reserve=0, mpg=10)
        with_cost = plan_fuel_stops_with_stop_cost(
            [Candidate(m, p, (m, p)) for m, p in stations], 900, 500, 10, 0, stop_cost=10
        )
        self.assertLess(len(with_cost.purchases), len(pure.purchases))
        self.assertGreaterEqual(with_cost.total_cost, pure.total_cost - 1e-9)
        self.assertLess(with_cost.total_cost - pure.total_cost, 10 * (len(pure.purchases) - len(with_cost.purchases)))
        self.assertAlmostEqual(with_cost.total_gallons, 90, places=6)
