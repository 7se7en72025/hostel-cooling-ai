import unittest
from dataclasses import replace
from itertools import product

from hostel_cooling.domain import Action, Conditions, Preference, Room
from hostel_cooling.physics import step
from hostel_cooling.planner import plan
from hostel_cooling.roommates import (
    Roommate,
    shared_actions,
    shared_plan,
    shared_rollout,
)


def person(target, *activities, **preference):
    return Roommate(Preference(target_c=target, **preference), activities)


class RoommateTests(unittest.TestCase):
    def setUp(self):
        self.room = Room()
        self.warm = Conditions(indoor_c=29, outdoor_c=27, solar_w_m2=100, hour=19)
        self.forecast = [self.warm, replace(self.warm, hour=20, outdoor_c=24)]

    def test_one_person_matches_the_single_planner(self):
        for activities in product(("study", "sleep", "away"), repeat=2):
            rows = [
                replace(row, activity=a)
                for row, a in zip(self.forecast, activities, strict=True)
            ]
            alone = plan(self.room, rows, Preference())
            for fairness in (0, 0.5, 1):
                shared = shared_plan(
                    self.room, rows, [person(28, *activities)], fairness=fairness
                )
                self.assertAlmostEqual(shared.cost, alone.cost, delta=1e-9)
                self.assertEqual(shared.evaluations, alone.evaluations)

    def test_matches_exhaustive_search_and_bound_holds(self):
        people = [person(25, "study", "sleep"), person(31, "study", "study")]
        for fairness in (0, 0.5, 1):
            scores = []
            options = [
                shared_actions(row, people, [p.activities[h] for p in people])
                for h, row in enumerate(self.forecast)
            ]
            for first, second in product(*options):
                one, felt, state = shared_rollout(
                    self.room, self.warm, people, ("study", "study"), first
                )
                start = replace(
                    self.forecast[1], indoor_c=state.indoor_c, rh=state.rh
                )
                two, more, _ = shared_rollout(
                    self.room, start, people, ("sleep", "study"), second, first
                )
                total = [a + b for a, b in zip(felt, more, strict=True)]
                scores.append(
                    one
                    + two
                    + (1 - fairness) * sum(total) / 2
                    + fairness * max(total)
                )
            exact = shared_plan(
                self.room, self.forecast, people, fairness=fairness, beam_width=24
            )
            self.assertAlmostEqual(exact.cost, min(scores), delta=1e-9)
            greedy = shared_plan(
                self.room, self.forecast, people, fairness=fairness, beam_width=1
            )
            self.assertLessEqual(greedy.lower_bound, min(scores) + 1e-9)
            self.assertGreaterEqual(greedy.cost, min(scores) - 1e-9)

    def test_full_fairness_never_leaves_the_worst_off_person_worse(self):
        people = [person(24, "study", "study"), person(32, "study", "study")]
        free = [
            replace(p, preference=replace(p.preference, energy_weight=0))
            for p in people
        ]
        average = shared_plan(self.room, self.forecast, free, fairness=0, beam_width=24)
        fair = shared_plan(self.room, self.forecast, free, fairness=1, beam_width=24)
        # Switching costs are the only other term, at most 0.035 * 5 each hour.
        self.assertLessEqual(max(fair.discomfort), max(average.discomfort) + 0.35)
        self.assertLess(max(fair.discomfort), max(average.discomfort))

    def test_fan_stays_on_in_extreme_heat(self):
        for indoor in (33, 36, 40):
            c = Conditions(indoor_c=indoor, outdoor_c=indoor, solar_w_m2=0, rain=True)
            result = shared_plan(self.room, [c], [person(28, "study")])
            self.assertEqual(result.actions[0].fan, 3, indoor)

    def test_strictest_sleeper_caps_the_fan(self):
        people = [
            person(28, "sleep", sleep_max_fan=2),
            person(28, "sleep", sleep_max_fan=1),
            person(28, "study"),
        ]
        fans = {a.fan for a in shared_actions(self.warm, people, ("sleep",) * 2 + ("study",))}
        self.assertEqual(fans, {0, 1})
        fans = {a.fan for a in shared_actions(self.warm, people, ("away", "away", "study"))}
        self.assertEqual(fans, {0, 1, 2, 3})
        fans = {a.fan for a in shared_actions(self.warm, people, ("away",) * 3)}
        self.assertEqual(fans, {0})

    def test_people_add_heat_and_moisture(self):
        one, _ = step(self.room, self.warm, Action(), people=("study",))
        same, _ = step(self.room, self.warm, Action())
        two, heat = step(self.room, self.warm, Action(), people=("study", "sleep"))
        empty, idle = step(self.room, self.warm, Action(), people=("away", "away"))
        self.assertEqual(one, same)
        self.assertEqual((heat["internal_w"], idle["internal_w"]), (195, 8))
        self.assertGreater(two.indoor_c, one.indoor_c)
        self.assertLess(empty.indoor_c, one.indoor_c)

    def test_invalid_inputs(self):
        one = person(28, "study", "study")
        for people, options in (
            ([], {}),
            ([one] * 5, {}),
            ([person(28, "study")], {}),
            ([one], {"fairness": 1.1}),
            ([one], {"fairness": float("nan")}),
            ([one], {"beam_width": 0}),
            ([person(28, "study", "party")], {}),
        ):
            with self.assertRaises(ValueError):
                shared_plan(self.room, self.forecast, people, **options)


if __name__ == "__main__":
    unittest.main()
