"""Watch the room service look after a simulated hostel.

    python tools/live_demo.py          then open http://127.0.0.1:8780

The service and the software in each room are real. The rooms and students are
simulated, the weather is a real spring week in Pilani, and a day passes in about two
and a half minutes. Stop the server from the page to see the rooms carry on without it.
"""

import argparse
import asyncio
import json
import random
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from hostel_cooling.domain import Room  # noqa: E402
from hostel_cooling.fleet import Fleet, SiteWeather  # noqa: E402
from hostel_cooling.physics import step  # noqa: E402
from hostel_cooling.room_agent import RoomAgent  # noqa: E402
from hostel_cooling.roommates import Roommate  # noqa: E402
from tools.study_roommates import felt_above_target, weather  # noqa: E402

IST_S = 19800
WEEK = 3  # 22 to 28 March 2026, from 16 to 35 °C
TICK_MIN = 5
PAGE = Path(__file__).with_name("live_demo.html")


class SimulatedRoom:
    """The building and its students, which the service knows only through readings."""

    def __init__(self, number, port, clock, rng):
        self.name = f"{'ABCD'[number // 100 % 4]}-{number // 400 + 1}{number % 100:02}"
        self.rng = rng
        self.room = Room(
            ua_w_k=rng.uniform(35, 75),
            capacity_j_k=rng.uniform(1.5e6, 3e6),
            orientation=rng.choice(("north", "south", "east", "west")),
        )
        people = [
            {
                "target_c": rng.choice((26, 27, 28, 29)),
                "sleep": [rng.choice((22, 23, 0, 1)), rng.choice((6, 7, 8))],
                "away": rng.choice(([9, 13], [10, 16], [10, 17], [14, 16])),
            }
            for _ in range(rng.choice((1, 2, 2, 3)))
        ]
        self.agent = RoomAgent(
            self.name, port, people=people, utc_offset_s=IST_S, clock=clock, max_wait_s=4
        )
        self.people = [Roommate(p, ()) for p, _ in self.agent.routines]
        self.indoor_c, self.rh = rng.uniform(29, 33), 45
        self.fan_wh = 0
        self.view = None

    def tick(self, outside):
        action, source = self.agent.action(rain=outside.rain)
        doing = [day[int(outside.hour)] for _, day in self.agent.routines]
        before = self.state(outside)
        after, used = step(self.room, before, action, TICK_MIN, doing)
        self.indoor_c, self.rh = after.indoor_c, after.rh
        self.fan_wh += used["fan_wh"]
        felt = [
            felt_above_target(after, activity, self.room, action, person)
            for activity, person in zip(doing, self.people, strict=True)
            if activity != "away"
        ]
        self.view = [
            self.name,
            round(sum(felt) / len(felt), 1) if felt else None,
            round(self.indoor_c, 1),
            action.fan,
            action.window,
            action.curtain,
            int(self.agent.connected),
            int(source == "plan"),
        ]
        self.agent.report(round(self.indoor_c + self.rng.gauss(0, 0.1), 2), self.rh)

    def state(self, outside):
        return replace(outside, indoor_c=self.indoor_c, rh=self.rh)


class Demo:
    def __init__(self, folder, rooms, speed, port):
        self.folder, self.speed, self.port = folder, speed, port
        self.outside = weather(WEEK)
        self.begin = datetime(2026, 3, 22, 17, tzinfo=timezone(timedelta(seconds=IST_S)))
        self.midnight = self.begin.timestamp() - 17 * 3600
        self.started = time.monotonic()
        self.weather = SiteWeather(utc_offset_s=IST_S)
        self.fleet = None
        self.stored = self.last_rate = 0
        self.rooms = [
            SimulatedRoom(i, port, self.clock, random.Random(i)) for i in range(rooms)
        ]

    def clock(self):
        return self.begin.timestamp() + (time.monotonic() - self.started) * self.speed

    def outside_at(self, t):
        return self.outside[int((t - self.midnight) // 900) % len(self.outside)]

    def forecast(self):
        now = self.clock()
        first = self.weather.local_hour(now)
        self.weather.update(
            {first + i: self.outside_at(now - now % 3600 + 3600 * i) for i in range(24)}
        )

    async def start_server(self):
        if not self.fleet:
            fleet = Fleet(self.folder, self.weather, self.clock, plan_every_s=0.1)
            await fleet.start(port=self.port)
            self.fleet = fleet

    async def stop_server(self):
        if self.fleet:
            fleet, self.fleet = self.fleet, None
            await fleet.stop()

    async def run(self):
        self.tasks = [asyncio.create_task(r.agent.run()) for r in self.rooms]
        next_tick, last = time.monotonic(), (time.monotonic(), 0)
        while True:
            self.forecast()
            outside = self.outside_at(self.clock())
            for room in self.rooms:
                room.tick(outside)
            answered = sum(r.agent.results.get("stored", 0) for r in self.rooms)
            if time.monotonic() - last[0] >= 1:
                self.last_rate = (answered - last[1]) / (time.monotonic() - last[0])
                last = time.monotonic(), answered
            self.stored = answered
            next_tick += TICK_MIN * 60 / self.speed
            await asyncio.sleep(max(0.01, next_tick - time.monotonic()))

    def state(self):
        outside = self.outside_at(self.clock())
        now = datetime.fromtimestamp(self.clock(), self.begin.tzinfo)
        stats = self.fleet.stats() if self.fleet else {}
        return {
            "time": now.strftime("%A %H:%M"),
            "outdoor_c": round(outside.outdoor_c, 1),
            "server": bool(self.fleet),
            "stored": self.stored,
            "per_second": round(self.last_rate),
            "ack_ms": stats.get("ack_ms"),
            "recovered": stats.get("recovered", {}).get("records"),
            "fan_kwh": round(sum(r.fan_wh for r in self.rooms) / 1000, 1),
            "rooms": [r.view for r in self.rooms if r.view],
        }

    async def serve_page(self, reader, writer):
        try:
            async with asyncio.timeout(10):
                request = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            first, *lines = request.strip().split("\r\n")
            method, path, _ = first.split(" ")
            headers = {k.lower(): v for k, _, v in (h.partition(": ") for h in lines)}
            status, kind, body = await self.answer(method, path, headers)
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: {kind}; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
                "X-Content-Type-Options: nosniff\r\nConnection: close\r\n"
                "Content-Security-Policy: default-src 'none'; script-src 'unsafe-inline';"
                " style-src 'unsafe-inline'; connect-src 'self';"
                " frame-ancestors 'none'\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        except (OSError, ValueError, EOFError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    async def answer(self, method, path, headers):
        # Only this computer, and only the page itself, may use the buttons.
        own = {f"127.0.0.1:{self.page_port}", f"localhost:{self.page_port}"}
        origin = headers.get("origin")
        if headers.get("host") not in own or (
            origin and origin.removeprefix("http://") not in own
        ):
            return "403 Forbidden", "text/plain", b"This computer only"
        if (method, path) == ("GET", "/"):
            return "200 OK", "text/html", PAGE.read_bytes()
        if (method, path) == ("GET", "/state"):
            return "200 OK", "application/json", json.dumps(self.state()).encode()
        if (method, path) == ("POST", "/stop"):
            await self.stop_server()
            return "200 OK", "application/json", b"{}"
        if (method, path) == ("POST", "/start"):
            await self.start_server()
            return "200 OK", "application/json", b"{}"
        return "404 Not Found", "text/plain", b"Not found"

    async def open_page(self, port):
        self.page = await asyncio.start_server(self.serve_page, "127.0.0.1", port)
        self.page_port = self.page.sockets[0].getsockname()[1]


async def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rooms", type=int, default=300)
    parser.add_argument("--speed", type=float, default=600, help="times real time")
    parser.add_argument("--port", type=int, default=8780, help="for the page")
    parser.add_argument("--service-port", type=int, default=8771)
    args = parser.parse_args()
    if not 1 <= args.rooms <= 1600:
        parser.error("choose 1 to 1600 rooms")
    with tempfile.TemporaryDirectory() as folder:
        demo = Demo(folder, args.rooms, args.speed, args.service_port)
        demo.forecast()
        await demo.start_server()
        await demo.open_page(args.port)
        print(f"Open http://127.0.0.1:{demo.page_port} (Ctrl+C stops the demo)", flush=True)
        try:
            await demo.run()
        finally:
            await demo.stop_server()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
