"""Put the real room service and room agents through random faults that can be replayed.

    python tools/simulate_faults.py --seeds 1000
    python tools/simulate_faults.py --seed 137 --trace

Time, the network and the disk are simulated, and every random choice comes from the
seed. An hour passes in a fraction of a second, and a failing seed fails the same way
every time. The service, the log and the agents are the real code.

Faults: a server loses power at any disk operation, unsynced data is cut anywhere,
connections break or go silent, messages are slow, rooms restart and forget
everything, and sensors give nonsense. Half of the seeds use two computers, a main
server and a standby. There, the link between them also fails, and whole computers are
lost with everything on them.
"""

import argparse
import asyncio
import contextvars
import hashlib
import logging
import multiprocessing
import os
import random
import selectors
import shutil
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
from hostel_cooling.standby import Copier, Replaced, Standby

START = 1_782_097_200  # any fixed time will do
HERE = contextvars.ContextVar("HERE", default=None)  # the computer this code runs on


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
        self.set_task_factory(self.start_task)

    @staticmethod
    def start_task(loop, coro, context=None):
        """Remember which computer a task runs on, to stop it when power fails."""
        task = asyncio.Task(coro, loop=loop, context=context)
        here = HERE.get() if context is None else context.get(HERE)
        if here:
            here.tasks[task] = True
            task.add_done_callback(lambda task: here.tasks.pop(task, None))
        return task

    def time(self):
        return self.now

    def run_in_executor(self, executor, func, *args):
        """Run "threads" one at a time, after a delay that stands for a slow disk."""
        future = self.create_future()
        computer = HERE.get()
        start = computer.starts

        def work():
            if future.cancelled() or computer.starts != start:
                return
            try:
                result = func(*args)
            except PowerCut:
                self.world.power_cut(computer, "during a disk write")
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

    def __init__(self, world, limit, ends):
        self.world = world
        self.ends = ends  # the computers at the two ends, None for a room
        self.broken = False
        self.silent = False  # data disappears and nobody is told
        client = asyncio.StreamReader()
        server = asyncio.StreamReader(limit=limit)
        self.client = client, SimWriter(self, server)
        self.server = server, SimWriter(self, client)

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

    async def drain(self):
        if self.connection.broken:
            raise ConnectionResetError("simulated")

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


class Computer:
    """Runs one server. "job" is the command that starts it, chosen by its owner."""

    def __init__(self, folder, port, job):
        self.folder, self.port = folder, port
        self.job = job  # "main" with a standby, "alone", or "follow"
        self.starts = 0
        self.server = None  # the running Fleet or Standby
        self.listening = None
        self.tasks = {}
        self.stopped = asyncio.Event()
        self.kept = {}  # (room, seq): reading, as last seen on disk
        self.tried = {}  # (room, seq): every reading it began to write
        self.newest = {}  # room: seq of its last reading on disk

    @property
    def fleet(self):
        return self.server if isinstance(self.server, Fleet) else None


class World:
    def __init__(self, seed, folder, trace=False):
        self.seed, self.folder, self.show = seed, Path(folder), trace
        self.rng = rng = random.Random(seed)
        self.digest = hashlib.sha256()
        self.count = Counter()
        self.failures = []
        self.connections = {}  # used as an ordered set
        self.synced = {}  # file number: bytes known to be on disk
        self.apart_until = 0  # until then the two computers cannot reach each other
        self.copied = False  # the other computer has every confirmed reading
        self.confirmed = {}  # (room, seq): reading that a room was told is stored
        self.faults = True
        # Each seed gets its own mix of troubles.
        self.cut_rate = rng.choice((0, 0.002, 0.02, 0.1))
        self.drop_rate = rng.choice((0, 0.05, 0.3))
        self.options = {
            "queue_size": rng.choice((1, 3, 4096)),
            "plan_threads": 1,
        }
        self.rotate_bytes = rng.choice((300, 2000, 16_000_000))
        self.lose_rate = rng.choice((0, 0.02, 0.1))
        self.pair = rng.random() < 0.5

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

    def lose_unsynced(self, computer):
        for path in sorted(computer.folder.iterdir()):
            info = path.stat()
            safe = self.synced.get(info.st_ino, 0)
            if info.st_size > safe:
                left = self.rng.randint(safe, info.st_size)
                os.truncate(path, left)
                self.log(f"disk: {path.name} cut from {info.st_size} to {left} bytes")

    # Network

    async def start_server(self, serve, host, port, limit, **_):
        computer = HERE.get()
        computer.listening = serve, limit, contextvars.copy_context()

        class Socket:
            getsockname = staticmethod(lambda: (host, computer.port))

        class Server:
            sockets = [Socket]
            close = staticmethod(lambda: setattr(computer, "listening", None))

        return Server

    async def open_connection(self, host, port, **_):
        here, there = HERE.get(), self.computers[port]
        await asyncio.sleep(self.rng.expovariate(50))
        lost = self.faults and self.rng.random() < 0.03
        if lost or here and self.loop.now < self.apart_until:
            await asyncio.sleep(1e6)  # the request got lost
        if not there.listening:
            raise ConnectionRefusedError("simulated")
        serve, limit, context = there.listening
        connection = Connection(self, limit, (here, there))
        self.connections[connection] = True
        asyncio.get_running_loop().create_task(
            serve(*connection.server), context=context.copy()
        )
        return connection.client

    # Computers

    async def run_computer(self, computer):
        """What an operator and a service manager do: start it, and again after a stop."""
        while True:
            computer.stopped.clear()
            computer.starts += 1
            context = contextvars.copy_context()
            context.run(HERE.set, computer)
            asyncio.get_running_loop().create_task(self.serve(computer), context=context)
            await computer.stopped.wait()
            await asyncio.sleep(self.rng.expovariate(1 / 8))

    async def serve(self, computer):
        try:
            if computer.job in ("follow", "take over"):
                if computer.job == "follow":
                    await self.follow(computer)
                await self.lead(computer, take_over=True)
            else:
                await self.lead(computer)
            await computer.server.failed
        except PowerCut:
            self.power_cut(computer, "while starting")
        except Replaced as exc:
            self.log(f"{computer.folder.name} stops: {exc}")
            # If the other one is wrong about being in charge, the checks will show it.
            self.charge, self.copied = self.other(computer), False
            computer.job = "follow"
            self.power_cut(computer, "after being replaced")
        except JournalError as exc:
            self.fail(f"refused to start: {exc}")

    async def follow(self, computer):
        standby = Standby(computer.folder, rotate_bytes=self.rotate_bytes)
        computer.server = standby
        self.watch_log(computer, standby.journal)
        await standby.start()
        self.log(f"{computer.folder.name} is a standby")
        await standby.wait_until_needed()
        await standby.stop()

    async def lead(self, computer, take_over=False):
        copier = None
        if computer.job == "main":
            copier = Copier("", self.other(computer).port, rng=self.rng)
        computer.server = fleet = Fleet(
            computer.folder,
            SiteWeather(self.weather),
            self.clock,
            rotate_bytes=self.rotate_bytes,
            copier=copier,
            take_over=take_over,
            **self.options,
        )
        self.watch_log(computer, fleet.journal)
        await fleet.start()
        if take_over:
            # From now on its owner starts it as the only main server.
            computer.job, self.charge, self.copied = "alone", computer, False
            self.count["takeovers"] += 1
        self.log(f"{computer.folder.name} up, term {fleet.term}, {fleet.journal.recovered}")
        self.check_recovery(computer)

    def other(self, computer):
        return next(c for c in self.computers.values() if c is not computer)

    def watch_log(self, computer, journal):
        append, compact = journal.append, journal.compact

        def trying(room, seq, *reading):
            computer.tried.setdefault((room, seq), set()).add(tuple(reading))

        def watched(records):
            for room, kind, *values in records:
                if kind == "reading":
                    trying(room, *values)
            append(records)
            for room, kind, *values in records:
                if kind == "reading":
                    if values[0] <= computer.newest.get(room, 0):
                        self.fail(f"{room} reading {values[0]} was stored again")
                    computer.newest[room] = values[0]
                    computer.kept[room, values[0]] = tuple(values[1:])

        def watched_compact(state):
            for room, saved in state.items():
                if room:
                    trying(room, *saved[1:])
            compact(state)
            if isinstance(computer.server, Standby):  # perhaps the main server's state
                computer.newest = {}
                for room, saved in state.items():
                    if room:
                        computer.newest[room] = saved[1]
                        computer.kept[room, saved[1]] = tuple(saved[2:])

        journal.append, journal.compact = watched, watched_compact

    def power_cut(self, computer, when):
        self.count["power cuts"] += 1
        self.log(f"{computer.folder.name}: power cut {when}")
        computer.starts += 1  # nothing it was doing may continue
        computer.listening = None
        for task in list(computer.tasks):
            if task is not asyncio.current_task():
                task.cancel()
        for connection in list(self.connections):
            if computer in connection.ends:
                # The other end may never hear about it.
                if None not in connection.ends and self.rng.random() < 0.5:
                    connection.silent = True
                else:
                    connection.reset()
        server, computer.server = computer.server, None
        if server:
            server.journal.close()
        self.lose_unsynced(computer)
        computer.stopped.set()

    def lose_computer(self, computer):
        """Destroy it with its disk, and put an empty one in its place."""
        self.power_cut(computer, "for ever")
        self.count["computers lost"] += 1
        shutil.rmtree(computer.folder)
        self.synced = {
            path.stat().st_ino: self.synced.get(path.stat().st_ino, 0)
            for c in self.computers.values()
            if c is not computer
            for path in sorted(c.folder.iterdir())
        }
        computer.folder.mkdir()
        computer.kept, computer.tried, computer.newest = {}, {}, {}
        computer.job = "follow"
        if computer is self.charge:
            self.charge = self.other(computer)
        self.copied = False

    async def operate(self):
        """Keep two computers working together, as docs/ROOM_SERVICE.md says."""
        waiting = 0
        while True:
            await asyncio.sleep(5)
            charge = self.charge
            other = self.other(charge)
            # Ask both: the main server notices a lost standby only later.
            copier = charge.fleet and charge.fleet.copier
            standby = isinstance(other.server, Standby) and other.server
            if copier and copier.connected and standby and standby.complete:
                self.copied = True
            waiting = waiting + 1 if charge.job == other.job == "follow" else 0
            if waiting > 5:
                self.log(f"the operator makes {charge.folder.name} take over")
                self.power_cut(charge, "by the operator")
                charge.job, waiting = "take over", 0
            elif charge.job == "alone" and other.job == "follow" and charge.fleet:
                self.log(f"the operator gives {charge.folder.name} a standby again")
                charge.job = "main"
                self.power_cut(charge, "by the operator")

    def check_recovery(self, computer):
        rooms = computer.fleet.rooms
        computer.newest = {name: state.seq for name, state in rooms.items()}
        for name, state in rooms.items():
            # Power may have failed after the disk had it but before the server knew.
            key, value = (name, state.seq), (state.t, state.indoor_c, state.rh)
            if state.seq and value not in computer.tried.get(key, ()):
                self.fail(f"{name} reading {state.seq} came back changed: {value}")
            if computer is self.charge and self.confirmed.get(key, value) != value:
                self.fail(f"{name} reading {state.seq} is not the confirmed one: {value}")
            computer.kept[key] = value
        if computer is not self.charge:
            return  # an old main server, which must not confirm anything
        for name, agent in self.agents.items():
            seq = rooms[name].seq if name in rooms else 0
            if seq < agent.promised:
                self.fail(f"{name} lost reading {agent.promised}, server is at {seq}")

    # Rooms

    def check_answer(self, agent, reading, result):
        """The room now forgets this reading, so the server must have exactly it."""
        self.count[result] += 1
        self.log(f"{agent.room} reading {reading['seq']}: {result}")
        if result in ("stored", "duplicate"):
            agent.promised = max(agent.promised, reading["seq"])
            key = agent.room, reading["seq"]
            value = reading["t"], reading["indoor_c"], reading["rh"]
            self.confirmed[key] = value
            kept = self.charge.kept.get(key)
            if kept != value:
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
            for computer in self.computers.values():
                if computer.listening and rng.random() < self.cut_rate:
                    self.power_cut(computer, "while running")
            if self.pair and rng.random() < self.drop_rate / 4:
                self.count["links cut"] += 1
                self.apart_until = self.loop.now + rng.uniform(1, 60)
                self.log(f"the computers are apart until {self.apart_until:.0f}")
                for connection in self.connections:
                    if None not in connection.ends:
                        connection.silent = True
            if self.pair and rng.random() < self.lose_rate:
                computer = rng.choice(list(self.computers.values()))
                if computer is not self.charge or self.copied:
                    self.lose_computer(computer)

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
        self.computers = {1: Computer(self.folder / "A", 1, "main" if self.pair else "alone")}
        if self.pair:
            self.computers[2] = Computer(self.folder / "B", 2, "follow")
        self.charge = self.computers[1]  # whose data counts
        tasks = []
        for computer in self.computers.values():
            computer.folder.mkdir()
            tasks.append(asyncio.create_task(self.run_computer(computer)))
        if self.pair:
            tasks.append(asyncio.create_task(self.operate()))
        names = [f"room{i}" for i in range(rng.randint(1, 6))]
        tasks += [asyncio.create_task(self.run_room(name)) for name in names]
        tasks.append(asyncio.create_task(self.trouble()))
        await asyncio.sleep(60 * minutes)
        self.log("no more faults")
        self.faults = False
        # Everyone must recover without help.
        await asyncio.sleep(300)
        if self.pair and not self.copied:
            self.fail("the two computers did not get back together")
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
        for computer in self.computers.values():
            if computer.server:
                computer.server.journal.close()


class WatchedAgent(RoomAgent):
    def __init__(self, world, name, people, promised):
        super().__init__(
            name,
            1,
            people=people,
            clock=world.clock,
            rng=world.rng,
            standby=("", 2) if world.pair else None,
        )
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
            if path.parent.parent != world.folder:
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
    logging.disable()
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
        logging.disable()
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
