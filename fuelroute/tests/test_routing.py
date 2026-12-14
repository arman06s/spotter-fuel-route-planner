from unittest import mock

from django.test import SimpleTestCase

from fuelroute.services.routing import OSRMClient, RoutingError

OSRM_OK = {
    "code": "Ok",
    "routes": [{
        "geometry": {"type": "LineString", "coordinates": [[-87.63, 41.88], [-90.58, 41.52], [-104.99, 39.74]]},
        "distance": 1609344.0,
        "duration": 36000.0,
    }],
}


class OSRMClientTests(SimpleTestCase):
    def _client(self, status=200, body=None, exc=None):
        client = OSRMClient(base_url="https://osrm.test")
        resp = mock.Mock(status_code=status)
        resp.json.return_value = body
        client.session.get = mock.Mock(side_effect=exc, return_value=resp)
        return client

    def test_parses_route_and_makes_one_call(self):
        client = self._client(body=OSRM_OK)
        route = client.route((41.88, -87.63), (39.74, -104.99))
        self.assertEqual(client.session.get.call_count, 1)
        url = client.session.get.call_args.args[0]
        self.assertEqual(url, "https://osrm.test/route/v1/driving/-87.630000,41.880000;-104.990000,39.740000")
        self.assertEqual(route.points[0], (41.88, -87.63))  # flipped to (lat, lng)
        self.assertAlmostEqual(route.distance_miles, 1000.0)
        self.assertAlmostEqual(route.duration_hours, 10.0)

    def test_no_route(self):
        with self.assertRaises(RoutingError):
            self._client(body={"code": "NoRoute", "routes": []}).route((0, 0), (1, 1))

    def test_http_error(self):
        with self.assertRaises(RoutingError):
            self._client(status=429, body={}).route((0, 0), (1, 1))

    def test_network_error(self):
        import requests
        with self.assertRaises(RoutingError):
            self._client(exc=requests.ConnectionError("boom")).route((0, 0), (1, 1))
