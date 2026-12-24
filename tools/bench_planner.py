"""Time the Python and C++ planners, then run a day for many simulated rooms.

    python tools/bench_planner.py --rooms 10000

Synthetic rooms and weather. The fleet uses the planner's own room model and a
perfect forecast, so this measures speed, not energy savings or comfort.
"""

import argparse
import json
import math
import os
import platform
import statistics
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hostel_cooling import native  # noqa: E402
from hostel_cooling.domain import Conditions, Preference, Room  # noqa: E402
from hostel_cooling.planner import plan  # noqa: E402

BEAM = 8


def weather(hour):
    """A dry hot day: 27 to 41 °C, warmest at 15:00."""
    clock = hour % 24
    return Conditions(
        indoor_c=32,
        hour=clock,
        outdoor_c=34 + 7 * math.cos((clock - 15) / 24 * 2 * math.pi),
        solar_w_m2=max(0, 700 * math.sin((clock - 6) / 12 * math.pi)),
        activity="sleep" if clock < 7 else "away" if 9 <= clock < 16 else "study",
    )


def milliseconds(function, repeats):
    times = []
    for _ in range(repeats):
        start = time.perf_counter()
        function()
        times.append(1000 * (time.perf_counter() - start))
    return statistics.median(times)


def fleet(count, horizon):
    rng = np.random.default_rng(417)
    rooms = np.repeat(np.array([native.room_row(Room())], native.ROOM), count)
    rooms["ua_w_k"] = rng.uniform(30, 80, count)
    rooms["capacity_j_k"] = rng.uniform(1.5e6, 3.5e6, count)
    rooms["orientation"] = rng.integers(0, 4, count)
    preferences = np.repeat(
        np.array([native.preference_row(Preference())], native.PREFERENCE), count
    )
    preferences["target_c"] = rng.uniform(25, 30, (count, 1))
    starts = np.repeat(np.array([native.start_row(weather(0))], native.START), count)
    starts["indoor_c"] = rng.uniform(28, 35, count)
    day = np.array([native.hour_row(weather(h)) for h in range(24 + horizon)], native.HOUR)
    return rooms, day, preferences, starts


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rooms", type=int, default=10_000)
    parser.add_argument("--horizon", type=int, default=12, choices=range(1, 25))
    parser.add_argument("--threads", type=int, default=os.cpu_count())
    parser.add_argument("--output", type=Path)
    parser.add_argument("--min-speedup", type=float, default=0, help="fail below this")
    args = parser.parse_args()
    if args.rooms < 1 or not 1 <= args.threads <= 256:
        parser.error("rooms must be positive and threads between 1 and 256")
    horizon = args.horizon

    case = Room(), [weather(8 + h) for h in range(horizon)], Preference()
    assert plan(*case, beam_width=BEAM) == native.plan(*case, beam_width=BEAM)
    python_ms = milliseconds(lambda: plan(*case, beam_width=BEAM), 30)
    native_ms = milliseconds(lambda: native.plan(*case, beam_width=BEAM), 2000)

    rooms, day, preferences, starts = fleet(args.rooms, horizon)

    def window(hour):
        return np.broadcast_to(day[hour : hour + horizon], (args.rooms, horizon))

    hours = np.ascontiguousarray(window(8))
    scaling = {}
    counts = sorted({n for n in (1, 2, 4, 8, 16, args.threads) if n <= args.threads})
    for threads in counts:
        elapsed = milliseconds(
            lambda: native.plan_batch(rooms, hours, preferences, starts, BEAM, threads), 3
        )
        scaling[threads] = round(1000 * args.rooms / elapsed)

    rounds = []
    for hour in range(24):
        began = time.perf_counter()
        schedules, results = native.plan_batch(
            rooms, window(hour), preferences, starts, BEAM, args.threads
        )
        rounds.append(1000 * (time.perf_counter() - began))
        if results["status"].any():
            raise RuntimeError("a simulated room failed")
        starts["indoor_c"] = results["first_hour_c"]
        starts["rh"] = results["first_hour_rh"]
        starts["fan"] = schedules["fan"][:, 0]
        starts["window"] = schedules["half_windows"][:, 0] / 2
        starts["curtain"] = schedules["curtain"][:, 0]

    report = {
        "cpu": platform.processor(),
        "python": platform.python_version(),
        "horizon_hours": horizon,
        "beam_width": BEAM,
        "python_ms_per_plan": round(python_ms, 3),
        "cpp_ms_per_plan": round(native_ms, 4),
        "single_thread_speedup": round(python_ms / native_ms),
        "plans_per_second_by_threads": scaling,
        "fleet_rooms": args.rooms,
        "fleet_plans": 24 * args.rooms,
        "fleet_day_seconds": round(sum(rounds) / 1000, 2),
        "fleet_round_ms_median": round(statistics.median(rounds), 1),
        "fleet_round_ms_max": round(max(rounds), 1),
    }
    print(json.dumps(report, indent=2))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if report["single_thread_speedup"] < args.min_speedup:
        raise SystemExit(f"the C++ planner is less than {args.min_speedup} times faster")


if __name__ == "__main__":
    main()
