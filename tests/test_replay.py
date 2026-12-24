import unittest

from hostel_cooling.domain import Conditions
from hostel_cooling.replay import compare, forecast


class ReplayTest(unittest.TestCase):
    def test_weather_persistence_at_return(self):
        now = Conditions(hour=17, outdoor_c=25, activity="away")
        observed, predicted = forecast(now, 2)
        self.assertEqual(observed, now)
        self.assertEqual(predicted.outdoor_c, 25)
        self.assertEqual(predicted.activity, "study")
        self.assertEqual(predicted.solar_w_m2, 0)

    def test_single_hour_matches_exhaustive_controller(self):
        report = compare(horizon=1)
        self.assertEqual(report["rolling"], report["exact_one_hour"])
        for row in report["rolling"]["trace"]:
            self.assertAlmostEqual(row["forecast_cost"], row["realized_cost"])
            self.assertEqual(row["forecast_lower_bound"], row["forecast_cost"])

    def test_rolling_replay(self):
        report = compare()
        rolling = report["rolling"]
        baseline = report["exact_one_hour"]
        self.assertEqual(
            [r["forecast_hours"] for r in rolling["trace"]], [4, 4, 4, 3, 2, 1]
        )
        self.assertGreater(rolling["evaluations"], baseline["evaluations"])
        self.assertLess(rolling["realized_cost"], baseline["realized_cost"])
        self.assertEqual(rolling["fan_wh"], sum(r["fan_wh"] for r in rolling["trace"]))
