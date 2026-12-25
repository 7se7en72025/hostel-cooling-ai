"""The room service must keep every acknowledged reading and never act on bad data."""

import asyncio
import json
import os
import random
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from hostel_cooling import native
from hostel_cooling.domain import Conditions, Room
from hostel_cooling.fleet import (
    Fleet,
    Link,
    RoomProfile,
    RoomState,
    SiteWeather,
    follow_weather,
    room_token,
)
from hostel_cooling.journal import Journal, JournalError
from hostel_cooling.room_agent import RoomAgent
from hostel_cooling.roommates import Roommate, daily_routine, shared_plan
from tools.load_fleet import kill_server, start_server

NOON = 1_782_100_800 // 86400 * 86400 + 12 * 3600
PEOPLE = [{"target_c": 27, "sleep": [23, 7], "away": [9, 11]}]


def recovered(folder):
    journal = Journal(folder)
    try:
        return list(journal.recover()), journal.recovered
    finally:
        journal.close()


class JournalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def write(self, *batches):
        journal = Journal(self.folder)
        list(journal.recover())
        for batch in batches:
            journal.append(batch)
        journal.close()
        return self.folder / "log-00000000.jsonl"

    def test_crash_at_every_byte_keeps_whole_batches_only(self):
        batches = [[["a", 1], ["b", 2]], [["a", 3]], [["ü", 4], ["b", 5]]]
        path = self.write(*batches)
        data = path.read_bytes()
        ends = [i + 1 for i, byte in enumerate(data) if byte == 10]
        for cut in range(len(data) + 1):
            path.write_bytes(data[:cut])
            whole = sum(end <= cut for end in ends)
            items, info = recovered(self.folder)
            expected = [record for batch in batches[:whole] for record in batch]
            self.assertEqual(items, [None, *expected], cut)
            # The torn part is gone, so new batches follow the last good one.
            self.assertEqual(path.stat().st_size, ([0] + ends)[whole])
            self.assertEqual(info["torn_bytes"], cut - ([0] + ends)[whole])

    def test_recovery_syncs_what_it_read(self):
        """Found by tools/simulate_faults.py: a second power cut lost a reading that
        had been read back from memory and confirmed, but never reached the disk."""
        self.write([["a", 1]])
        with patch("hostel_cooling.journal.os.fsync") as fsync:
            journal = Journal(self.folder)
            self.assertEqual(list(journal.recover()), [None, ["a", 1]])
            journal.close()
        self.assertTrue(fsync.called)

    def test_damage_that_a_crash_cannot_cause_is_refused(self):
        path = self.write([["a", 1]], [["a", 2]], [["a", 3]])
        data = bytearray(path.read_bytes())
        data[12] ^= 1
        path.write_bytes(data)
        with self.assertRaisesRegex(JournalError, "damaged at byte 0"):
            recovered(self.folder)
        self.assertEqual(path.read_bytes(), data)

    def test_compaction_survives_a_crash_at_each_step(self):
        for step in ("fsync", "replace", "unlink", None):
            with self.subTest(step), tempfile.TemporaryDirectory() as folder:
                journal = Journal(folder)
                list(journal.recover())
                journal.append([["a", 1], ["a", 2]])
                target = {
                    "fsync": "hostel_cooling.journal.os.fsync",
                    "replace": "hostel_cooling.journal.os.replace",
                    "unlink": "pathlib.Path.unlink",
                }.get(step)
                if step:
                    with patch(target, side_effect=OSError("power cut")):
                        with self.assertRaises(OSError):
                            journal.compact({"a": 2})
                else:
                    journal.compact({"a": 2})
                    journal.append([["a", 3]])
                journal.close()
                items, _ = recovered(folder)
                if step in ("fsync", "replace"):
                    self.assertEqual(items, [None, ["a", 1], ["a", 2]])
                else:
                    self.assertEqual(items, [{"a": 2}] + [["a", 3]] * (not step))
                    self.assertEqual(len(list(Path(folder).glob("log-*"))), 1)

    def test_one_server_per_folder(self):
        first = Journal(self.folder)
        list(first.recover())
        first.append([["a", 1]])
        with self.assertRaisesRegex(JournalError, "another server"):
            recovered(self.folder)
        first.append([["a", 2]])
        first.close()
        self.assertEqual(recovered(self.folder)[0], [None, ["a", 1], ["a", 2]])

    def test_missing_log_is_refused(self):
        journal = Journal(self.folder)
        list(journal.recover())
        journal.append([["a", 1]])
        journal.compact({"a": 1})
        journal.close()
        (self.folder / "log-00000001.jsonl").unlink()
        with self.assertRaisesRegex(JournalError, "missing"):
            recovered(self.folder)


class ReadingTests(unittest.TestCase):
    def setUp(self):
        self.state = RoomState(RoomProfile({"people": PEOPLE}))

    def judge(self, seq, indoor_c=30.0, t=NOON, rh=50, now=NOON):
        return self.state.judge({"seq": seq, "t": t, "indoor_c": indoor_c, "rh": rh}, now)

    def test_repeats_and_late_arrivals_change_nothing(self):
        self.assertEqual(self.judge(5, 30), "stored")
        for seq in (5, 4, 1):
            self.assertEqual(self.judge(seq, 35), "duplicate")
        self.assertEqual((self.state.seq, self.state.indoor_c), (5, 30))

    def test_impossible_values_are_rejected(self):
        self.judge(1)
        for number, bad in enumerate((float("nan"), float("inf"), 4.9, 50.1, None, "30", True), 2):
            self.assertEqual(self.judge(number, bad), "rejected", bad)
            self.assertEqual(self.judge(number, 30, rh=bad), "stored" if bad in (4.9, 50.1) else "rejected")
        self.assertEqual(self.judge(99, t=NOON + 301), "rejected")
        for seq in (0, -1, 1.5, "7", None, True, 2**53):
            with self.assertRaises(ValueError):
                self.judge(seq)

    def test_a_jump_needs_a_second_reading(self):
        self.judge(1, 30)
        self.assertEqual(self.judge(2, 45), "suspect")
        self.assertEqual(self.judge(3, 30.2), "stored")  # it was a glitch
        self.assertEqual(self.judge(4, 45), "suspect")
        self.assertEqual(self.judge(5, 38), "suspect")  # still jumping about
        self.assertEqual(self.judge(6, 38.4), "stored")  # the room really changed
        self.assertEqual(self.judge(7, 25, t=NOON + 3600, now=NOON + 3600), "stored")

    def test_bad_profiles(self):
        for bad in (
            None,
            {},
            {"people": []},
            {"people": PEOPLE * 5},
            {"people": PEOPLE, "room": {"area_m2": 1}},
            {"people": PEOPLE, "room": {"colour": "red"}},
            {"people": PEOPLE, "room": []},
            {"people": PEOPLE, "admin": True},
            {"people": [{"target_c": 27}]},
        ):
            with self.subTest(bad), self.assertRaises(ValueError):
                RoomProfile(bad)


class WeatherTests(unittest.IsolatedAsyncioTestCase):
    def test_gaps_use_the_nearest_known_day(self):
        weather = SiteWeather({h: Conditions(outdoor_c=h % 24) for h in range(2400, 2424)})
        for hour in (2405, 2429, 2453, 2381):
            self.assertEqual(weather.at(hour).outdoor_c, 5)
        self.assertEqual(weather.at(9000).outdoor_c, Conditions().outdoor_c)
        self.assertTrue(weather.covers(2400))
        self.assertFalse(weather.covers(2413))

    async def test_failed_updates_keep_the_last_forecast(self):
        weather = SiteWeather({1: Conditions(outdoor_c=40)})
        waits = []

        async def sleep(seconds):
            waits.append(seconds)
            if len(waits) == 9:
                raise asyncio.CancelledError

        def fetch():
            raise random.choice((OSError, KeyError))("no internet")

        with patch("hostel_cooling.fleet.asyncio.sleep", sleep), self.assertLogs(level="WARNING"):
            with self.assertRaises(asyncio.CancelledError):
                await follow_weather(weather, fetch)
        self.assertEqual(waits, [15, 30, 60, 120, 240, 480, 900, 900, 900])
        self.assertEqual(weather.at(1).outdoor_c, 40)


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.agent = RoomAgent("a", 1, people=PEOPLE, clock=lambda: NOON)

    def test_rules_outrank_the_plan(self):
        plan = {"start": NOON, "actions": [[3, 1, 0]] * 12}
        self.assertTrue(self.agent.accept_plan(plan))
        at = lambda hours, rain=False: self.agent.action(rain, NOON + 3600 * hours)
        self.assertEqual(at(0)[0].dict(), {"fan": 3, "window": 1, "curtain": 0})
        self.assertEqual(at(0, rain=True)[0].window, 0)
        self.assertEqual(at(11)[0].fan, 1)  # 23:00, asleep
        self.assertEqual(at(12)[1], "schedule")  # the plan has run out
        self.assertEqual(at(21)[0].fan, 0)  # 09:00, away
        self.assertEqual(at(-1)[1], "schedule")

    def test_invalid_plans_leave_the_old_one_in_place(self):
        good = {"start": NOON, "actions": [[1, 0.5, 1]]}
        self.agent.accept_plan(good)
        for bad in (
            {"start": NOON, "actions": [[9, 0, 0]]},
            {"start": NOON, "actions": [[1, 0.3, 0]]},
            {"start": NOON, "actions": [[1, 0]]},
            {"start": NOON, "actions": [None]},
            {"start": NOON, "actions": [[1, 0, 0]] * 25},
            {"start": "now", "actions": [[1, 0, 0]]},
            {"actions": "off"},
        ):
            self.assertFalse(self.agent.accept_plan(bad), bad)
        self.assertEqual(self.agent.action()[0].dict(), {"fan": 1, "window": 0.5, "curtain": 1})


@unittest.skipUnless(
    native.available() or os.environ.get("REQUIRE_NATIVE_PLANNER"), "C++ planner is not built"
)
class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # unittest turns on debug mode, which slows many connections tenfold.
        asyncio.get_running_loop().set_debug(False)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.now = NOON + 300
        self.tasks = []

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def serve(self, **options):
        fleet = Fleet(self.folder, clock=lambda: self.now, plan_every_s=0.01, **options)
        await fleet.start()
        self.addAsyncCleanup(fleet.stop)
        return fleet

    def agent(self, room, port, **options):
        options = {"people": PEOPLE, "reply_timeout_s": 2, "max_wait_s": 0.2, **options}
        agent = RoomAgent(room, port, clock=lambda: self.now, **options)
        self.tasks.append(asyncio.create_task(agent.run()))
        return agent

    async def until(self, condition, seconds=10):
        async with asyncio.timeout(seconds):
            while not condition():
                await asyncio.sleep(0.005)

    async def raw(self, fleet, *messages, answers=1):
        reader, writer = await asyncio.open_connection("127.0.0.1", fleet.port)
        for message in messages:
            data = message if isinstance(message, bytes) else json.dumps(message).encode()
            writer.write(data + b"\n")
        async with asyncio.timeout(5):
            lines = [await reader.readline() for _ in range(answers)]
        writer.close()
        return [json.loads(line) if line else None for line in lines]

    async def test_plan_matches_the_python_reference(self):
        hour = int(self.now // 3600)
        rows = [Conditions(hour=h % 24, outdoor_c=36 - h % 5, solar_w_m2=90) for h in range(hour, hour + 12)]
        fleet = await self.serve(weather=SiteWeather({hour + i: row for i, row in enumerate(rows)}))
        people = [*PEOPLE, {"target_c": 30, "sleep": [22, 6], "away": [13, 18]}]
        agent = self.agent("shared", fleet.port, people=people)
        agent.report(32.5, 48)
        await self.until(lambda: agent.plan)
        routines = [daily_routine(p) for p in people]
        expected = shared_plan(
            Room(),
            [replace(rows[0], indoor_c=32.5, rh=48), *rows[1:]],
            [Roommate(p, tuple(day[int(r.hour)] for r in rows)) for p, day in routines],
        )
        self.assertEqual(agent.plan[0], NOON)
        self.assertEqual(agent.plan[1], [(a.fan, a.window, a.curtain) for a in expected.actions])

    async def test_restart_keeps_every_acknowledged_reading(self):
        fleet = await self.serve(rotate_bytes=2000)  # small enough to compact often
        port = fleet.port
        agents = [self.agent(f"r{i}", port) for i in range(20)]
        for round_ in range(15):
            self.now += 1
            for i, agent in enumerate(agents):
                agent.report(28 + i / 10 + round_ / 100, 50)
        await self.until(lambda: all(not a.readings and not a.sending for a in agents))
        self.assertGreater(fleet.count["snapshots"], 0)
        before = {room: state.saved() for room, state in fleet.rooms.items()}
        await fleet.stop()
        self.now += 60
        for agent in agents:
            agent.report(33, 40)  # reported while the server is down
        again = Fleet(self.folder, clock=lambda: self.now, plan_every_s=0.01)
        again._recover()
        self.assertEqual({r: s.saved() for r, s in again.rooms.items()}, before)
        again.journal.close()
        fleet = Fleet(self.folder, clock=lambda: self.now, plan_every_s=0.01)
        await fleet.start(port=port)
        self.addAsyncCleanup(fleet.stop)
        await self.until(lambda: all(not a.readings and not a.sending for a in agents))
        self.assertEqual({s.seq for s in fleet.rooms.values()}, {16})
        self.assertEqual({s.indoor_c for s in fleet.rooms.values()}, {33})

    async def test_an_hour_offline_is_caught_up_in_order(self):
        fleet = await self.serve()
        agent = self.agent("a", fleet.port, buffer=30)
        agent.report(30, 50)
        await self.until(lambda: agent.plan)
        await fleet.stop()
        for minute in range(60):
            self.now += 60
            agent.report(30 + minute / 20, 50)
            self.assertIsNotNone(agent.action()[0])
        fleet = await self.serve()
        agent.servers = [("127.0.0.1", fleet.port)]
        await self.until(lambda: not agent.readings and not agent.sending)
        # The buffer keeps the newest 30, plus the one already being sent.
        self.assertEqual(fleet.rooms["a"].indoor_c, 30 + 59 / 20)
        self.assertIn(agent.results["stored"], (31, 32))
        await self.until(lambda: agent.plan[0] == NOON + 3600)

    async def test_overload_is_refused_quickly_and_retried(self):
        fleet = await self.serve(queue_size=5, busy_retry_s=0.1)
        agents = [self.agent(f"r{i}", fleet.port, reply_timeout_s=5) for i in range(100)]
        for agent in agents:
            agent.report(30, 50)
        await self.until(lambda: all(a.results.get("stored") for a in agents), 30)
        self.assertGreater(fleet.count["busy"], 0)
        self.assertEqual(fleet.count["stored"], 100)

    async def test_stopping_waits_for_the_write_in_progress(self):
        fleet = await self.serve()
        writing, finish = threading.Event(), threading.Event()
        append = fleet.journal.append

        def slow_append(records):
            writing.set()
            finish.wait(5)
            append(records)

        with patch.object(fleet.journal, "append", slow_append):
            self.agent("a", fleet.port).report(30, 50)
            await self.until(writing.is_set)
            stopping = asyncio.create_task(fleet.stop())
            await asyncio.sleep(0.05)
            self.assertFalse(stopping.done())
            finish.set()
            await stopping
        records = recovered(self.folder)[0][1:]
        self.assertEqual([r[:2] for r in records], [["", "term"], ["a", "profile"]])

    async def test_failed_disk_write_is_never_acknowledged(self):
        fleet = await self.serve()
        agent = self.agent("a", fleet.port)
        agent.report(30, 50)
        await self.until(lambda: agent.results.get("stored") == 1)
        with patch.object(fleet.journal, "append", side_effect=OSError("disk full")):
            with self.assertLogs("hostel_cooling.fleet", "ERROR"):
                agent.report(31, 50)
                with self.assertRaisesRegex(OSError, "disk full"):
                    await asyncio.wait_for(asyncio.shield(fleet.failed), 5)
        self.assertEqual(agent.results, {"stored": 1})
        self.assertIsNotNone(agent.sending)

    async def test_hostile_messages_only_cost_their_own_connection(self):
        fleet = await self.serve(max_rooms=2)
        good = self.agent("good", fleet.port)
        good.report(30, 50)
        await self.until(lambda: good.plan)
        hello = {"type": "hello", "room": "x"}
        reading = {"type": "reading", "seq": 1, "t": self.now, "indoor_c": 30, "rh": 50}
        for bad in (
            b"not json",
            b"[1]",
            b"null",
            b"\xff\xfe",
            b"[" * 4000,
            b"x" * 5000,
            {"type": "launch"},
            reading,
            {**hello, "room": ""},
            {**hello, "room": 7},
            hello | {"room": "x", "profile": 3},
            {**hello, "profile": {"people": [{"target_c": 1e9}]}},
        ):
            with self.subTest(bad):
                (answer,) = await self.raw(fleet, bad)
                self.assertEqual(answer["type"], "error")
        answers = await self.raw(fleet, hello, {**reading, "seq": "1"}, reading, answers=3)
        self.assertEqual([a.get("result") for a in answers], [None, "rejected", "stored"])
        (second,) = await self.raw(fleet, hello, {**hello, "room": "good"})
        self.assertIn("one room", second["error"])
        (full,) = await self.raw(fleet, {**hello, "room": "third"})
        self.assertIn("full", full["error"])
        good.report(30.5, 50)
        await self.until(lambda: good.results["stored"] == 2)

    async def test_reading_from_a_replaced_connection_is_ignored(self):
        """Found by tools/simulate_faults.py: it made the next reading look like a repeat."""

        class Quiet(Link):
            def __init__(self):
                self.sent, self.room, self.writer = [], None, MagicMock()

            def send(self, message):
                self.sent.append(message)

        fleet = await self.serve()
        old, new = Quiet(), Quiet()
        fleet.links |= {old, new}

        def receive(link, **message):
            fleet._receive(link, json.dumps(message).encode(), 0)

        reading = {"type": "reading", "seq": 1, "t": self.now, "rh": 50}
        receive(old, type="hello", room="a")
        await self.until(lambda: old.sent)
        receive(new, type="hello", room="a")  # the room restarted
        receive(old, **reading, indoor_c=30)  # its last message before that
        receive(new, **reading, indoor_c=33)
        await self.until(lambda: len(new.sent) >= 2)
        self.assertEqual([m["type"] for m in old.sent], ["welcome"])
        self.assertEqual(new.sent[0], {"type": "welcome", "seq": 0, "term": 1})
        self.assertEqual(new.sent[1]["result"], "stored")
        self.assertEqual(fleet.rooms["a"].indoor_c, 33)

    async def test_only_rooms_with_their_own_token_get_in(self):
        secret = b"0123456789abcdef0123456789abcdef"
        fleet = await self.serve(secret=secret)
        hello = {"type": "hello", "room": "a"}
        other = room_token(secret, "b")
        for wrong in ({}, {"token": other}, {"token": 5}, {"token": "é"}, {"token": "\ud800"}):
            with self.subTest(wrong):
                (answer,) = await self.raw(fleet, hello | wrong)
                self.assertEqual(answer["type"], "error")
        (answer,) = await self.raw(fleet, {"type": "stats"})
        self.assertEqual(answer["type"], "error")
        self.assertEqual(fleet.rooms, {})
        agent = self.agent("a", fleet.port, token=room_token(secret, "a"))
        agent.report(30, 50)
        await self.until(lambda: agent.plan)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is needed to make a certificate")
    async def test_encrypted_connection(self):
        key, cert = self.folder / "key.pem", self.folder / "cert.pem"
        command = "openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=localhost"
        subprocess.run(
            [*command.split(), "-addext", "subjectAltName=IP:127.0.0.1"]
            + ["-keyout", str(key), "-out", str(cert)],
            check=True,
            capture_output=True,
        )
        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(cert, key)
        fleet = await self.serve(tls=tls)
        trusting = ssl.create_default_context(cafile=cert)
        good = self.agent("good", fleet.port, tls=trusting)
        wary = self.agent("wary", fleet.port, tls=ssl.create_default_context())
        plain = self.agent("plain", fleet.port)
        for agent in (good, wary, plain):
            agent.report(30, 50)
        await self.until(lambda: good.plan and wary.last_error and plain.last_error)
        self.assertIsInstance(wary.last_error, ssl.SSLCertVerificationError)
        self.assertEqual(set(fleet.rooms), {"good"})

    async def test_silent_strangers_are_disconnected(self):
        fleet = await self.serve(hello_timeout_s=0.2)
        room = self.agent("a", fleet.port)
        await self.until(lambda: room.connected)
        reader, writer = await asyncio.open_connection("127.0.0.1", fleet.port)
        self.assertEqual(await asyncio.wait_for(reader.read(), 5), b"")
        writer.close()
        await asyncio.sleep(0.3)
        self.assertTrue(room.connected)  # rooms may stay quiet for as long as they like
        self.assertIsNone(room.last_error)

    async def test_newest_connection_wins(self):
        fleet = await self.serve()
        first = await asyncio.open_connection("127.0.0.1", fleet.port)
        first[1].write(b'{"type":"hello","room":"a"}\n')
        await first[0].readline()
        await self.raw(fleet, {"type": "hello", "room": "a"})
        with self.assertRaises((ConnectionError, asyncio.IncompleteReadError)):
            await asyncio.wait_for(first[0].readexactly(1), 5)
        first[1].close()


class CommandTests(unittest.TestCase):
    def run_server(self, *arguments):
        return subprocess.run(
            [sys.executable, "-m", "hostel_cooling.fleet", *arguments],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_refuses_to_listen_to_others_without_protection(self):
        result = self.run_server("--host", "0.0.0.0", "--port", "0")
        self.assertEqual(result.returncode, 2)
        self.assertIn("needs --secret-file, --cert and --key", result.stderr)

    def test_prints_a_token(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "secret"
            tokens = {
                self.run_server("--secret-file", str(file), "--token", "a").stdout.strip()
                for _ in range(2)
            }
            self.assertEqual(tokens, {room_token(file.read_bytes(), "a")})


@unittest.skipUnless(
    native.available() or os.environ.get("REQUIRE_NATIVE_PLANNER"), "C++ planner is not built"
)
class KillTests(unittest.TestCase):
    def test_killed_process_loses_nothing_it_acknowledged(self):
        """Kill a real server process at random moments while rooms are sending."""
        with tempfile.TemporaryDirectory() as folder:
            acknowledged = asyncio.run(self.kill_repeatedly(folder, rounds=4))
            items, _ = recovered(folder)
            stored = {room: saved[1] for room, saved in (items[0] or {}).items()}
            for room, kind, *values in items[1:]:
                if kind == "reading":
                    self.assertGreater(values[0], stored.get(room, 0))
                    stored[room] = values[0]
        self.assertGreater(sum(acknowledged.values()), 200)
        for room, seq in acknowledged.items():
            self.assertGreaterEqual(stored[room], seq, room)

    async def kill_repeatedly(self, folder, rounds):
        rng = random.Random(5)
        acknowledged = {}
        for _ in range(rounds):
            process, port = await asyncio.to_thread(start_server, folder)
            try:
                rooms = [
                    asyncio.create_task(self.send(f"r{i}", port, acknowledged))
                    for i in range(30)
                ]
                await asyncio.sleep(rng.uniform(0.3, 0.8))
                process.kill()
                await asyncio.gather(*rooms)
            finally:
                kill_server(process)
        return acknowledged

    async def send(self, room, port, acknowledged):
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(json.dumps({"type": "hello", "room": room}).encode() + b"\n")
            seq = json.loads(await reader.readline())["seq"]
            self.assertGreaterEqual(seq, acknowledged.get(room, 0))
            while True:
                seq += 1
                reading = {"type": "reading", "seq": seq, "t": 1, "indoor_c": 30, "rh": 50}
                writer.write(json.dumps(reading).encode() + b"\n")
                while (answer := json.loads(await reader.readline()))["type"] != "ack":
                    pass
                self.assertEqual((answer["seq"], answer["result"]), (seq, "stored"))
                acknowledged[room] = seq
        except (ConnectionError, ValueError):  # the server was killed
            pass


if __name__ == "__main__":
    unittest.main()
