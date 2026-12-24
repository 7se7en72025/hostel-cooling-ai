import unittest
from unittest.mock import patch
from datetime import datetime, timezone

from hostel_cooling.domain import Conditions
from hostel_cooling.weather import fetch_forecast, search_places, WeatherError


class WeatherTests(unittest.TestCase):
    @patch("hostel_cooling.weather._request")
    def test_place(self, request):
        request.return_value = {
            "results": [dict(name="Pilani", country="India", latitude=28, longitude=75)]
        }
        self.assertEqual(search_places("Pilani")[0]["label"], "Pilani, India")

    @patch("hostel_cooling.weather._request")
    @patch("hostel_cooling.weather.datetime", wraps=datetime)
    def test_india(self, clock, request):
        clock.now.side_effect = lambda tz: datetime(
            2026, 12, 24, 18, 45, tzinfo=timezone.utc
        ).astimezone(tz)
        data = dict(
            time=[1798137000, 1798140600],
            temperature_2m=[21, 22],
            relative_humidity_2m=[55, 60],
            wind_speed_10m=[2, 3],
            precipitation=[0, 1],
            shortwave_radiation=[8, 0],
        )
        request.return_value = dict(
            timezone="Asia/Kolkata", utc_offset_seconds=19800, hourly=data
        )
        c = Conditions(activity="sleep", poor_air=True)
        rows, times, zone = fetch_forecast(28, 75, c, 1)
        self.assertEqual(times, ["2026-12-25T00:00+05:30"])
        self.assertEqual(
            rows,
            [
                Conditions(
                    activity="sleep",
                    poor_air=True,
                    hour=0,
                    outdoor_c=21,
                    outdoor_rh=55,
                    wind_ms=1,
                    rain=True,
                    solar_w_m2=0,
                )
            ],
        )
        for wind, expected in ((16, 8), (40, 15)):
            data["wind_speed_10m"][0] = wind
            self.assertEqual(fetch_forecast(28, 75, c, 1)[0][0].wind_ms, expected)
        for wind in (None, -1, 121, float("nan")):
            data["wind_speed_10m"][0] = wind
            with self.assertRaises(WeatherError):
                fetch_forecast(28, 75, c, 1)
        with self.assertRaises(WeatherError):
            fetch_forecast(28, 75, c, 2)

    @patch("hostel_cooling.weather._request")
    @patch("hostel_cooling.weather.datetime", wraps=datetime)
    def test_dst(self, clock, request):
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo("America/New_York")
        except ZoneInfoNotFoundError:
            self.skipTest("No IANA data")
        clock.now.side_effect = lambda tz: datetime(
            2026, 3, 8, 6, 20, tzinfo=timezone.utc
        ).astimezone(tz)
        start = int(datetime(2026, 3, 8, 6, tzinfo=timezone.utc).timestamp())
        data = dict(
            time=[start, start + 3600, start + 7200],
            temperature_2m=[21] * 3,
            relative_humidity_2m=[55] * 3,
            wind_speed_10m=[2] * 3,
            precipitation=[0] * 3,
            shortwave_radiation=[0] * 3,
        )
        request.return_value = dict(timezone="America/New_York", hourly=data)
        rows, times, _ = fetch_forecast(40, -74, Conditions(), 2)
        self.assertEqual(times, ["2026-03-08T01:00-05:00", "2026-03-08T03:00-04:00"])
        self.assertEqual([row.hour for row in rows], [1, 3])
        for stamps in ([start + 3600], [start, start + 7200], None):
            data["time"] = stamps
            with self.assertRaises(WeatherError):
                fetch_forecast(40, -74, Conditions(), 1)

    def test_long_query(self):
        with self.assertRaises(WeatherError):
            search_places("a" * 101)
