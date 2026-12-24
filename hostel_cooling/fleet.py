"""Plans many rooms at once from live readings.

Rooms connect over TCP and exchange one JSON object per line:

    room:   {"type": "hello", "room": "A-101", "profile": {"people": [...]}}
    server: {"type": "welcome", "seq": 41}
    room:   {"type": "reading", "seq": 42, "t": 1782112500, "indoor_c": 31.2, "rh": 48}
    server: {"type": "ack", "seq": 42, "result": "stored"}
    server: {"type": "plan", "start": 1782111600, "actions": [[2, 1, 0], ...]}

An acknowledged reading is on disk. A room repeats a reading until it is
acknowledged, and repeats are harmless because each has a sequence number.

Started with --secret-file, the server only lets in rooms that send their own token
in "hello". Tokens are only safe over TLS, so both are needed to listen beyond this
computer.
"""

import argparse
import asyncio
import gc
import hmac
import json
import logging
import secrets
import socket
import ssl
import time
from collections import Counter, deque
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import numpy as np

from . import native
from .domain import Conditions, Room, number
from .journal import Journal
from .paths import ROOT
from .roommates import daily_routine

log = logging.getLogger("hostel_cooling.fleet")
HORIZON = 12
MAX_LINE = 4096
FRESH_S = 15 * 60  # older readings are stored but not planned from
DEFAULT_PROFILE = {"people": [{"target_c": 28, "sleep": [23, 7], "away": [9, 17]}]}


def room_token(secret, room):
    """A room's password. The server needs only the secret to check it."""
    return hmac.new(secret, room.encode(), "sha256").hexdigest()


class RoomProfile:
    """Checked settings, already in the layout the C++ planner reads."""

    def __init__(self, data):
        if not isinstance(data, dict) or set(data) - {"people", "room"}:
            raise ValueError("a profile holds people and room")
        people = data.get("people")
        if not isinstance(people, list) or not 1 <= len(people) <= 4:
            raise ValueError("a room holds 1 to 4 people")
        if not isinstance(data.get("room", {}), dict):
            raise ValueError("room must be an object")
        try:
            room = Room(**data.get("room", {}))
        except TypeError as exc:
            raise ValueError("unknown room field") from exc
        routines = [daily_routine(person) for person in people]
        self.data = data
        self.room = np.array(native.room_row(room), native.ROOM)
        self.people = np.array(
            [native.preference_row(p) for p, _ in routines], native.PREFERENCE
        )
        # activities[hour of day, person]
        self.activities = np.array(
            [[native.ACTIVITIES.index(a) for a in day] for _, day in routines]
        ).T


@dataclass
class RoomState:
    profile: RoomProfile
    seq: int = 0
    t: float = 0  # when the newest good reading was taken
    indoor_c: float | None = None
    rh: float | None = None
    suspect_c: float | None = None  # a jump waiting for a second reading to confirm it
    plan: tuple | None = None  # (local hour number, actions)
    link: "Link | None" = None

    def judge(self, reading, now):
        """Take a reading into account and say what became of it."""
        seq = reading.get("seq")
        if type(seq) is not int or not 0 < seq < 2**53:
            raise ValueError("seq must be a positive integer")
        if seq <= self.seq:
            return "duplicate"
        try:
            t = number(reading.get("t"), 0, now + 300, "t")
            indoor_c = number(reading.get("indoor_c"), 5, 50, "indoor_c")
            rh = number(reading.get("rh"), 1, 100, "rh")
        except ValueError:
            return "rejected"
        # Air in a room does not jump 5 °C between readings. A faulty sensor does.
        jumped = (
            self.indoor_c is not None
            and t - self.t < 600
            and abs(indoor_c - self.indoor_c) > 5
        )
        if jumped and (
            self.suspect_c is None or abs(indoor_c - self.suspect_c) > 1
        ):
            self.suspect_c = indoor_c
            return "suspect"
        self.suspect_c = None
        self.seq, self.t, self.indoor_c, self.rh = seq, t, indoor_c, rh
        return "stored"

    def saved(self):
        return [self.profile.data, self.seq, self.t, self.indoor_c, self.rh]


class SiteWeather:
    """Hourly forecast for the site. Keeps answering when the weather service is down."""

    def __init__(self, rows=(), utc_offset_s=0):
        self.hours = {}
        self.utc_offset_s = utc_offset_s
        self.update(rows)

    def update(self, rows):
        self.hours.update(rows)
        for hour in sorted(self.hours)[:-96]:
            del self.hours[hour]

    def local_hour(self, t):
        """Local hours since 1970, so 24 divides the days."""
        return int((t + self.utc_offset_s) // 3600)

    def at(self, hour):
        """The forecast, else the same hour on the nearest known day, else a default."""
        for days in (0, 1, -1, 2, -2, 3, -3):
            if hour - 24 * days in self.hours:
                return self.hours[hour - 24 * days]
        return Conditions(hour=hour % 24, solar_w_m2=400 if 8 <= hour % 24 < 18 else 0)

    def covers(self, hour):
        return all(h in self.hours for h in range(hour, hour + HORIZON))


class Link:
    """One room's connection."""

    def __init__(self, writer):
        self.writer = writer
        self.room = None

    def send(self, message):
        transport = self.writer.transport
        if transport.is_closing():
            return False
        # A room that stops reading must not fill the server's memory.
        if transport.get_write_buffer_size() > 65536:
            transport.abort()
            return False
        self.writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        return True


class Fleet:
    def __init__(
        self,
        folder,
        weather=None,
        clock=time.time,
        queue_size=4096,
        max_rooms=50_000,
        busy_retry_s=1,
        hello_timeout_s=10,
        plan_every_s=0.25,
        plan_threads=None,
        rotate_bytes=16_000_000,
        secret=None,
        tls=None,
    ):
        self.secret = secret
        self.tls = tls
        self.weather = weather or SiteWeather()
        self.clock = clock
        self.max_rooms = max_rooms
        self.busy_retry_s = busy_retry_s
        self.hello_timeout_s = hello_timeout_s
        self.plan_every_s = plan_every_s
        self.plan_threads = plan_threads
        self.rooms = {}
        self.dirty = {}  # rooms to plan, oldest first
        self.count = Counter()
        self.ack_ms = deque(maxlen=100_000)
        self.plan_ms = deque(maxlen=100_000)
        self.links = set()
        self.queue = asyncio.Queue(queue_size)
        self.journal = Journal(folder, rotate_bytes)
        self._wake = asyncio.Event()
        self._disk_work = None
        self._default = RoomProfile(DEFAULT_PROFILE)

    # Startup and shutdown

    async def start(self, host="127.0.0.1", port=0):
        self._recover()
        self.failed = asyncio.get_running_loop().create_future()
        self._tasks = [
            asyncio.create_task(self._guard(job()))
            for job in (self._store_forever, self._plan_forever)
        ]
        # When every room reconnects at once, let the system queue as many as it can.
        # Windows cuts any smaller number to 200 and refuses the rest.
        self.server = await asyncio.start_server(
            self._serve,
            host,
            port,
            limit=MAX_LINE,
            backlog=max(4096, socket.SOMAXCONN),
            ssl=self.tls,
        )
        self.port = self.server.sockets[0].getsockname()[1]

    async def _guard(self, job):
        """Any unexpected error stops the service.

        After a failed disk write nobody knows what was saved. Restarting from the
        journal is safe, because only saved readings were acknowledged.
        """
        try:
            await job
        except Exception as exc:
            log.exception("service stopped")
            if not self.failed.done():
                self.failed.set_exception(exc)

    async def stop(self):
        self.server.close()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._disk_work:
            await asyncio.wait([self._disk_work])
        for link in list(self.links):
            link.writer.transport.abort()
        self.journal.close()

    def _recover(self):
        records = self.journal.recover()
        for room, saved in (next(records) or {}).items():
            data, *values = saved
            self.rooms[room] = RoomState(RoomProfile(data), *values)
        for room, kind, *values in records:
            state = self._room(room)
            if kind == "profile":
                state.profile = RoomProfile(values[0])
            else:
                state.seq, state.t, state.indoor_c, state.rh = values
        self.dirty = {r: True for r, s in self.rooms.items() if s.indoor_c is not None}
        self._wake.set()

    def _room(self, room):
        return self.rooms.setdefault(room, RoomState(self._default))

    # Connections

    async def _serve(self, reader, writer):
        link = Link(writer)
        self.links.add(link)
        # Notice a room that vanished without closing its connection.
        writer.get_extra_info("socket").setsockopt(
            socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1
        )
        try:
            async with asyncio.timeout(self.hello_timeout_s) as limit:
                while line := await reader.readline():
                    self._receive(link, line, time.perf_counter())
                    if link.room:
                        limit.reschedule(None)
        except (ValueError, RecursionError) as exc:  # malformed or oversized message
            self.count["bad_messages"] += 1
            link.send({"type": "error", "error": str(exc)[:200]})
        except OSError:  # it broke, or said no hello in time
            pass
        finally:
            self.links.discard(link)
            state = self.rooms.get(link.room)
            if state and state.link is link:
                state.link = None
            writer.close()

    def _receive(self, link, line, received):
        message = json.loads(line)
        kind = message.get("type") if isinstance(message, dict) else None
        if kind == "stats" and (link.room or not self.secret):
            link.send(self.stats())
        elif kind == "hello":
            room = message.get("room")
            if not isinstance(room, str) or not 1 <= len(room) <= 64:
                raise ValueError("room must be a name of 1 to 64 characters")
            token = message.get("token")
            if self.secret and not (
                isinstance(token, str)
                and hmac.compare_digest(
                    token.encode(), room_token(self.secret, room).encode()
                )
            ):
                self.count["wrong_token"] += 1
                raise ValueError("wrong token")
            if link.room not in (None, room):
                raise ValueError("one room per connection")
            if room not in self.rooms and len(self.rooms) >= self.max_rooms:
                raise ValueError("the service is full")
            profile = message.get("profile")
            if profile is not None:
                profile = RoomProfile(profile)
            if self._enqueue(link, ("hello", room, profile), received):
                link.room = room  # its readings will queue behind this hello
        elif kind == "reading":
            if link.room is None:
                raise ValueError("say hello first")
            self._enqueue(link, ("reading", link.room, message), received)
        else:
            raise ValueError("unknown message type")

    def _enqueue(self, link, event, received):
        try:
            self.queue.put_nowait((link, event, received))
            return True
        except asyncio.QueueFull:
            # Say so at once, instead of letting every room wait longer and longer.
            self.count["busy"] += 1
            link.send({"type": "busy", "retry_s": self.busy_retry_s})
            return False

    # Storing. One task applies every event, so rooms need no locks.

    async def _on_disk(self, work, *args):
        """Run disk work on a thread. stop() waits for it, because cancelling cannot."""
        self._disk_work = asyncio.ensure_future(asyncio.to_thread(work, *args))
        await asyncio.shield(self._disk_work)

    async def _store_forever(self):
        while True:
            batch = [await self.queue.get()]
            while len(batch) < 2048 and not self.queue.empty():
                batch.append(self.queue.get_nowait())
            records, replies = [], []
            for link, (kind, room, value), received in batch:
                handle = self._hello if kind == "hello" else self._reading
                replies.append((link, handle(link, room, value, records), received))
            if records:
                await self._on_disk(self.journal.append, records)
                if self.journal.full:
                    state = {r: s.saved() for r, s in self.rooms.items()}
                    await self._on_disk(self.journal.compact, state)
                    self.count["snapshots"] += 1
            done = time.perf_counter()
            for link, reply, received in replies:
                if reply:
                    link.send(reply)
                self.ack_ms.append(1000 * (done - received))
            if self.dirty:
                self._wake.set()

    def _hello(self, link, room, profile, records):
        state = self._room(room)
        if state.link and state.link is not link:
            state.link.writer.transport.abort()  # the room reconnected
        state.link = link if link in self.links else None  # it may have left already
        if profile and profile.data != state.profile.data:
            state.profile = profile
            records.append([room, "profile", profile.data])
        state.plan = None  # send a plan even if it has not changed
        if state.indoor_c is not None:
            self.dirty[room] = True
        self.count["hellos"] += 1
        return {"type": "welcome", "seq": state.seq}

    def _reading(self, link, room, reading, records):
        state = self.rooms[room]
        if state.link is not link:
            # The room has reconnected and been told its newest stored reading. If this
            # one were stored now, the next reading would look like a repeat of it.
            self.count["from_old_connection"] += 1
            return None
        try:
            result = state.judge(reading, self.clock())
        except ValueError:
            result = "rejected"
        self.count[result] += 1
        if result == "stored":
            records.append(
                [room, "reading", state.seq, state.t, state.indoor_c, state.rh]
            )
            self.dirty[room] = True
        seq = reading.get("seq")
        return {
            "type": "ack",
            "seq": seq if type(seq) is int else None,
            "result": result,
        }

    # Planning

    async def _plan_forever(self):
        while True:
            await self._wake.wait()
            self._wake.clear()
            # Readings that arrive while planning are merged into the next round.
            rooms, self.dirty = self.dirty, {}
            now = self.clock()
            groups = {}
            for room in rooms:
                state = self.rooms[room]
                if now - state.t > FRESH_S:
                    self.count["too_old_to_plan"] += 1
                else:
                    groups.setdefault(len(state.profile.people), []).append(room)
            for names in groups.values():
                for i in range(0, len(names), 4096):
                    await self._plan(names[i : i + 4096], now)
            await asyncio.sleep(self.plan_every_s)

    async def _plan(self, names, now):
        states = [self.rooms[name] for name in names]
        hour = self.weather.local_hour(now)
        clock_hours = np.arange(hour, hour + HORIZON) % 24
        site = [
            native.hour_row(replace(self.weather.at(h), hour=h % 24))
            for h in range(hour, hour + HORIZON)
        ]
        inputs = (
            np.array([s.profile.room for s in states], native.ROOM),
            np.tile(np.array(site, native.HOUR), (len(states), 1)),
            np.array([s.profile.people for s in states], native.PREFERENCE),
            np.array([s.profile.activities[clock_hours] for s in states]),
            np.array(
                [(s.indoor_c, s.rh, *self._current(s, hour)) for s in states],
                native.START,
            ),
        )
        began = time.perf_counter()
        schedules, _, results = await asyncio.to_thread(
            native.plan_shared_batch, *inputs, threads=self.plan_threads
        )
        self.plan_ms.append(1000 * (time.perf_counter() - began))
        start = hour * 3600 - self.weather.utc_offset_s
        fans, windows, curtains = (
            schedules[name].tolist() for name in ("fan", "half_windows", "curtain")
        )
        for i, (state, status) in enumerate(
            zip(states, results["status"].tolist(), strict=True)
        ):
            if status:
                self.count["unplannable"] += 1
                continue
            self.count["plans"] += 1
            actions = [
                [f, w / 2, c]
                for f, w, c in zip(fans[i], windows[i], curtains[i], strict=True)
            ]
            if state.plan == (hour, actions):
                continue
            state.plan = hour, actions
            if state.link and state.link.send(
                {"type": "plan", "start": start, "actions": actions}
            ):
                self.count["plans_sent"] += 1

    @staticmethod
    def _current(state, hour):
        """What the room should be doing now, so that plans avoid needless switching."""
        if state.plan and 0 <= hour - state.plan[0] < HORIZON:
            return state.plan[1][hour - state.plan[0]]
        return 0, 0, 0

    def stats(self):
        def percentiles(values):
            if not values:
                return None
            p50, p99, top = np.percentile(list(values), (50, 99, 100)).tolist()
            return {
                "p50": round(p50, 2),
                "p99": round(p99, 2),
                "max": round(top, 2),
                "n": len(values),
            }

        return {
            "type": "stats",
            "rooms": len(self.rooms),
            "connected": sum(s.link is not None for s in self.rooms.values()),
            "queued": self.queue.qsize(),
            "count": dict(self.count),
            "ack_ms": percentiles(self.ack_ms),
            "plan_batch_ms": percentiles(self.plan_ms),
            "weather_known": self.weather.covers(
                self.weather.local_hour(self.clock())
            ),
            "recovered": self.journal.recovered,
        }


async def follow_weather(weather, fetch, every_s=1800):
    """Refresh the forecast. After a failure, retry sooner and keep the last one."""
    wait = 15
    while True:
        try:
            weather.update(await asyncio.to_thread(fetch))
            wait = 15
            await asyncio.sleep(every_s)
        except Exception as exc:  # the rooms need plans whatever went wrong
            log.warning("weather unavailable, using the last forecast: %r", exc)
            await asyncio.sleep(wait)
            wait = min(2 * wait, 900)


def open_meteo(weather, latitude, longitude):
    def fetch():
        from .weather import fetch_forecast

        rows, times, _ = fetch_forecast(latitude, longitude, Conditions(), 24)
        stamps = [datetime.fromisoformat(t) for t in times]
        weather.utc_offset_s = int(stamps[0].utcoffset().total_seconds())
        return {
            weather.local_hour(t.timestamp()): row
            for t, row in zip(stamps, rows, strict=True)
        }

    return fetch


def read_secret(path):
    """The secret in the file, which is created on first use."""
    try:
        with path.open("x", encoding="ascii") as file:
            file.write(secrets.token_hex(32))
        path.chmod(0o600)
    except FileExistsError:
        pass
    secret = path.read_bytes().strip()
    if len(secret) < 32:
        raise SystemExit(f"{path} is too short to be a secret")
    return secret


async def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8770)
    parser.add_argument("--data", type=Path, default=ROOT / "runtime/fleet")
    parser.add_argument("--latitude", type=float, default=28.37, help="default Pilani")
    parser.add_argument("--longitude", type=float, default=75.60)
    parser.add_argument("--no-weather", action="store_true", help="never go online")
    parser.add_argument("--queue", type=int, default=4096)
    parser.add_argument("--threads", type=int, help="planner threads")
    parser.add_argument("--secret-file", type=Path, help="let in only rooms with a token")
    parser.add_argument("--cert", type=Path, help="TLS certificate")
    parser.add_argument("--key", type=Path, help="TLS private key")
    parser.add_argument("--token", metavar="ROOM", help="print this room's token and stop")
    args = parser.parse_args()
    secret = read_secret(args.secret_file) if args.secret_file else None
    if args.token:
        if not secret:
            parser.error("--token needs --secret-file")
        print(room_token(secret, args.token))
        return
    tls = None
    if args.cert:
        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(args.cert, args.key)
    if args.host not in ("127.0.0.1", "localhost", "::1") and not (secret and tls):
        parser.error("listening beyond this computer needs --secret-file, --cert and --key")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    fleet = Fleet(
        args.data,
        queue_size=args.queue,
        plan_threads=args.threads,
        secret=secret,
        tls=tls,
    )
    await fleet.start(args.host, args.port)
    # Python's cyclic garbage collector stops everything while it walks all objects,
    # over 0.1 s with thousands of rooms. Almost nothing here forms cycles, so skip what
    # was loaded at startup and run it far less often.
    gc.collect()
    gc.freeze()
    gc.set_threshold(50_000)
    if not args.no_weather:
        fetch = open_meteo(fleet.weather, args.latitude, args.longitude)
        weather_task = asyncio.create_task(follow_weather(fleet.weather, fetch))
    log.info("room service on %s:%d, recovered %s", args.host, fleet.port, fleet.journal.recovered)
    try:
        await fleet.failed
    finally:
        if not args.no_weather:
            weather_task.cancel()
        await fleet.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
