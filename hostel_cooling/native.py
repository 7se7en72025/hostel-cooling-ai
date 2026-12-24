"""Optional C++ planner. Same schedules as planner.py, for large batches.

Build it once with a C++17 compiler and CMake:

    cmake -S native -B build/native
    cmake --build build/native --config Release
"""

import ctypes
import os
import sys
from pathlib import Path

import numpy as np

from .domain import Action
from .planner import Plan

ORIENTATIONS = ("north", "south", "east", "west")
ACTIVITIES = ("study", "sleep", "away")
ERRORS = {
    1: "input outside the supported range",
    2: "predicted indoor temperature left 5 to 50 °C",
    3: "out of memory",
}

# These layouts mirror the structs in native/planner.cpp.
ROOM = np.dtype(
    [
        (name, "f8")
        for name in (
            "area_m2",
            "height_m",
            "ua_w_k",
            "capacity_j_k",
            "window_m2",
            "glazing_g",
        )
    ]
    + [("fan_w", "f8", 4), ("fan_speed_ms", "f8", 4), ("orientation", "i8")]
)
HOUR = np.dtype(
    [
        (name, "f8")
        for name in ("outdoor_c", "outdoor_rh", "solar_w_m2", "wind_ms", "hour")
    ]
    + [("activity", "i8"), ("window_blocked", "i8")]
)
PREFERENCE = np.dtype(
    [
        ("target_c", "f8", 3),
        ("tolerance_c", "f8"),
        ("noise_weight", "f8"),
        ("energy_weight", "f8"),
        ("sleep_max_fan", "i8"),
        ("study_airflow", "i8"),
    ]
)
START = np.dtype(
    [
        ("indoor_c", "f8"),
        ("rh", "f8"),
        ("fan", "i8"),
        ("window", "f8"),
        ("curtain", "i8"),
    ]
)
SCHEDULE = np.dtype([("fan", "i4"), ("half_windows", "i4"), ("curtain", "i4")])
RESULT = np.dtype(
    [
        ("cost", "f8"),
        ("lower_bound", "f8"),
        ("first_hour_c", "f8"),
        ("first_hour_rh", "f8"),
        ("evaluations", "i8"),
        ("status", "i8"),
    ]
)

_suffix = {"win32": ".dll", "darwin": ".dylib"}.get(sys.platform, ".so")
LIBRARY = Path(__file__).with_name("_planner" + _suffix)
_library = None


def available():
    return LIBRARY.is_file()


def _load():
    global _library
    if _library is None:
        if not available():
            raise RuntimeError("C++ planner is not built. See hostel_cooling/native.py")
        library = ctypes.CDLL(str(LIBRARY))
        library.hostel_planner_abi.restype = ctypes.c_int64
        if library.hostel_planner_abi() != 1:
            raise RuntimeError("C++ planner is out of date. Build it again")
        library.hostel_plan_batch.restype = ctypes.c_int64
        library.hostel_plan_batch.argtypes = (
            [ctypes.c_void_p] * 4 + [ctypes.c_int64] * 4 + [ctypes.c_void_p] * 2
        )
        _library = library
    return _library


def room_row(room):
    return (
        room.area_m2,
        room.height_m,
        room.ua_w_k,
        room.capacity_j_k,
        room.window_m2,
        room.glazing_g,
        room.fan_w,
        room.fan_speed_ms,
        ORIENTATIONS.index(room.orientation),
    )


def hour_row(c):
    blocked = c.rain or c.poor_air or not c.window_allowed
    return (
        c.outdoor_c,
        c.outdoor_rh,
        c.solar_w_m2,
        c.wind_ms,
        c.hour,
        ACTIVITIES.index(c.activity),
        blocked,
    )


def preference_row(p):
    return (
        [p.target(activity) for activity in ACTIVITIES],
        p.tolerance_c,
        p.noise_weight,
        p.energy_weight,
        p.sleep_max_fan,
        p.study_airflow,
    )


def start_row(c, current=Action()):
    return c.indoor_c, c.rh, current.fan, current.window, current.curtain


def plan_batch(rooms, hours, preferences, starts, beam_width=8, threads=None):
    """Plan many rooms. Returns (schedules, results), one row per room.

    hours has shape (rooms, horizon). A room with bad data gets a nonzero
    results["status"] (see ERRORS) and does not stop the others.
    """
    rooms = np.ascontiguousarray(rooms, ROOM)
    hours = np.ascontiguousarray(hours, HOUR)
    preferences = np.ascontiguousarray(preferences, PREFERENCE)
    starts = np.ascontiguousarray(starts, START)
    count = len(rooms)
    if hours.ndim != 2 or any(
        shape != (count,)
        for shape in (rooms.shape, hours.shape[:1], preferences.shape, starts.shape)
    ):
        raise ValueError("arrays must describe the same number of rooms")
    schedules = np.zeros(hours.shape, SCHEDULE)
    results = np.zeros(count, RESULT)
    if _load().hostel_plan_batch(
        rooms.ctypes.data,
        hours.ctypes.data,
        preferences.ctypes.data,
        starts.ctypes.data,
        count,
        hours.shape[1],
        beam_width,
        threads or os.cpu_count() or 1,
        schedules.ctypes.data,
        results.ctypes.data,
    ):
        raise ValueError("horizon, beam_width or threads is out of range")
    return schedules, results


def plan(room, forecast, preference, current=Action(), beam_width=8):
    """Drop-in replacement for planner.plan."""
    if not 1 <= len(forecast) <= 24:
        raise ValueError("forecast must cover 1 to 24 hours")
    if type(beam_width) is not int or not 1 <= beam_width <= 256:
        raise ValueError("beam_width must be an integer between 1 and 256")
    schedules, results = plan_batch(
        np.array([room_row(room)], ROOM),
        np.array([[hour_row(c) for c in forecast]], HOUR),
        np.array([preference_row(preference)], PREFERENCE),
        np.array([start_row(forecast[0], current)], START),
        beam_width,
        threads=1,
    )
    result = results[0]
    if result["status"]:
        raise ValueError(ERRORS[int(result["status"])])
    return Plan(
        tuple(
            Action(int(a["fan"]), int(a["half_windows"]) / 2, int(a["curtain"]))
            for a in schedules[0]
        ),
        float(result["cost"]),
        int(result["evaluations"]),
        float(result["lower_bound"]),
    )
