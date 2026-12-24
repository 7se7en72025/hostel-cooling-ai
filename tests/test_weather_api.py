import unittest
from unittest.mock import Mock, patch

from hostel_cooling.domain import Conditions, Preference
from hostel_cooling.server import weather_plan


class WeatherApiTest(unittest.TestCase):
    @patch("hostel_cooling.weather.fetch_forecast")
    def test_local_midnight(self, fetch):
        fetch.return_value = (
            [Conditions(hour=23, rain=True), Conditions(hour=0)],
            ["2026-12-26T23:00", "2026-12-27T00:00"],
            "Asia/Kolkata",
        )
        routine = Mock(side_effect=[{"activity": "study"}, {"activity": "sleep"}])
        data = {
            "latitude": 20,
            "longitude": 75,
            "hours": 2,
            "conditions": {"activity": "auto"},
        }
        rows = weather_plan(data, {}, Preference(), routine)["rows"]
        self.assertEqual(
            [call.args for call in routine.call_args_list], [(23, 5), (0, 6)]
        )
        self.assertEqual(rows[0]["action"]["window"], 0)
        self.assertEqual(rows[1]["activity"], "sleep")
        self.assertLessEqual(rows[1]["action"]["fan"], 1)

    @patch("hostel_cooling.weather.fetch_forecast")
    def test_invalid_length_before_network(self, fetch):
        with self.assertRaises(ValueError):
            weather_plan({"hours": 25}, {}, Preference(), None)
        fetch.assert_not_called()
