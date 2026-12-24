"""The C++ planner must agree with the Python reference."""

import os
import random
import unittest
from dataclasses import replace

import numpy as np

from hostel_cooling import native
from hostel_cooling.domain import Action, Conditions, Preference, Room, legal_actions
from hostel_cooling.optimizer import rollout
from hostel_cooling.planner import plan
from hostel_cooling.roommates import Roommate, shared_plan


def random_case(rng, hours):
    """A valid room, forecast, preference, current action and beam width."""
    room = Room(
        area_m2=rng.uniform(4, 100),
        height_m=rng.uniform(2, 5),
        ua_w_k=rng.uniform(1, 500),
        capacity_j_k=rng.uniform(1e5, 5e6),
        window_m2=rng.uniform(0.1, 15),
        glazing_g=rng.uniform(0.05, 1),
        orientation=rng.choice(native.ORIENTATIONS),
        fan_w=tuple(rng.uniform(0, 300) for _ in range(4)),
        fan_speed_ms=tuple(rng.uniform(0, 2) for _ in range(4)),
    )
    # Quarter hours and 24.0 exercise the noon and midnight switches.
    clock = rng.choice((rng.uniform(0, 24), rng.randrange(97) / 4))
    rows = []
    for i in range(hours):
        rows.append(
            Conditions(
                indoor_c=rng.uniform(15, 40),
                rh=rng.uniform(1, 100),
                outdoor_c=rng.uniform(5, 45),
                outdoor_rh=rng.uniform(1, 100),
                solar_w_m2=rng.choice((0, rng.uniform(0, 1400))),
                wind_ms=rng.uniform(0, 15),
                hour=clock if i == 0 else (clock + i) % 24,
                activity=rng.choice(native.ACTIVITIES),
                rain=rng.random() < 0.2,
                poor_air=rng.random() < 0.1,
                window_allowed=rng.random() > 0.1,
            )
        )
    preference = Preference(
        target_c=rng.uniform(20, 34),
        tolerance_c=rng.uniform(0.5, 4),
        sleep_max_fan=rng.randrange(4),
        noise_weight=rng.uniform(0, 3),
        energy_weight=rng.uniform(0, 3),
        study_airflow=rng.random() < 0.5,
        activity_targets=rng.choice(({}, {"study": 24.5}, {"sleep": 27, "away": 30})),
    )
    current = Action(rng.randrange(4), rng.choice((0, 0.5, 1)), rng.randrange(2))
    return room, rows, preference, current, rng.choice((1, 2, 8, 8, 24, 40))


def random_shared_case(rng, hours):
    room, rows, _, current, beam = random_case(rng, hours)
    people = [
        Roommate(
            random_case(rng, 1)[2],
            tuple(rng.choice(native.ACTIVITIES) for _ in range(hours)),
        )
        for _ in range(rng.randint(1, 4))
    ]
    return room, rows, people, current, rng.choice((0, 0.5, 1, rng.random())), beam


def outcome(planner, case):
    try:
        return planner(*case)
    except ValueError:
        return None


def pack(cases):
    return (
        np.array([native.room_row(c[0]) for c in cases], native.ROOM),
        np.array([[native.hour_row(h) for h in c[1]] for c in cases], native.HOUR),
        np.array([native.preference_row(c[2]) for c in cases], native.PREFERENCE),
        np.array([native.start_row(c[1][0], c[3]) for c in cases], native.START),
    )


class NativePlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not native.available():
            if os.environ.get("REQUIRE_NATIVE_PLANNER"):
                raise AssertionError("C++ planner was not built")
            raise unittest.SkipTest("C++ planner is not built")

    def assert_same(self, case):
        expected, actual = outcome(plan, case), outcome(native.plan, case)
        if expected is None:
            self.assertIsNone(actual)
            return False
        self.assertIsNotNone(actual)
        self.assertEqual(actual.actions, expected.actions)
        self.assertEqual(actual.evaluations, expected.evaluations)
        self.assertAlmostEqual(actual.cost, expected.cost, delta=1e-9)
        self.assertAlmostEqual(actual.lower_bound, expected.lower_bound, delta=1e-9)
        return True

    def test_random_cases_match_reference(self):
        rng = random.Random(417)
        solved = 0
        for number in range(150):
            with self.subTest(case=number):
                solved += self.assert_same(random_case(rng, rng.choice((1, 2, 3, 6))))
        self.assertGreater(solved, 75)

    def test_random_shared_rooms_match_reference(self):
        rng = random.Random(425)
        solved = 0
        for number in range(80):
            case = random_shared_case(rng, rng.choice((1, 2, 4)))
            with self.subTest(case=number):
                expected = outcome(shared_plan, case)
                actual = outcome(native.shared_plan, case)
                if expected is None:
                    self.assertIsNone(actual)
                    continue
                solved += 1
                self.assertEqual(actual.actions, expected.actions)
                self.assertEqual(actual.evaluations, expected.evaluations)
                np.testing.assert_allclose(
                    (actual.cost, actual.lower_bound, *actual.discomfort),
                    (expected.cost, expected.lower_bound, *expected.discomfort),
                    rtol=0,
                    atol=1e-9,
                )
        self.assertGreater(solved, 40)

    def test_shared_batch_rejects_bad_people(self):
        people = np.array([[native.preference_row(Preference())] * 2] * 3, native.PREFERENCE)
        arrays = [
            np.array([native.room_row(Room())] * 3, native.ROOM),
            np.array([[native.hour_row(Conditions())] * 2] * 3, native.HOUR),
            people,
            np.zeros((3, 2, 2), np.int64),
            np.array([native.start_row(Conditions())] * 3, native.START),
        ]
        people["tolerance_c"][0, 1] = np.nan
        arrays[3][2, 1, 1] = 3
        _, discomfort, results = native.plan_shared_batch(*arrays)
        self.assertEqual(results["status"].tolist(), [1, 0, 1])
        self.assertEqual(np.isnan(discomfort).all(axis=1).tolist(), [True, False, True])
        for fairness in (-0.1, 1.1, float("nan")):
            with self.assertRaises(ValueError):
                native.plan_shared_batch(*arrays, fairness=fairness)
        arrays[3] = arrays[3][:, :, :1]
        with self.assertRaises(ValueError):
            native.plan_shared_batch(*arrays)

    def test_full_day_matches_reference(self):
        rng = random.Random(423)
        rows = [
            Conditions(
                hour=i,
                outdoor_c=33 + 5 * np.sin((i - 9) / 24 * 2 * np.pi),
                solar_w_m2=600 if 8 < i < 17 else 0,
                activity="sleep" if i < 7 else rng.choice(("study", "away")),
            )
            for i in range(24)
        ]
        self.assertTrue(self.assert_same((Room(), rows, Preference(), Action(), 8)))

    def test_runaway_temperature_is_an_error_in_both(self):
        room = Room(ua_w_k=1, capacity_j_k=100_000, area_m2=4, height_m=2)
        hot = [Conditions(indoor_c=49, outdoor_c=55, solar_w_m2=1400, rain=True)]
        case = (room, hot, Preference(), Action(), 8)
        self.assertIsNone(outcome(plan, case))
        with self.assertRaisesRegex(ValueError, "indoor temperature"):
            native.plan(*case)

    def test_batch_isolates_bad_rooms_and_ignores_thread_count(self):
        rng = random.Random(7)
        rows = [replace(Conditions(), hour=h) for h in range(14, 20)]
        cases = [
            (Room(ua_w_k=rng.uniform(30, 80)), rows, Preference(), Action())
            for _ in range(100)
        ]
        arrays = pack(cases)
        rooms, hours, preferences, starts = arrays
        clean, _ = native.plan_batch(*arrays, threads=1)
        starts["indoor_c"][3] = np.nan
        hours["wind_ms"][17, 5] = 1e9
        hours["activity"][20, 0] = 9
        rooms["orientation"][40] = -1
        preferences["sleep_max_fan"][60] = 99
        starts["fan"][99] = 4
        bad = [3, 17, 20, 40, 60, 99]
        one, results = native.plan_batch(*arrays, threads=1)
        many, parallel = native.plan_batch(*arrays, threads=8)
        self.assertEqual(np.flatnonzero(results["status"]).tolist(), bad)
        good = np.setdiff1d(np.arange(100), bad)
        self.assertTrue((one[good] == clean[good]).all())
        self.assertTrue((one == many).all())
        self.assertEqual(results.tobytes(), parallel.tobytes())

    def test_schedules_are_legal_and_first_hour_state_matches(self):
        rng = random.Random(11)
        rows = [replace(Conditions(), hour=20, activity="sleep"), Conditions(rain=True)]
        cases = [
            (Room(ua_w_k=rng.uniform(30, 80)), rows, Preference(), Action(2, 1, 0))
            for _ in range(20)
        ]
        schedules, results = native.plan_batch(*pack(cases))
        for (room, rows, preference, current), schedule, result in zip(
            cases, schedules, results, strict=True
        ):
            actions = [
                Action(int(a["fan"]), int(a["half_windows"]) / 2, int(a["curtain"]))
                for a in schedule
            ]
            for row, action in zip(rows, actions, strict=True):
                self.assertIn(action, legal_actions(row, preference))
            _, end = rollout(room, rows[0], preference, actions[0], current)
            self.assertAlmostEqual(result["first_hour_c"], end.indoor_c, delta=1e-9)
            self.assertAlmostEqual(result["first_hour_rh"], end.rh, delta=1e-9)

    def test_invalid_calls(self):
        with self.assertRaises(ValueError):
            native.plan(Room(), [], Preference())
        for width in (0, 257, True, 1.5):
            with self.assertRaises(ValueError):
                native.plan(Room(), [Conditions()], Preference(), beam_width=width)
        rooms, hours, preferences, starts = pack(
            [(Room(), [Conditions()], Preference(), Action())] * 2
        )
        with self.assertRaises(ValueError):
            native.plan_batch(rooms[:1], hours, preferences, starts)
        with self.assertRaises(ValueError):
            native.plan_batch(rooms, hours[:, :0], preferences, starts)


if __name__ == "__main__":
    unittest.main()
