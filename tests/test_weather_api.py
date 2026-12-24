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
    def test_roommates_follow_their_own_hours(self, fetch):
        hours = [21, 22, 23, 0]
        fetch.return_value = (
            [Conditions(hour=h, outdoor_c=30, solar_w_m2=0) for h in hours],
            [f"2026-12-26T{h:02}:00" for h in hours],
            "Asia/Kolkata",
        )
        early = {"target_c": 26, "sleep": [22, 6], "away": [9, 17]}
        late = {"target_c": 29, "sleep": [2, 9], "away": [20, 23]}
        data = {
            "latitude": 20,
            "longitude": 75,
            "hours": 4,
            "conditions": {"activity": "auto", "indoor_c": 31},
            "people": [early, late],
        }
        rows = weather_plan(data, {}, Preference(), None)["rows"]
        self.assertEqual(
            [[p["activity"] for p in row["people"]] for row in rows],
            [["study", "away"], ["sleep", "away"], ["sleep", "study"]] + [["sleep", "study"]],
        )
        self.assertIsNone(rows[0]["people"][1]["too_warm_c"])
        for row in rows[1:]:
            self.assertLessEqual(row["action"]["fan"], 1)  # someone is asleep
        both = rows[2]["people"]
        self.assertGreater(both[0]["too_warm_c"], both[1]["too_warm_c"])

        fetch.reset_mock()
        for people in (
            [early],
            [early] * 5,
            "two",
            [early, {**late, "sleep": [2, 24]}],
            [early, {**late, "away": [1.5, 3]}],
            [early, {**late, "target_c": 50}],
            [early, {**late, "admin": True}],
            [early, {"target_c": 27}],
        ):
            with self.subTest(people=people), self.assertRaises(ValueError):
                weather_plan({**data, "people": people}, {}, Preference(), None)
        fetch.assert_not_called()

    @patch("hostel_cooling.weather.fetch_forecast")
    def test_invalid_length_before_network(self, fetch):
        with self.assertRaises(ValueError):
            weather_plan({"hours": 25}, {}, Preference(), None)
        fetch.assert_not_called()
