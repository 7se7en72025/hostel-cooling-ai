"""Hourly schedules for one room shared by people who want different things."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from math import inf

from .comfort import fuzzy_vote
from .domain import Action, Conditions, Preference, Room, legal_actions, number
from .physics import step


@dataclass(frozen=True)
class Roommate:
    preference: Preference
    activities: tuple[str, ...]  # study, sleep or away for each forecast hour


@dataclass(frozen=True)
class SharedPlan:
    actions: tuple[Action, ...]
    cost: float
    discomfort: tuple[float, ...]  # each person's total over the forecast
    evaluations: int
    lower_bound: float


def daily_routine(data):
    """Preference and 24 hourly activities from one person's settings.

    data is {"target_c": 27, "sleep": [23, 7], "away": [9, 17]}.
    """
    if not isinstance(data, dict) or set(data) != {"target_c", "sleep", "away"}:
        raise ValueError("each person needs target_c, sleep and away")
    day = ["study"] * 24
    for name in ("sleep", "away"):
        span = data[name]
        if (
            not isinstance(span, (list, tuple))
            or len(span) != 2
            or any(type(h) is not int or not 0 <= h <= 23 for h in span)
        ):
            raise ValueError(f"{name} must be a start and end hour from 0 to 23")
        start, end = span
        # An end before the start runs past midnight. Equal hours mean never.
        for i in range((end - start) % 24):
            day[(start + i) % 24] = name
    return Preference().patched({"target_c": data["target_c"]}), tuple(day)


def shared_actions(c, people, activities):
    """Settings allowed by everyone in the room. The strictest sleeper caps the fan."""
    present = [
        legal_actions(replace(c, activity=a), p.preference)
        for p, a in zip(people, activities, strict=True)
        if a != "away"
    ]
    if not present:
        return legal_actions(replace(c, activity="away"), people[0].preference)
    return min(present, key=len)  # fan limits nest, so the shortest list is shared


def shared_rollout(room, c, people, activities, action, current=Action()):
    """One hour. Returns shared cost, each person's discomfort and the final state."""
    discomfort = [0.0] * len(people)
    shared = 0.0
    energy_weight = sum(p.preference.energy_weight for p in people) / len(people)
    for _ in range(4):
        c, heat = step(room, c, action, people=activities)
        for i, (person, activity) in enumerate(zip(people, activities, strict=True)):
            if activity == "away":
                continue
            p = person.preference
            comfort = fuzzy_vote(replace(c, activity=activity), room, action, p)
            discomfort[i] += (
                comfort["discomfort"]
                + 0.5 * comfort["violation"]
                + p.noise_weight
                * (action.fan / 3) ** 2
                * (1 if activity == "sleep" else 0.15)
                + 0.25 * (p.study_airflow and activity == "study" and action.fan == 0)
            )
        shared += energy_weight * heat["fan_wh"] / 16.25
    shared = shared / 4 + 0.035 * (
        abs(action.fan - current.fan)
        + abs(action.window - current.window)
        + abs(action.curtain - current.curtain)
    )
    return shared, [d / 4 for d in discomfort], c


def shared_plan(
    room: Room,
    forecast: Sequence[Conditions],
    people: Sequence[Roommate],
    current: Action = Action(),
    fairness: float = 0.5,
    beam_width: int = 8,
) -> SharedPlan:
    """Beam search over total discomfort, blended between average and worst-off.

    fairness 0 minimises the roommates' average discomfort. fairness 1 minimises
    the discomfort of whoever is worst off. Energy and switching costs are shared.
    Forecast activity is ignored in favour of each roommate's own activities.
    With one person this has the same objective as planner.plan.
    """
    if not 1 <= len(forecast) <= 24:
        raise ValueError("forecast must cover 1 to 24 hours")
    if not 1 <= len(people) <= 4:
        raise ValueError("a room holds 1 to 4 people")
    if any(len(p.activities) != len(forecast) for p in people):
        raise ValueError("each person needs one activity per forecast hour")
    if type(beam_width) is not int or not 1 <= beam_width <= 256:
        raise ValueError("beam_width must be an integer between 1 and 256")
    fairness = number(fairness, 0, 1, "fairness")

    def score(shared, discomfort):
        average = sum(discomfort) / len(discomfort)
        return shared + (1 - fairness) * average + fairness * max(discomfort)

    beam = [(0.0, 0.0, (0.0,) * len(people), (), forecast[0])]
    evaluations = 0
    discarded_bound = inf
    for hour, row in enumerate(forecast):
        activities = tuple(p.activities[hour] for p in people)
        actions = shared_actions(row, people, activities)
        candidates = []
        for _, shared, discomfort, prefix, state in beam:
            start = replace(row, indoor_c=state.indoor_c, rh=state.rh)
            previous = prefix[-1] if prefix else current
            for action in actions:
                extra, felt, end = shared_rollout(
                    room, start, people, activities, action, previous
                )
                total = shared + extra
                sums = tuple(a + b for a, b in zip(discomfort, felt, strict=True))
                candidates.append(
                    (score(total, sums), total, sums, prefix + (action,), end)
                )
        evaluations += len(candidates)
        candidates.sort(key=lambda candidate: candidate[0])
        # Later hours only add discomfort and cost, and the score never falls when
        # either rises, so the best pruned prefix bounds everything it leads to.
        if len(candidates) > beam_width:
            discarded_bound = min(discarded_bound, candidates[beam_width][0])
        beam = candidates[:beam_width]

    cost, _, discomfort, schedule, _ = beam[0]
    return SharedPlan(
        schedule, cost, discomfort, evaluations, min(cost, discarded_bound)
    )
