"""Hourly cooling schedules using deterministic beam search."""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from math import inf

from .domain import Action, Conditions, Preference, Room, legal_actions
from .optimizer import rollout


@dataclass(frozen=True)
class Plan:
    actions: tuple[Action, ...]
    cost: float
    evaluations: int
    lower_bound: float

    @property
    def optimality_gap(self) -> float:
        """Maximum possible excess cost over the optimal schedule."""
        return self.cost - self.lower_bound


def plan(
    room: Room,
    forecast: Sequence[Conditions],
    preference: Preference,
    current: Action = Action(),
    beam_width: int = 8,
) -> Plan:
    """Sum hourly objectives, carrying simulated temperature and RH between hours.

    Only the first row supplies indoor measurements. Each row sets the hour,
    outdoor forcing, occupancy and restrictions for four 15-minute steps.
    Equal costs retain legal action order within each retained prefix.
    """
    if not 1 <= len(forecast) <= 24:
        raise ValueError("forecast must cover 1 to 24 hours")
    if type(beam_width) is not int or not 1 <= beam_width <= 256:
        raise ValueError("beam_width must be an integer between 1 and 256")
    preference = preference.patched(
        {
            "energy_weight": preference.energy_weight,
            "noise_weight": preference.noise_weight,
            "sleep_max_fan": preference.sleep_max_fan,
        }
    )

    beam = [(0.0, (), forecast[0])]
    evaluations = 0
    discarded_bound = inf
    for row in forecast:
        actions = legal_actions(row, preference)
        candidates = []
        for cost, prefix, state in beam:
            start = replace(row, indoor_c=state.indoor_c, rh=state.rh)
            previous = prefix[-1] if prefix else current
            for action in actions:
                hourly, end = rollout(room, start, preference, action, previous)
                candidates.append((cost + hourly, prefix + (action,), end))
        evaluations += len(candidates)
        candidates.sort(key=lambda candidate: candidate[0])
        # Every continuation adds nonnegative cost, so the cheapest pruned
        # prefix bounds all complete schedules descending from this layer's cuts.
        if len(candidates) > beam_width:
            discarded_bound = min(discarded_bound, candidates[beam_width][0])
        beam = candidates[:beam_width]

    cost, schedule, _ = beam[0]
    return Plan(schedule, cost, evaluations, min(cost, discarded_bound))
