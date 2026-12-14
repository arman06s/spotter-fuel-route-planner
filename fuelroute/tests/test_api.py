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
        # Every mile is paid for once: gallons == distance / mpg.
        self.assertAlmostEqual(summary["total_gallons"], dist / 10, delta=0.2)
        self.assertGreaterEqual(summary["number_of_stops"], 2)  # > 500 miles needs at least two purchases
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
        self.assertEqual(body["summary"]["number_of_stops"], 1)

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
