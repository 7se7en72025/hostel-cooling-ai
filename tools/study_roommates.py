"""Compare ways to run one fan for two roommates over 20 real Pilani weeks.

    python tools/study_roommates.py --output build/roommates.json

Weather is real (Open-Meteo, CC BY 4.0). Rooms, people and their reactions are
simulated. The simulated room differs from the controller's room model, reactions
use a different comfort rule from the planner's, and the planner sees only the
current weather plus yesterday's, never the future. Needs the C++ planner.
"""

import argparse
import json
import random
import sys
from dataclasses import replace
from datetime import date, timedelta
from multiprocessing import Pool
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hostel_cooling import native  # noqa: E402
from hostel_cooling.comfort import simulated_response  # noqa: E402
from hostel_cooling.domain import Action, Conditions, Preference, Room  # noqa: E402
from hostel_cooling.physics import step  # noqa: E402
from hostel_cooling.roommates import Roommate  # noqa: E402

HOURS, HORIZON = 168, 12
WEEKS = [date(2026, 3, 1) + timedelta(7 * i) for i in range(11)]
WEEKS += [date(2026, 8, 1) + timedelta(7 * i) for i in range(9)]
SCENARIOS = {  # half the gap between preferred temperatures, second person's bedtime
    "1 °C apart": (0.5, 23),
    "3 °C apart": (1.5, 23),
    "5 °C apart": (2.5, 23),
    "3 °C apart, one sleeps 3 h later": (1.5, 2),
}
POLICIES = ("cooler person only", "warmer person only", "average preference")
POLICIES += ("fairness 0", "fairness 0.5", "fairness 1")


def activity(hour, bedtime):
    clock = hour % 24
    if (clock - bedtime) % 24 < 8:
        return "sleep"
    return "away" if 9 <= clock < 17 else "study"


def weather(week):
    table = json.loads((ROOT / "data/pilani_weather_2026.json").read_text("utf-8"))["hourly"]
    first = table["time"].index(WEEKS[week].isoformat() + "T00:00")

    def quarter(i):
        a, share = first + i // 4, i % 4 / 4

        def mix(name):
            return table[name][a] * (1 - share) + table[name][a + 1] * share

        return Conditions(
            outdoor_c=mix("temperature_2m"),
            outdoor_rh=min(100, max(1, mix("relative_humidity_2m"))),
            solar_w_m2=max(0, mix("shortwave_radiation")),
            wind_ms=min(15, max(0.1, 0.5 * mix("wind_speed_10m"))),
            hour=i % 96 / 4,
            rain=table["precipitation"][a] >= 0.1,
        )

    return [quarter(i) for i in range(4 * HOURS)]


def felt_above_target(c, activity, room, action, person):
    """The simulated person's felt temperature minus their target, without the ±3 vote cap."""
    speed = room.fan_speed_ms[action.fan] + 0.1 * action.window * c.wind_ms
    relief = 1.8 * max(0, speed - 0.1) ** 0.5 if c.indoor_c > 25 else 0
    humid = 0.025 * max(0, c.rh - 55)
    return c.indoor_c - relief + humid - person.preference.target(activity)


def planned_for(policy, people):
    """The people the planner thinks it serves, and its fairness setting."""
    if policy == "cooler person only":
        return [people[0]] * 2, 0
    if policy == "warmer person only":
        return [people[1]] * 2, 0
    if policy == "average preference":
        middle = {
            a: sum(p.preference.target(a) for p in people) / 2 for a in ("study", "sleep")
        }
        return [
            replace(p, preference=replace(p.preference, activity_targets=middle))
            for p in people
        ], 0
    return people, float(policy.split()[1])


def run(job):
    scenario, policy, week = job
    half_gap, bedtime = SCENARIOS[scenario]
    rows = weather(week)
    rooms = json.loads((ROOT / "outputs/study/summary.json").read_text("utf-8"))
    model, actual = Room(**rooms["room"]), Room(**rooms["plant_room"])
    middle = 28 + random.Random(week).choice((-0.5, 0, 0.5))
    people = [
        Roommate(
            Preference(
                target_c=target,
                activity_targets={"study": target, "sleep": target - 0.5},
                study_airflow=True,
            ),
            tuple(activity(h, sleep_at) for h in range(HOURS + HORIZON)),
        )
        for target, sleep_at in ((middle - half_gap, 23), (middle + half_gap, bedtime))
    ]
    assumed, fairness = planned_for(policy, people)
    state, current, energy = replace(rows[0], indoor_c=29, rh=55), Action(), 0
    felt, accepted, excess = ([], []), ([], []), ([], [])
    for hour in range(HOURS):
        now = replace(rows[4 * hour], indoor_c=state.indoor_c, rh=state.rh)
        ahead = [now]
        for h in range(hour + 1, hour + HORIZON):
            # Same hour yesterday. On the first day, current weather continues.
            known = rows[4 * (h - 24)] if h >= 24 else now
            ahead.append(replace(known, hour=h % 24))
        visible = [
            replace(p, activities=p.activities[hour : hour + HORIZON]) for p in assumed
        ]
        current = native.shared_plan(
            model, ahead, visible, current, fairness
        ).actions[0]
        doing = tuple(p.activities[hour] for p in people)
        for quarter in range(4):
            c = replace(rows[4 * hour + quarter], indoor_c=state.indoor_c, rh=state.rh)
            state, heat = step(actual, c, current, people=doing)
            energy += heat["fan_wh"]
            for i, (person, a) in enumerate(zip(people, doing, strict=True)):
                if a != "away":
                    vote, ok = simulated_response(
                        replace(state, activity=a), actual, current, person.preference
                    )
                    felt[i].append(abs(vote) > 1)
                    accepted[i].append(ok)
                    excess[i].append(max(0, felt_above_target(state, a, actual, current, person)))
    discomfort = [100 * float(np.mean(v)) for v in felt]
    acceptance = [100 * float(np.mean(v)) for v in accepted]
    return {
        "scenario": scenario,
        "policy": policy,
        "week": WEEKS[week].isoformat(),
        "fan_wh_day": energy / 7,
        "discomfort": discomfort,
        "acceptance": acceptance,
        "mean_discomfort": sum(discomfort) / 2,
        "worst_discomfort": max(discomfort),
        "discomfort_gap": abs(discomfort[0] - discomfort[1]),
        "mean_acceptance": sum(acceptance) / 2,
        "worst_acceptance": min(acceptance),
        "worst_heat_c": max(float(np.mean(v)) for v in excess),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    jobs = [(s, p, w) for s in SCENARIOS for p in POLICIES for w in range(len(WEEKS))]
    with Pool(args.workers) as pool:
        runs = pool.map(run, jobs, chunksize=4)

    metrics = ("mean_discomfort", "worst_discomfort", "discomfort_gap")
    metrics += ("mean_acceptance", "worst_acceptance", "worst_heat_c", "fan_wh_day")
    picks = np.random.default_rng(417).integers(0, len(WEEKS), (20_000, len(WEEKS)))
    summary = []
    for scenario in SCENARIOS:
        print("\n" + scenario)
        base = [r for r in runs if (r["scenario"], r["policy"]) == (scenario, "average preference")]
        for policy in POLICIES:
            rows = [r for r in runs if (r["scenario"], r["policy"]) == (scenario, policy)]
            entry = {"scenario": scenario, "policy": policy}
            for m in metrics:
                change = np.array([r[m] - b[m] for r, b in zip(rows, base, strict=True)])
                low, high = np.quantile(change[picks].mean(axis=1), (0.025, 0.975))
                entry[m] = {
                    "mean": float(np.mean([r[m] for r in rows])),
                    "change": float(change.mean()),
                    "ci95": [float(low), float(high)],
                }
            summary.append(entry)
            print(
                f"{policy:20}",
                *(
                    "{} {:.1f} ({:+.1f} [{:.1f}, {:.1f}])".format(
                        m, entry[m]["mean"], entry[m]["change"], *entry[m]["ci95"]
                    )
                    for m in metrics
                ),
            )
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps({"summary": summary, "runs": runs}, indent=1) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    main()
