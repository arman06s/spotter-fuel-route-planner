from django.test import SimpleTestCase

from fuelroute.services.geo import haversine_miles, in_usa, resample
from fuelroute.services.geocoding import GeocodingError, geocode
from fuelroute.services.stations import Station, StationIndex


class GeoTests(SimpleTestCase):
    def test_haversine_chicago_to_denver(self):
        d = haversine_miles((41.8781, -87.6298), (39.7392, -104.9903))
        self.assertAlmostEqual(d, 920, delta=10)

    def test_resample_spacing(self):
        pts, miles = resample([(40.0, -100.0), (40.0, -99.0)], step_miles=1.0)
        self.assertAlmostEqual(miles[-1], haversine_miles((40.0, -100.0), (40.0, -99.0)), places=3)
        gaps = [b - a for a, b in zip(miles, miles[1:])]
        self.assertTrue(all(g <= 1.0 + 1e-9 for g in gaps))

    def test_usa_bounds(self):
        self.assertTrue(in_usa((41.88, -87.63)))
        self.assertFalse(in_usa((51.5, -0.12)))


class GeocodingTests(SimpleTestCase):
    def test_forms_resolved_locally(self):
        with self.settings(FUEL_ROUTE={**self._cfg(), "ENABLE_NOMINATIM_FALLBACK": False}):
            self.assertEqual(geocode("41.8781,-87.6298").source, "coordinates")
            self.assertEqual(geocode("60601").source, "zip")
            chi = geocode("Chicago, IL")
            self.assertEqual(chi.source, "city")
            self.assertAlmostEqual(chi.lat, 41.88, delta=0.2)
            self.assertEqual(geocode("St. Louis, Missouri").label, "St. Louis, MO")

    def test_unknown_and_foreign_places_rejected(self):
        with self.settings(FUEL_ROUTE={**self._cfg(), "ENABLE_NOMINATIM_FALLBACK": False}):
            with self.assertRaises(GeocodingError):
                geocode("Nowhereville, ZZ")
            with self.assertRaises(GeocodingError):
                geocode("51.5,-0.12")

    @staticmethod
    def _cfg():
        from django.conf import settings
        return dict(settings.FUEL_ROUTE)


class StationIndexTests(SimpleTestCase):
    def test_near_route_finds_only_corridor_stations_with_mile_markers(self):
        stations = [
            Station(1, "On route", "", "A", "KS", 3.1, 39.0, -99.0),
            Station(2, "Five miles off", "", "B", "KS", 3.0, 39.07, -98.5),
            Station(3, "Far away", "", "C", "KS", 2.0, 40.5, -98.0),
        ]
        index = StationIndex(stations)
        pts, miles = resample([(39.0, -100.0), (39.0, -97.0)], step_miles=1.0)
        found = {s.station.opis_id: s for s in index.near_route(pts, miles, corridor_miles=10)}
        self.assertEqual(set(found), {1, 2})
        self.assertAlmostEqual(found[1].mile, 53.7, delta=1.5)
        self.assertAlmostEqual(found[2].offset_miles, 4.8, delta=0.5)
