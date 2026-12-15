"""Rest-stop placement under the simplified hours-of-service rules."""
from django.test import SimpleTestCase

from fuelroute.services import hos
from fuelroute.services.hos import Spot, plan_rest_stops, timeline

MPH = 60.0


def trucks_every(miles, until):
    return [Spot(float(m), f"T{m}") for m in range(miles, int(until), miles)]


class RestStopTests(SimpleTestCase):
    def test_short_trip_needs_no_rest(self):
        self.assertEqual(plan_rest_stops(420, 420 / MPH, [], trucks_every(20, 420)), [])

    def test_break_before_eight_hours_and_reset_before_eleven(self):
        route = 1500.0
        rests = plan_rest_stops(route, route / MPH, [], trucks_every(25, route))
        kinds = [r.kind for r in rests]
        self.assertEqual(kinds[:2], ["break", "reset"])
        self.assertLessEqual(rests[0].mile, 8 * MPH)
        self.assertGreater(rests[0].mile, 8 * MPH - 25)  # the last stop in reach, not an early one
        self.assertLessEqual(rests[1].mile, 11 * MPH)
        # No stretch of driving between rests is longer than the rules allow.
        marks = [0.0] + [r.mile for r in rests] + [route]
        self.assertTrue(all(b - a <= 8 * MPH + 1e-6 for a, b in zip(marks, marks[1:])))
        period = 0.0
        for r in rests:
            self.assertLessEqual(r.mile - period, 11 * MPH + 1e-6)
            if r.kind == "reset":
                period = r.mile

    def test_fuel_stop_near_the_deadline_doubles_as_the_break(self):
        fuel = [Spot(430.0, "F1")]
        rests = plan_rest_stops(640, 640 / MPH, fuel, trucks_every(20, 640))
        self.assertEqual(len(rests), 1)
        self.assertEqual((rests[0].kind, rests[0].mile, rests[0].at_fuel_stop), ("break", 430.0, True))

    def test_fuel_stop_too_early_is_not_used_as_the_break(self):
        rests = plan_rest_stops(700, 700 / MPH, [Spot(100.0, "F1")], trucks_every(20, 700))
        self.assertFalse(rests[0].at_fuel_stop)
        self.assertEqual(rests[0].mile, 480.0)

    def test_no_truck_stop_in_reach_rests_at_the_deadline(self):
        rests = plan_rest_stops(700, 700 / MPH, [], [])
        self.assertEqual((rests[0].mile, rests[0].ref), (480.0, None))

    def test_timeline_counts_fuel_breaks_and_resets(self):
        rests = [hos.RestStop("break", 450.0, 480.0, "F", True), hos.RestStop("reset", 640.0, 660.0, "T", False)]
        fuel_eta, rest_eta, total = timeline(1000 / MPH, 1000.0, [120.0, 450.0], rests)
        self.assertAlmostEqual(fuel_eta[0], 2.0)
        self.assertAlmostEqual(fuel_eta[1], 7.5 + hos.FUEL_DWELL_H)  # the break absorbs this fuel stop
        self.assertAlmostEqual(rest_eta[1], 640 / MPH + hos.FUEL_DWELL_H + hos.BREAK_H)
        self.assertAlmostEqual(total, 1000 / MPH + hos.FUEL_DWELL_H + hos.BREAK_H + hos.RESET_H)
