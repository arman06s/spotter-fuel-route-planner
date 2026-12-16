"""API tests. Routing is mocked with a realistic Chicago -> Denver polyline
along I-80/I-76, so tests run offline and never call OSRM."""
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase

from fuelroute.services.geo import cumulative_distances, resample
from fuelroute.services.routing import Route, RoutingError

I80_CHICAGO_DENVER = [
    (41.8781, -87.6298), (41.5236, -90.5776), (41.5868, -93.6250), (41.2565, -95.9345),
    (40.8136, -96.7026), (40.6993, -99.0817), (41.1239, -100.7654), (40.9886, -102.2635),
    (40.6255, -103.2077), (39.7392, -104.9903),
]


def fake_route(points=I80_CHICAGO_DENVER):
    dense, _ = resample(points, step_miles=0.5)
    miles = cumulative_distances(dense)[-1] * 1.05  # roads are a bit longer than the line
    return Route(points=dense, distance_miles=miles, duration_hours=miles / 62)


class FakeClient:
    calls = 0

    def __init__(self, route=None, error=None):
        self._route, self._error = route, error

    def route(self, start, finish):
        FakeClient.calls += 1
        if self._error:
            raise self._error
        return self._route or fake_route()


class RouteApiTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        FakeClient.calls = 0
        patcher = mock.patch("fuelroute.services.planner.get_routing_client", return_value=FakeClient())
        self.addCleanup(patcher.stop)
        self.client_patch = patcher.start()

    def get(self, **params):
        return self.client.get("/api/route", params)

    def test_plans_cross_country_trip(self):
        resp = self.get(start="Chicago, IL", finish="Denver, CO")
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        summary = body["summary"]
        dist = body["route"]["distance_miles"]
        self.assertGreater(dist, 900)
        # Leaves full (500 mi), arrives with the 50-mile reserve: buys the rest.
        self.assertEqual(summary["start_fuel_miles"], 500)
        self.assertAlmostEqual(summary["total_gallons"], (dist + 50 - 500) / 10, delta=0.2)
        self.assertAlmostEqual(summary["arrival_fuel_gallons"], 5, delta=0.1)
        self.assertGreaterEqual(summary["number_of_stops"], 1)
        self.assertAlmostEqual(sum(s["cost"] for s in body["fuel_stops"]), summary["total_fuel_cost"], delta=0.05)
        # Stops are in route order and no leg exceeds the tank range.
        marks = [0.0] + [s["mile_marker"] for s in body["fuel_stops"]] + [dist]
        self.assertEqual(marks, sorted(marks))
        self.assertTrue(all(b - a <= 500 for a, b in zip(marks, marks[1:])))
        self.assertTrue(all(s["miles_off_route"] <= 10 for s in body["fuel_stops"]))
        # Map payload.
        kinds = [f["properties"]["kind"] for f in body["map"]["features"]]
        self.assertEqual(kinds[:3], ["route", "start", "finish"])
        self.assertEqual(kinds.count("fuel_stop"), summary["number_of_stops"])
        self.assertIn("/api/route/map?", body["map_url"])
        self.assertEqual(body["meta"]["external_api_calls"], 1)

    def test_plan_is_no_more_expensive_than_cheapest_single_price_bound(self):
        body = self.get(start="Chicago, IL", finish="Denver, CO").json()
        prices = [s["price_per_gallon"] for s in body["fuel_stops"]]
        avg = body["summary"]["average_price_per_gallon"]
        self.assertLessEqual(min(prices), avg + 1e-9)
        self.assertLessEqual(avg, max(prices) + 1e-9)

    def test_second_request_uses_cache_and_makes_no_external_call(self):
        self.get(start="Chicago, IL", finish="Denver, CO")
        body = self.get(start="Chicago, IL", finish="Denver, CO").json()
        self.assertEqual(FakeClient.calls, 1)
        self.assertTrue(body["meta"]["route_from_cache"])
        self.assertEqual(body["meta"]["external_api_calls"], 0)

    def test_stop_cost_zero_gives_cheapest_fuel(self):
        default = self.get(start="Chicago, IL", finish="Denver, CO").json()["summary"]
        pure = self.get(start="Chicago, IL", finish="Denver, CO", stop_cost=0).json()["summary"]
        self.assertLessEqual(pure["total_fuel_cost"], default["total_fuel_cost"] + 0.01)
        self.assertGreaterEqual(pure["number_of_stops"], default["number_of_stops"])

    def test_post_json(self):
        resp = self.client.post("/api/route", {"start": "60601", "finish": "80202"}, content_type="application/json")
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_short_trip_single_stop(self):
        short = [(41.8781, -87.6298), (41.5236, -90.5776)]
        self.client_patch.return_value = FakeClient(route=fake_route(short))
        body = self.get(start="Chicago, IL", finish="Davenport, IA").json()
        self.assertEqual(body["summary"]["number_of_stops"], 0)  # a full tank covers it
        low = self.get(start="Chicago, IL", finish="Davenport, IA", start_fuel_pct=20).json()
        self.assertEqual(low["summary"]["number_of_stops"], 1)

    def test_start_with_no_listed_station_nearby_still_plans(self):
        # The price list has 8 California stations and none within 100 miles of
        # Los Angeles. The truck is assumed to leave with enough to reach one.
        la_vegas = [(34.0522, -118.2437), (34.8958, -117.0173), (35.2669, -116.0784), (36.1699, -115.1398)]
        self.client_patch.return_value = FakeClient(route=fake_route(la_vegas))
        resp = self.get(start="Los Angeles, CA", finish="Las Vegas, NV", start_fuel_pct=10)
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertGreater(body["summary"]["start_fuel_miles"], 50)
        self.assertEqual(len(body["notes"]), 1)

    def test_start_near_a_station_keeps_the_requested_starting_fuel(self):
        body = self.get(start="Chicago, IL", finish="Denver, CO", start_fuel_pct=10).json()
        self.assertEqual(body["summary"]["start_fuel_miles"], 50)
        self.assertEqual(body["notes"], [])
        self.assertEqual(self.get(start="Chicago, IL", finish="Denver, CO", start_fuel_pct=120).status_code, 400)

    def test_missing_params(self):
        resp = self.get(start="Chicago, IL")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["error"]["code"], "bad_request")

    def test_bad_option(self):
        resp = self.get(start="Chicago, IL", finish="Denver, CO", corridor_miles="abc")
        self.assertEqual(resp.status_code, 400)

    def test_unknown_place(self):
        with self.settings(FUEL_ROUTE={**self._cfg(), "ENABLE_NOMINATIM_FALLBACK": False}):
            resp = self.get(start="Atlantis, ZZ", finish="Denver, CO")
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["error"]["code"], "location_not_found")

    def test_outside_usa(self):
        resp = self.get(start="51.5,-0.12", finish="Denver, CO")
        self.assertEqual(resp.status_code, 422)

    def test_routing_failure_is_502(self):
        self.client_patch.return_value = FakeClient(error=RoutingError("down"))
        resp = self.get(start="Chicago, IL", finish="Denver, CO")
        self.assertEqual(resp.status_code, 502)

    def test_map_page_renders(self):
        resp = self.client.get("/api/route/map", {"start": "Chicago, IL", "finish": "Denver, CO"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "leaflet")
        self.assertContains(resp, 'id="route-data"')

    def test_index_and_health(self):
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertGreater(self.client.get("/api/health").json()["stations_loaded"], 6000)

    @staticmethod
    def _cfg():
        from django.conf import settings
        return dict(settings.FUEL_ROUTE)


class PlannerUiAndOptionsTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        patcher = mock.patch("fuelroute.services.planner.get_routing_client", return_value=FakeClient())
        self.addCleanup(patcher.stop)
        patcher.start()

    def test_bare_city_names_resolve_locally(self):
        resp = self.client.get("/api/route", {"start": "Chicago", "finish": "Denver CO"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["start"]["label"], "Chicago, IL")
        self.assertEqual(body["finish"]["resolved_by"], "city")
        self.assertNotIn("nominatim", body["meta"]["external_apis"])

    def test_places_suggestions(self):
        labels = [r["label"] for r in self.client.get("/api/places", {"q": "chi"}).json()["results"]]
        self.assertEqual(labels[0], "Chicago, IL")
        zips = self.client.get("/api/places", {"q": "6060"}).json()["results"]
        self.assertTrue(all(r["kind"] == "zip" and r["value"].startswith("6060") for r in zips))
        coords = self.client.get("/api/places", {"q": "41.88,-87.63"}).json()["results"]
        self.assertEqual(coords[0]["kind"], "coordinates")
        self.assertEqual(self.client.get("/api/places", {"q": ""}).json()["results"], [])

    def test_vehicle_options_change_the_plan(self):
        spec = self.client.get("/api/route", {"start": "Chicago, IL", "finish": "Denver, CO"}).json()
        truck = self.client.get("/api/route", {"start": "Chicago, IL", "finish": "Denver, CO",
                                                "mpg": "6.5", "max_range_miles": "1000"}).json()
        self.assertEqual(truck["summary"]["mpg"], 6.5)
        self.assertGreater(truck["summary"]["fuel_burned_gallons"], spec["summary"]["fuel_burned_gallons"])
        self.assertEqual(self.client.get("/api/route", {"start": "Chicago, IL", "finish": "Denver, CO", "mpg": "0"}).status_code, 400)

    def test_summary_extras_and_corridor_layer(self):
        body = self.client.get("/api/route", {"start": "Chicago, IL", "finish": "Denver, CO", "include_corridor": "1"}).json()
        s = body["summary"]
        self.assertGreaterEqual(s["savings_vs_corridor_average"], 0)
        self.assertAlmostEqual(s["estimated_co2_kg"], s["fuel_burned_gallons"] * 10.18, delta=0.2)
        hos = body["hours_of_service"]
        self.assertGreaterEqual(hos["estimated_trip_hours"], hos["driving_hours"])
        chosen = [c for c in body["corridor_stations"] if c["chosen"]]
        self.assertEqual(len(chosen), s["number_of_stops"])
        self.assertNotIn("corridor_stations", self.client.get("/api/route", {"start": "Chicago, IL", "finish": "Denver, CO"}).json())

    def test_rest_stops_follow_the_driving_limits(self):
        body = self.client.get("/api/route", {"start": "Chicago, IL", "finish": "Denver, CO"}).json()
        rests, stops = body["rest_stops"], body["fuel_stops"]
        hos = body["hours_of_service"]
        self.assertEqual(len(rests), hos["thirty_minute_breaks"] + hos["ten_hour_resets"])
        self.assertTrue(any(r["type"] == "ten_hour_reset" for r in rests))  # about 16 hours of driving
        for r in rests:
            self.assertLessEqual(r["driving_hours_before"], 11)
            if r["combined_with_fuel_stop"]:
                stop = stops[r["combined_with_fuel_stop"] - 1]
                self.assertEqual(stop["mile_marker"], r["mile_marker"])
        etas = [s["arrival_after_hours"] for s in stops]
        self.assertEqual(etas, sorted(etas))
        self.assertGreater(hos["estimated_trip_hours"], hos["driving_hours"] + 10)
        kinds = {f["properties"]["kind"] for f in body["map"]["features"]}
        self.assertIn("rest_stop", kinds)

    def test_hours_of_service_estimate(self):
        from fuelroute.services.planner import hours_of_service
        self.assertEqual(hours_of_service(7)["ten_hour_resets"], 0)
        self.assertEqual(hours_of_service(7)["thirty_minute_breaks"], 0)
        long = hours_of_service(30)
        self.assertEqual((long["duty_periods"], long["ten_hour_resets"], long["thirty_minute_breaks"]), (3, 2, 2))  # legs of 11, 11 and 8 hours
        self.assertAlmostEqual(long["estimated_trip_hours"], 30 + 1.0 + 20)

    def test_map_page_without_a_trip(self):
        resp = self.client.get("/api/route/map")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="defaults-data"')


class DispatchTests(SimpleTestCase):
    """Fleet dispatch. The routing table is unavailable here, so distances fall
    back to straight-line miles x 1.2 and the tests run offline."""

    def setUp(self):
        cache.clear()
        client = mock.Mock()
        client.table.side_effect = RoutingError("offline")
        patcher = mock.patch("fuelroute.services.dispatch.get_routing_client", return_value=client)
        self.addCleanup(patcher.stop)
        patcher.start()

    def post(self, body):
        return self.client.post("/api/dispatch", body, content_type="application/json")

    BOARD = {
        "trucks": [{"id": "T1", "at": "Nashville, TN"}, {"id": "T2", "at": "Memphis, TN"},
                   {"id": "T3", "at": "Dallas, TX", "home": "Atlanta, GA"}],
        "loads": [{"id": "L1", "pickup": "Huntingdon, TN", "dropoff": "Little Rock, AR"},
                  {"id": "L2", "pickup": "Knoxville, TN", "dropoff": "Louisville, KY"},
                  {"id": "L3", "pickup": "Fort Worth, TX", "dropoff": "Birmingham, AL"}],
    }

    def test_beats_nearest_truck_first(self):
        resp = self.post(self.BOARD)
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        got = {a["load"]: a["truck"] for a in body["assignments"]}
        # Nearest-first sends T1 to Huntingdon and then T2 all the way to Knoxville.
        self.assertEqual(got, {"L1": "T2", "L2": "T1", "L3": "T3"})
        c = body["comparison"]
        self.assertLess(c["optimized"]["empty_miles"], c["nearest_truck"]["empty_miles"])
        self.assertGreater(c["optimized"]["utilization"], c["nearest_truck"]["utilization"])
        self.assertIn("straight-line", body["assumptions"]["distances"])

    def test_backhaul_counts_the_drive_home(self):
        body = self.post(self.BOARD).json()
        t3 = next(a for a in body["assignments"] if a["truck"] == "T3")
        self.assertGreater(t3["empty_back_home_miles"], 0)
        self.assertLess(t3["empty_back_home_miles"], 200)  # Birmingham is close to Atlanta

    def test_load_out_of_reach_is_reported(self):
        body = self.post({"trucks": [{"at": "Seattle, WA"}], "loads": [{"pickup": "Miami, FL", "dropoff": "Tampa, FL"}]}).json()
        self.assertEqual(body["assignments"], [])
        self.assertEqual(len(body["unserved_loads"]), 1)

    def test_uses_one_table_call_when_available(self):
        n = 5  # two trucks + three distinct places in the loads
        client = mock.Mock()
        client.table.return_value = [[0.0 if i == j else 100.0 for j in range(n)] for i in range(n)]
        with mock.patch("fuelroute.services.dispatch.get_routing_client", return_value=client):
            body = self.post({"trucks": [{"at": "Chicago, IL"}, {"at": "Denver, CO"}],
                              "loads": [{"pickup": "Omaha, NE", "dropoff": "Dallas, TX"},
                                        {"pickup": "Dallas, TX", "dropoff": "Chicago, IL"}]}).json()
        self.assertEqual(client.table.call_count, 1)
        self.assertEqual(body["meta"]["external_api_calls"], 1)
        self.assertIn("road miles", body["assumptions"]["distances"])

    def test_bad_input(self):
        self.assertEqual(self.post({"trucks": [], "loads": []}).status_code, 400)
        self.assertEqual(self.post({"trucks": "x"}).status_code, 400)
        self.assertEqual(self.post({"trucks": [{"at": "Nowhereville, ZZ"}], "loads": [{"pickup": "Dallas, TX", "dropoff": "Austin, TX"}]}).status_code, 422)

    def test_fleet_page_renders(self):
        resp = self.client.get("/fleet")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Fleet dispatch")


class HungarianTests(SimpleTestCase):
    def test_matches_brute_force(self):
        import itertools
        import random
        from fuelroute.services.dispatch import hungarian
        rng = random.Random(3)
        for _ in range(200):
            n = rng.randint(1, 6)
            m = [[rng.randint(-50, 100) for _ in range(n)] for _ in range(n)]
            cols = hungarian(m)
            best = min(sum(m[i][p[i]] for i in range(n)) for p in itertools.permutations(range(n)))
            self.assertEqual(sorted(cols), list(range(n)))
            self.assertEqual(sum(m[i][cols[i]] for i in range(n)), best)
