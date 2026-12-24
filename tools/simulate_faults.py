"""Put the real room service and room agents through random faults that can be replayed.

    python tools/simulate_faults.py --seeds 1000
    python tools/simulate_faults.py --seed 137 --trace

Time, the network and the disk are simulated, and every random choice comes from the
seed. An hour passes in a fraction of a second, and a failing seed fails the same way
every time. The service, the log and the agents are the real code.

Faults: the server loses power at any disk operation, unsynced data is cut anywhere,
connections break or go silent, messages are slow, rooms restart and forget
everything, and sensors give nonsense.
"""

import argparse
import asyncio
import hashlib
import multiprocessing
import os
import random
import selectors
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hostel_cooling.domain import Conditions
from hostel_cooling.fleet import Fleet, SiteWeather
from hostel_cooling.journal import JournalError
from hostel_cooling.room_agent import RoomAgent
from hostel_cooling.roommates import Roommate, shared_actions

START = 1_782_097_200  # any fixed time will do


class PowerCut(BaseException):
    """Stops the server in the middle of a disk operation."""


class SimSelector(selectors.SelectSelector):
    """Instead of waiting, moves the clock forward."""

    loop = None

    def select(self, timeout=None):
        if timeout is None:
            raise RuntimeError("everything is waiting and nothing will ever happen")
        self.loop.now += max(0, timeout)
        return []


class SimLoop(asyncio.SelectorEventLoop):
    def __init__(self, world):
        self.now = 0.0
        self.world = world
        selector = SimSelector()
        selector.loop = self
        super().__init__(selector)

    def time(self):
        return self.now

    def run_in_executor(self, executor, func, *args):
        """Run "threads" one at a time, after a delay that stands for a slow disk."""
        future = self.create_future()
        server = self.world.fleet

        def work():
            if future.cancelled() or server is not self.world.fleet:
                return
            try:
                result = func(*args)
            except PowerCut:
                self.world.power_cut("during a disk write")
            except Exception as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)

        rng = self.world.rng
        slow = (rng.random() < 0.02) * 5 * self.world.faults
        self.call_later(rng.expovariate(200) + slow, work)
        return future


class Connection:
    """Two one-way streams that keep order but not speed."""

    def __init__(self, world, limit):
        self.world = world
        self.broken = False
        self.silent = False  # data disappears and nobody is told
        client = asyncio.StreamReader()
        server = asyncio.StreamReader(limit=limit)
        self.client = client, SimWriter(self, server)
        self.server = server, SimWriter(self, client)
        self.task = None

    def reset(self):
        if not self.broken:
            self.broken = True
            self.world.connections.pop(self, None)
            for reader, _ in (self.client, self.server):
                if reader.exception() is None:
                    reader.set_exception(ConnectionResetError("simulated"))


class SimWriter:
    """The parts of StreamWriter and its transport that the service and agents use."""

    def __init__(self, connection, peer):
        self.connection, self.peer = connection, peer
        self.closed = False
        self.waiting = 0
        self.last = 0.0
        self.transport = self

    def _later(self, action):
        loop, rng = asyncio.get_running_loop(), self.connection.world.rng
        slow = (rng.random() < 0.01) * rng.uniform(0, 15) * self.connection.world.faults
        # Later data must arrive later: timers set for the same moment run in any order.
        self.last = max(self.last + 1e-6, loop.time() + rng.expovariate(50) + slow)
        loop.call_at(self.last, action)

    def write(self, data):
        connection = self.connection
        if self.closed or connection.broken:
            return
        self.waiting += len(data)
        # A message may arrive in two pieces.
        cut = connection.world.rng.randrange(len(data) + 1)
        for piece in (data[:cut], data[cut:]):
            self._later(lambda piece=piece: self._arrive(piece))

    def _arrive(self, piece):
        if not self.connection.broken and not self.connection.silent:
            self.waiting -= len(piece)
            self.peer.feed_data(piece)

    def close(self):
        if not self.closed:
            self.closed = True
            self._later(self.connection.reset)

    def abort(self):
        self.closed = True
        self.connection.reset()

    def is_closing(self):
        return self.closed or self.connection.broken

    def get_extra_info(self, name):
        return MagicMock()  # a socket to set options on

    def get_write_buffer_size(self):
        return self.waiting


class World:
    def __init__(self, seed, folder, trace=False):
        self.seed, self.folder, self.show = seed, Path(folder), trace
        self.rng = rng = random.Random(seed)
        self.digest = hashlib.sha256()
        self.count = Counter()
        self.failures = []
        self.connections = {}  # used as an ordered set
        self.fleet = None  # the running server
        self.listening = None
        self.synced = {}  # file number: bytes known to be on disk
        self.durable = {}  # (room, seq): reading, as last seen on disk
        self.newest = {}  # room: seq of its last reading on disk
        self.faults = True
        # Each seed gets its own mix of troubles.
        self.cut_rate = rng.choice((0, 0.002, 0.02, 0.1))
        self.drop_rate = rng.choice((0, 0.05, 0.3))
        self.options = {
            "rotate_bytes": rng.choice((300, 2000, 16_000_000)),
            "queue_size": rng.choice((1, 3, 4096)),
            "plan_threads": 1,
        }

    def log(self, text):
        line = f"{self.loop.now:10.3f} {text}"
        self.digest.update(line.encode() + b"\n")
        if self.show:
            print(line)

    def fail(self, text):
        self.log("FAILED: " + text)
        self.failures.append(text)

    def clock(self):
        return START + self.loop.now

    # Disk

    def disk_step(self, real, *args, **kwargs):
        """Do one disk operation, perhaps losing power just before or after it."""
        cut = self.faults and self.rng.random() < self.cut_rate
        before = self.rng.random() < 0.5
        if cut and before:
            raise PowerCut
        result = real(*args, **kwargs)
        if cut:
            raise PowerCut
        return result

    def forget(self, path):
        """The system may give a deleted file's number to a new one."""
        if path.exists():
            self.synced.pop(path.stat().st_ino, None)

    def fsync(self, handle):
        def sync():
            info = os.fstat(handle)
            self.synced[info.st_ino] = info.st_size

        self.disk_step(sync)

    def sync_folder(self, folder):
        self.disk_step(lambda: None)

    def lose_unsynced(self):
        for path in sorted(self.folder.iterdir()):
            info = path.stat()
            safe = self.synced.get(info.st_ino, 0)
            if info.st_size > safe:
                left = self.rng.randint(safe, info.st_size)
                os.truncate(path, left)
                self.log(f"disk: {path.name} cut from {info.st_size} to {left} bytes")

    # Network

    async def start_server(self, serve, host, port, limit, **_):
        self.listening = serve, limit

        class Socket:
            getsockname = staticmethod(lambda: (host, 1))

        class Server:
            sockets = [Socket]
            close = staticmethod(lambda: setattr(self, "listening", None))

        return Server

    async def open_connection(self, host, port, **_):
        await asyncio.sleep(self.rng.expovariate(50))
        if self.faults and self.rng.random() < 0.03:
            await asyncio.sleep(1e6)  # the request got lost
        if not self.listening:
            raise ConnectionRefusedError("simulated")
        serve, limit = self.listening
        connection = Connection(self, limit)
        self.connections[connection] = True
        connection.task = asyncio.create_task(serve(*connection.server))
        return connection.client

    # Server

    async def run_server(self):
        while True:
            self.crashed = asyncio.Event()
            weather = SiteWeather(self.weather)
            self.fleet = Fleet(self.folder, weather, self.clock, **self.options)
            try:
                self.watch_log(self.fleet.journal)
                await self.fleet.start()
            except PowerCut:
                self.power_cut("while starting")
            except JournalError as exc:
                self.fail(f"refused to start: {exc}")
                return
            else:
                self.log(f"server up with {self.fleet.journal.recovered}")
                self.check_recovery()
                await self.crashed.wait()
            await asyncio.sleep(self.rng.expovariate(1 / 8))

    def watch_log(self, journal):
        append = journal.append

        def watched(records):
            append(records)
            for room, kind, *values in records:
                if kind == "reading":
                    if values[0] <= self.newest.get(room, 0):
                        self.fail(f"{room} reading {values[0]} was stored again")
                    self.newest[room] = values[0]
                    self.durable[room, values[0]] = tuple(values[1:])

        journal.append = watched

    def power_cut(self, when):
        fleet, self.fleet = self.fleet, None
        self.count["power cuts"] += 1
        self.log("power cut " + when)
        self.listening = None
        for task in (*getattr(fleet, "_tasks", ()), fleet._disk_work):
            if task:
                task.cancel()
        for connection in list(self.connections):
            connection.task.cancel()
            connection.reset()
        fleet.journal.close()
        self.lose_unsynced()
        self.crashed.set()

    def check_recovery(self):
        self.newest = {name: state.seq for name, state in self.fleet.rooms.items()}
        for name, state in self.fleet.rooms.items():
            # Power may have failed after the disk had it but before the server knew.
            value = state.t, state.indoor_c, state.rh
            if self.durable.setdefault((name, state.seq), value) != value:
                self.fail(f"{name} reading {state.seq} came back changed: {value}")
        for name, agent in self.agents.items():
            state = self.fleet.rooms.get(name)
            seq = state.seq if state else 0
            if seq < agent.promised:
                self.fail(f"{name} lost reading {agent.promised}, server is at {seq}")

    # Rooms

    def check_answer(self, agent, reading, result):
        """The room now forgets this reading, so the server must have exactly it."""
        self.count[result] += 1
        self.log(f"{agent.room} reading {reading['seq']}: {result}")
        if result in ("stored", "duplicate"):
            agent.promised = max(agent.promised, reading["seq"])
            kept = self.durable.get((agent.room, reading["seq"]))
            if kept != (reading["t"], reading["indoor_c"], reading["rh"]):
                self.fail(
                    f"{agent.room} was told reading {reading['seq']} is {result}, "
                    f"but the server kept {kept} instead of {reading}"
                )

    async def run_room(self, name):
        rng = self.rng
        people = [
            {
                "target_c": rng.randint(24, 30),
                "sleep": [rng.randrange(24), rng.randrange(24)],
                "away": [rng.randrange(24), rng.randrange(24)],
            }
            for _ in range(rng.randint(1, 3))
        ]
        temperature = rng.uniform(25, 38)
        promised = 0
        while True:
            agent = self.agents[name] = WatchedAgent(self, name, people, promised)
            task = asyncio.create_task(agent.run())
            while True:
                temperature += rng.uniform(-0.3, 0.3)
                seen = temperature
                if self.faults and rng.random() < 0.05:
                    seen = rng.choice((-40, 85, 99.9, float("nan"), 49, 6))
                agent.report(seen if seen != seen else round(seen, 2), 50)
                if self.faults and rng.random() < 0.05:
                    await asyncio.sleep(rng.expovariate(10))
                    break  # restart while the reading is on its way
                await asyncio.sleep(rng.uniform(5, 40))
                self.check_setting(agent)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            promised = agent.promised
            self.count["room restarts"] += 1
            self.log(f"{name} restarts and forgets everything")

    def check_setting(self, agent):
        rain = self.rng.random() < 0.3
        action, source = agent.action(rain)
        self.count["on " + source] += 1
        hour = int(self.clock() // 3600 % 24)
        activities = [day[hour] for _, day in agent.routines]
        people = [Roommate(p, ()) for p, _ in agent.routines]
        if action not in shared_actions(
            Conditions(hour=hour, rain=rain), people, activities
        ):
            self.fail(f"{agent.room} used a forbidden setting: {action}")

    async def trouble(self):
        rng = self.rng
        while self.faults:
            await asyncio.sleep(rng.expovariate(1 / 10))
            if not self.faults:
                return
            if self.connections and rng.random() < self.drop_rate:
                connection = rng.choice(list(self.connections))
                if rng.random() < 0.5:
                    self.log("a connection breaks")
                    connection.reset()
                else:
                    self.log("a connection goes silent")
                    connection.silent = True
                self.count["connections lost"] += 1
            if self.fleet and self.listening and rng.random() < self.cut_rate:
                self.power_cut("while running")

    async def run(self, minutes):
        rng = self.rng
        hour = START // 3600
        self.weather = {
            h: Conditions(
                hour=h % 24,
                outdoor_c=rng.uniform(15, 45),
                solar_w_m2=rng.uniform(0, 800),
                rain=rng.random() < 0.2,
            )
            for h in range(hour, hour + rng.choice((2, 24)))
        }
        self.agents = {}
        tasks = [asyncio.create_task(self.run_server())]
        names = [f"room{i}" for i in range(rng.randint(1, 6))]
        tasks += [asyncio.create_task(self.run_room(name)) for name in names]
        tasks.append(asyncio.create_task(self.trouble()))
        await asyncio.sleep(60 * minutes)
        self.log("no more faults")
        self.faults = False
        # Everyone must recover without help.
        await asyncio.sleep(300)
        for name, agent in self.agents.items():
            late = len(agent.readings)
            if not agent.connected or late > 2:
                self.fail(
                    f"{name} did not recover: connected {agent.connected}, "
                    f"{late} readings waiting, last error {agent.last_error!r}"
                )
            elif agent.action()[1] != "plan":
                self.fail(f"{name} has no current plan")
        for task in tasks:
            if task.done() and not task.cancelled() and task.exception():
                self.fail(f"the simulation itself failed: {task.exception()!r}")
            task.cancel()
        others = asyncio.all_tasks() - {asyncio.current_task()}
        for task in others:
            task.cancel()
        await asyncio.gather(*others, return_exceptions=True)
        if self.fleet:
            self.fleet.journal.close()


class WatchedAgent(RoomAgent):
    def __init__(self, world, name, people, promised):
        super().__init__(name, 1, people=people, clock=world.clock, rng=world.rng)
        self.world = world
        self.promised = promised  # newest reading the server said it has
        self.unsure = None  # reading sent without getting an answer

    async def _ask(self, writer, answers, message, expected):
        if expected == "ack":
            if self.unsure and message != self.unsure:
                self.world.fail(f"{self.room} gave up on reading {self.unsure['seq']}")
            self.unsure = message
        answer = await super()._ask(writer, answers, message, expected)
        if expected == "ack":
            result, self.unsure = answer["result"], None
            self.world.check_answer(self, message, result)
        elif self.unsure and answer["seq"] >= self.unsure["seq"]:
            sent, self.unsure = self.unsure, None  # only the answer was lost
            self.world.check_answer(self, sent, "stored")
        return answer


def simulate(seed, minutes=20, trace=False):
    """Run one seed. Returns its failures, a fingerprint of the run, and counts."""
    with tempfile.TemporaryDirectory() as folder:
        world = World(seed, folder, trace)
        loop = world.loop = SimLoop(world)
        unlink = Path.unlink

        def watched_unlink(path, *args, **kwargs):
            if path.parent != world.folder:
                return unlink(path, *args, **kwargs)

            def step():
                world.forget(path)
                unlink(path, *args, **kwargs)

            return world.disk_step(step)

        replace = os.replace

        def watched_replace(source, target):
            def step():
                world.forget(target)
                replace(source, target)

            world.disk_step(step)

        try:
            with (
                patch("asyncio.open_connection", world.open_connection),
                patch("asyncio.start_server", world.start_server),
                patch("os.fsync", world.fsync),
                patch("os.replace", watched_replace),
                # The same steps on every system, so that seeds mean the same thing.
                patch("hostel_cooling.journal._sync_folder", world.sync_folder),
                patch.object(Path, "unlink", watched_unlink),
            ):
                loop.run_until_complete(world.run(minutes))
        finally:
            loop.close()
    return world.failures, world.digest.hexdigest()[:16], world.count


def _job(seed):
    return seed, simulate(seed)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seeds", type=int, default=200)
    parser.add_argument("--first", type=int, default=0)
    parser.add_argument("--seed", type=int, help="run only this seed")
    parser.add_argument("--trace", action="store_true", help="print every event")
    parser.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    args = parser.parse_args()
    if args.seed is not None:
        failures, fingerprint, count = simulate(args.seed, trace=args.trace)
        print(f"seed {args.seed}, fingerprint {fingerprint}, {dict(count)}")
        for failure in failures:
            print("  " + failure)
        return bool(failures)
    began, total, bad = time.perf_counter(), Counter(), 0
    seeds = range(args.first, args.first + args.seeds)
    with multiprocessing.Pool(args.workers) as pool:
        for seed, (failures, _, count) in pool.imap_unordered(_job, seeds, 4):
            total.update(count)
            if failures:
                bad += 1
                # GitHub shows lines that start with ::error:: next to the results.
                mark = "::error::" if os.environ.get("GITHUB_ACTIONS") else ""
                print(f"{mark}seed {seed} failed: {failures[0]}")
    hours = args.seeds * 25 / 60
    print(
        f"{args.seeds} seeds, {bad} failed, {hours:.0f} simulated hours "
        f"in {time.perf_counter() - began:.0f} s"
    )
    print(", ".join(f"{total[k]:,} {k}" for k in sorted(total)))
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
