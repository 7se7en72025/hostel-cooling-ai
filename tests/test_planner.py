import unittest
from dataclasses import replace
from itertools import product

from hostel_cooling.domain import Action, Conditions, Preference, Room, legal_actions
from hostel_cooling.optimizer import objective
from hostel_cooling.physics import step
from hostel_cooling.planner import plan


class PlannerTests(unittest.TestCase):
    def setUp(self):
        self.room = Room()
        self.preference = Preference()
        self.cool = Conditions(activity="away", outdoor_c=19, solar_w_m2=0)
        self.hot = Conditions(hour=17, rain=True, outdoor_c=36)
        self.forecast = [self.cool, self.hot]

    def test_exhaustive_cost_and_pruning_bound(self):
        options = [legal_actions(row, self.preference) for row in self.forecast]
        scores = {}
        for first, second in product(*options):
            state = self.cool
            for _ in range(4):
                state, _ = step(self.room, state, first)
            start = replace(self.hot, indoor_c=state.indoor_c, rh=state.rh)
            scores[first, second] = objective(
                self.room, self.cool, self.preference, first
            ) + objective(self.room, start, self.preference, second, first)

        exact = plan(self.room, self.forecast, self.preference, beam_width=48)
        self.assertEqual(exact.actions, min(scores, key=scores.get))
        self.assertEqual(exact.cost, min(scores.values()))
        self.assertEqual(exact.optimality_gap, 0)
        self.assertEqual(exact.evaluations, 6 + 48)

        greedy = plan(self.room, self.forecast, self.preference, beam_width=1)
        self.assertEqual(greedy.cost, scores[greedy.actions])
        self.assertLessEqual(greedy.lower_bound, exact.cost)
        self.assertLess(exact.cost, greedy.cost)
        self.assertEqual(greedy.evaluations, 6 + 8)

    def test_precooling_uses_future_occupancy(self):
        empty = replace(self.hot, activity="away")
        idle = plan(self.room, [self.cool, empty], self.preference)
        occupied = plan(self.room, self.forecast, self.preference)
        self.assertEqual(idle.actions[0].window, 0)
        self.assertEqual(occupied.actions[0].window, 1)

    def test_future_indoor_measurements_are_ignored(self):
        altered = replace(self.hot, indoor_c=5, rh=99)
        self.assertEqual(
            plan(self.room, self.forecast, self.preference),
            plan(self.room, [self.cool, altered], self.preference),
        )

    def test_single_hour_respects_current_action(self):
        current = Action(window=1, curtain=1)
        result = plan(self.room, [self.cool], self.preference, current)
        self.assertEqual(result.actions, (current,))
        self.assertEqual(result.cost, 0)

    def test_daily_schedule_is_deterministic_bounded_and_legal(self):
        rows = [
            replace(Conditions(), hour=i % 24, activity=activity, **restriction)
            for i, (activity, restriction) in enumerate(
                product(
                    ("study", "sleep", "away"),
                    ({}, {"rain": True}, {"poor_air": True}, {"window_allowed": False}),
                )
            )
        ] * 2
        result = plan(self.room, rows, self.preference)
        self.assertEqual(result, plan(self.room, rows, self.preference))
        self.assertLessEqual(result.evaluations, 24 + 23 * 8 * 24)
        for row, action in zip(rows, result.actions, strict=True):
            self.assertIn(action, legal_actions(row, self.preference))

    def test_invalid_inputs(self):
        for width in (0, -1, 257, True, 1.5):
            with self.assertRaises(ValueError):
                plan(self.room, self.forecast, self.preference, beam_width=width)
        for rows in ([], [self.cool] * 25):
            with self.assertRaises(ValueError):
                plan(self.room, rows, self.preference)
        for pref in (
            Preference(noise_weight=-1),
            Preference(energy_weight=-1),
            Preference(energy_weight=float("inf")),
            Preference(sleep_max_fan=-1),
        ):
            with self.assertRaises(ValueError):
                plan(self.room, self.forecast, pref)
