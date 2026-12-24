"""Compare hourly decisions on one synthetic afternoon and evening."""

import argparse
import json
from dataclasses import replace

from .comfort import fuzzy_vote
from .domain import Action, Conditions, Preference, Room
from .optimizer import objective
from .physics import step
from .planner import plan


def forecast(now, hours):
    """Persist current weather, with a known sunset and occupancy schedule."""
    rows = [now]
    for lead in range(1, hours):
        hour = now.hour + lead
        rows.append(
            replace(
                now,
                hour=hour,
                solar_w_m2=0 if hour >= 18 else now.solar_w_m2,
                activity="away" if hour < 18 else "study",
            )
        )
    return rows


def replay(horizon, beam_width):
    room = Room()
    preference = Preference()
    state = Conditions(indoor_c=29)
    current = Action()
    trace = []
    scores = []
    # Each observation becomes available only at the start of its hour.
    for hour, outdoor, solar in [
        (16, 24, 300),
        (17, 25, 150),
        (18, 32, 0),
        (19, 31, 0),
        (20, 30, 0),
        (21, 29, 0),
    ]:
        now = replace(
            state,
            hour=hour,
            outdoor_c=outdoor,
            solar_w_m2=solar,
            activity="away" if hour < 18 else "study",
        )
        rows = forecast(now, min(horizon, 22 - hour))
        result = plan(room, rows, preference, current, beam_width)
        action = result.actions[0]
        cost = objective(room, now, preference, action, current)
        state = now
        energy = 0
        for _ in range(4):
            state, heat = step(room, state, action)
            energy += heat["fan_wh"]
            if now.activity != "away":
                scores.append(
                    fuzzy_vote(state, room, action, preference)["comfort_score"]
                )
        trace.append(
            {
                "hour": hour,
                "activity": now.activity,
                "outdoor_c": outdoor,
                "indoor_c": now.indoor_c,
                "action": action.dict(),
                "fan_wh": energy,
                "realized_cost": cost,
                "forecast_hours": len(rows),
                "forecast_cost": result.cost,
                "forecast_lower_bound": result.lower_bound,
                "evaluations": result.evaluations,
            }
        )
        current = action

    return {
        "fan_wh": sum(row["fan_wh"] for row in trace),
        "mean_occupied_fuzzy_comfort": sum(scores) / len(scores),
        "realized_cost": sum(row["realized_cost"] for row in trace),
        "evaluations": sum(row["evaluations"] for row in trace),
        "trace": trace,
    }


def compare(horizon=4, beam_width=8):
    if type(horizon) is not int or not 1 <= horizon <= 24:
        raise ValueError("horizon must be 1 to 24 hours")
    return {
        "scope": "One synthetic scenario. Comfort is a modeled proxy. Weather persists "
        "in forecasts except at sunset. Bounds apply to individual forecasts.",
        "horizon": horizon,
        "beam_width": beam_width,
        "exact_one_hour": replay(1, 1),
        "rolling": replay(horizon, beam_width),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--horizon",
        type=int,
        default=4,
        help="hours, capped at remaining scenario length",
    )
    parser.add_argument(
        "--beam-width", type=int, default=8, help="prefixes retained per search level"
    )
    print(json.dumps(compare(**vars(parser.parse_args())), indent=2, allow_nan=False))
