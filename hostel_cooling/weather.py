"""Open-Meteo hourly weather and geocoding."""

import json
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import urlencode
from urllib.request import urlopen

from .domain import number


# Assumed ratio of wind at a hostel window to open-ground wind at 10 m.
SHELTER = 0.5
MAX_WIND_MS = 15  # upper limit accepted by Conditions


class WeatherError(ValueError):
    pass


def _request(url, **params):
    try:
        with urlopen(url + "?" + urlencode(params), timeout=8) as response:
            return json.load(response)
    except (OSError, ValueError) as exc:
        raise WeatherError("Could not retrieve Open-Meteo data") from exc


def search_places(query):
    if not isinstance(query, str) or len(query.strip()) < 2 or len(query) > 100:
        raise WeatherError("Enter a city name")
    data = _request(
        "https://geocoding-api.open-meteo.com/v1/search", name=query.strip(), count=5
    )
    try:
        return [
            dict(
                label=", ".join(
                    filter(
                        None, (item["name"], item.get("admin1"), item.get("country"))
                    )
                ),
                latitude=number(item["latitude"], -90, 90, "latitude"),
                longitude=number(item["longitude"], -180, 180, "longitude"),
            )
            for item in data.get("results", [])
        ]
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise WeatherError("Invalid place data") from exc


def fetch_forecast(latitude, longitude, conditions, hours):
    if type(hours) is not int or not 1 <= hours <= 24:
        raise WeatherError("Expected 1 to 24 hours")
    try:
        data = _request(
            "https://api.open-meteo.com/v1/forecast",
            latitude=number(latitude, -90, 90, "latitude"),
            longitude=number(longitude, -180, 180, "longitude"),
            timezone="auto",
            forecast_days=3,
            timeformat="unixtime",
            wind_speed_unit="ms",
            hourly="temperature_2m,relative_humidity_2m,wind_speed_10m,precipitation,shortwave_radiation",
        )
        zone = data["timezone"]
        if not isinstance(zone, str) or not zone:
            raise ValueError("Missing timezone")
        try:
            local = ZoneInfo(zone)
        except ZoneInfoNotFoundError:
            # Some Windows installs lack IANA data. Use the current offset
            # throughout the forecast in that case, including across DST.
            offset = number(data["utc_offset_seconds"], -43200, 50400, "UTC offset")
            local = timezone(timedelta(seconds=offset))
        start = int(
            datetime.now(local).replace(minute=0, second=0, microsecond=0).timestamp()
        )
        hourly = data["hourly"]
        stamps = hourly["time"]
        if not isinstance(stamps, list) or any(type(t) is not int for t in stamps):
            raise ValueError("Expected Unix timestamps")
        if start not in stamps:
            raise ValueError("Missing current local hour")
        index = stamps.index(start)
        if stamps[index : index + hours + 1] != [
            start + 3600 * i for i in range(hours + 1)
        ]:
            raise ValueError("Incomplete hourly coverage")
        times = [
            datetime.fromtimestamp(t, local) for t in stamps[index : index + hours]
        ]
        rows = []
        for i in range(index, index + hours):
            # Accumulation and mean radiation refer to the preceding hour.
            wet = number(hourly["precipitation"][i + 1], 0, 10000, "precipitation") > 0
            rows.append(
                replace(
                    conditions,
                    hour=times[i - index].hour,
                    outdoor_c=hourly["temperature_2m"][i],
                    outdoor_rh=hourly["relative_humidity_2m"][i],
                    wind_ms=min(
                        MAX_WIND_MS,
                        SHELTER * number(hourly["wind_speed_10m"][i], 0, 120, "wind"),
                    ),
                    solar_w_m2=hourly["shortwave_radiation"][i + 1],
                    rain=conditions.rain or wet,
                )
            )
        return rows, [t.isoformat(timespec="minutes") for t in times], zone
    except WeatherError:
        raise
    except (
        AttributeError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        OverflowError,
        ZoneInfoNotFoundError,
        OSError,
    ) as exc:
        raise WeatherError(f"Invalid forecast: {exc}") from exc
