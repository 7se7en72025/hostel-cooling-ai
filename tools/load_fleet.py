"""Load test for the room service: many simulated rooms, each on its own connection.

    python tools/load_fleet.py --rooms 10000 --every 5
    python tools/load_fleet.py --rooms 10000 --every 5 --standby

Runs a real server process and several client processes on this computer, then
reports how long rooms waited for an answer. Rooms repeat and reorder some readings,
all reconnect at once, and the server is killed and restarted halfway through. With
--standby a second server keeps a copy, and takes over when the first one is killed.
Everything shares one computer, so there is no network delay and the clients compete
with the server for the processor. Room temperatures are made up.
"""

import argparse
import asyncio
import json
import multiprocessing
import os
import random
import socket
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Client:
    """A lighter RoomAgent that also misbehaves and measures waiting time."""

    def __init__(self, name, ports, every, rng):
        self.name, self.ports, self.every, self.rng = name, ports, every, rng
        self.server = 0
        self.people = [
            {
                "target_c": rng.choice((26, 27, 28, 29)),
                "sleep": [rng.choice((22, 23, 0)), rng.choice((6, 7, 8))],
                "away": [9, rng.choice((13, 15, 17))],
            }
            for _ in range(rng.choice((1, 2, 2, 3)))
        ]
        self.indoor_c = rng.uniform(26, 36)
        self.seq = self.acked = 0

    async def run(self, phase, waits, back, count):
        await asyncio.sleep(self.rng.uniform(0, phase["spread"]))
        delay = 0.5
        while time.time() < phase["until"]:
            self.joined = False
            try:
                await self.session(phase, waits, back, count)
                return
            except (OSError, EOFError) as exc:
                count["failed: " + type(exc).__name__] += 1
                if self.joined:
                    delay = 0.5
                else:
                    self.server = (self.server + 1) % len(self.ports)
                between = 0 < self.server and not self.joined
                pause = self.rng.uniform(0, 0.5 if between else delay)
                await asyncio.sleep(min(pause, max(0, phase["until"] - time.time())))
                if not between:
                    delay = min(60, 2 * delay)

    async def ask(self, reader, writer, message, count):
        data = json.dumps(message).encode() + b"\n"
        while True:
            writer.write(data)
            while True:
                async with asyncio.timeout(10):
                    line = await reader.readline()
                if not line.endswith(b"\n"):
                    raise EOFError
                answer = json.loads(line)
                if answer["type"] != "plan":
                    break
                count["plans"] += 1
            if answer["type"] == "error":
                raise EOFError(answer["error"])  # a standby that is not needed yet
            if answer["type"] != "busy":
                return answer
            count["busy"] += 1
            await asyncio.sleep(self.rng.uniform(0, 2 * answer["retry_s"]))

    async def session(self, phase, waits, back, count):
        # Each phase has its own source address, so that closed connections from the
        # last one do not use up the few thousand ports an address has.
        async with asyncio.timeout(10):
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", self.ports[self.server], local_addr=(phase["source"], 0)
            )
        # Close by reset, like a room that lost power. It also frees the port at once.
        linger = struct.pack("hh" if os.name == "nt" else "ii", 1, 0)
        writer.get_extra_info("socket").setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, linger
        )
        try:
            profile = {"people": self.people}
            hello = {"type": "hello", "room": self.name, "profile": profile}
            known = (await self.ask(reader, writer, hello, count))["seq"]
            if known < self.acked:
                count["LOST"] += 1
            self.seq = max(self.seq, known)
            count["connects"] += 1
            self.joined = True
            back.append(time.time())
            next_at = time.time() + self.rng.uniform(0, self.every)
            while next_at < phase["until"]:
                await asyncio.sleep(max(0, next_at - time.time()))
                next_at += self.every
                self.seq += 1
                self.indoor_c += self.rng.uniform(-0.2, 0.2)
                reading = {
                    "type": "reading",
                    "seq": self.seq,
                    "t": time.time(),
                    "indoor_c": round(min(45, max(15, self.indoor_c)), 2),
                    "rh": 50,
                }
                began = time.time(), time.perf_counter()
                answer = await self.ask(reader, writer, reading, count)
                waits.append((began[0], 1000 * (time.perf_counter() - began[1])))
                count[answer["result"]] += 1
                self.acked = self.seq
                if self.rng.random() < 0.05:  # repeat an old or a current reading
                    reading["seq"] = max(1, self.seq - self.rng.randrange(3))
                    answer = await self.ask(reader, writer, reading, count)
                    count["repeat " + answer["result"]] += 1
            await asyncio.sleep(max(0, phase["until"] - time.time()))
        finally:
            writer.close()


def client_process(number, rooms, ports, every, phases, results):
    async def main():
        rng = random.Random(number)
        clients = [Client(f"p{number}-{i}", ports, every, rng) for i in range(rooms)]
        for phase in phases:
            waits, back, count = [], [], Counter()
            await asyncio.sleep(max(0, phase["at"] - time.time()))
            await asyncio.gather(*(c.run(phase, waits, back, count) for c in clients))
            results.put((waits, back, count))

    asyncio.run(main())


def start_server(folder, port=0, *options):
    # In a Windows virtual environment sys.executable is a launcher, and killing it
    # would not wait for the real server. Start that directly, as multiprocessing does.
    python = getattr(sys, "_base_executable", sys.executable)
    process = subprocess.Popen(
        [python, "-m", "hostel_cooling.fleet", "--no-weather"]
        + ["--data", str(folder), "--port", str(port), *options],
        cwd=ROOT,
        env={**os.environ, "__PYVENV_LAUNCHER__": sys.executable},
        stderr=subprocess.PIPE,
        text=True,
    )
    line = process.stderr.readline()
    if "127.0.0.1:" not in line:
        raise SystemExit("the server did not start: " + line + process.stderr.read())
    return process, int(line.split("127.0.0.1:")[1].split(",")[0])


def kill_server(process):
    process.kill()
    process.wait()
    process.stderr.close()


async def ask_stats(port):
    for attempt in range(20):
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            break
        except OSError:
            if attempt == 19:
                raise
            await asyncio.sleep(0.1)
    writer.write(b'{"type":"stats"}\n')
    line = await reader.readline()
    writer.close()
    return json.loads(line)


def spread(values):
    values = sorted(values)
    if not values:
        return None
    at = {"p50": 0.5, "p99": 0.99, "max": 1}
    return {k: round(values[int(v * (len(values) - 1))], 1) for k, v in at.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rooms", type=int, default=10_000)
    parser.add_argument("--every", type=float, default=5, help="seconds between readings")
    parser.add_argument("--steady", type=float, default=15, help="seconds to measure")
    parser.add_argument("--clients", type=int, default=5, help="client processes")
    parser.add_argument("--threads", type=int, default=4, help="planner threads")
    parser.add_argument("--queue", type=int, default=4096)
    parser.add_argument("--standby", action="store_true", help="use two servers")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    # Windows accepts only about 400 new connections a second.
    settle = 8 + args.rooms / 300
    with tempfile.TemporaryDirectory() as folder:
        options = ["--queue", str(args.queue), "--threads", str(args.threads)]
        standby, ports = None, []
        if args.standby:
            standby, copy_port = start_server(Path(folder, "copy"), 0, *options, "--follow")
            options += ["--standby", f"127.0.0.1:{copy_port}"]
            ports = [copy_port]
        server, port = start_server(Path(folder, "main"), 0, *options)
        ports = [port, *ports]
        try:
            begin = time.time() + 3
            full = begin + settle  # everyone is connected
            again = full + args.steady + 1  # everyone reconnects
            kill = again + settle + args.steady
            phases = [
                {
                    "at": begin,
                    "spread": args.rooms / 350,
                    "until": again - 1,
                    "source": "127.0.0.2",
                },
                {
                    "at": again,
                    "spread": 0,
                    "until": kill + 5 + settle + 25 * args.standby,
                    "source": "127.0.0.3",
                },
            ]
            results = multiprocessing.Queue()
            clients = [
                multiprocessing.Process(
                    target=client_process,
                    args=(i, rooms, ports, args.every, phases, results),
                    daemon=True,
                )
                for i in range(args.clients)
                for rooms in [len(range(i, args.rooms, args.clients))]
            ]
            for client in clients:
                client.start()
            time.sleep(max(0, again - 2 - time.time()))
            stats = {"steady": asyncio.run(ask_stats(port))}
            time.sleep(max(0, kill - time.time()))
            stats["before kill"] = asyncio.run(ask_stats(port))
            kill_server(server)
            killed = time.time()
            if standby:
                for line in standby.stderr:
                    if "room service on" in line:
                        break
                port = copy_port
            else:
                server, _ = start_server(Path(folder, "main"), port, *options)
            restarted = time.time()
            time.sleep(max(0, phases[1]["until"] - 1 - time.time()))
            stats["after restart"] = asyncio.run(ask_stats(port))
            waits, back, count = [], [], Counter()
            for _ in range(len(phases) * args.clients):
                some_waits, some_back, some_count = results.get(timeout=60)
                waits += some_waits
                back += some_back
                count.update(some_count)
        finally:
            kill_server(server)
            if standby:
                kill_server(standby)
    report = {
        "rooms": args.rooms,
        "seconds_between_readings": args.every,
        "acknowledged_readings": count["stored"],
        "lost_acknowledged_readings": count["LOST"],
        "servers": 2 if args.standby else 1,
        "restart_or_takeover_s": round(restarted - killed, 2),
        "count": dict(count),
        "server": stats,
    }
    for name, start, end in (
        ("steady", full, again - 1),
        ("everyone reconnects at once", again, killed),
        ("server killed", killed, phases[1]["until"]),
    ):
        chosen = [ms for t, ms in waits if start <= t < end]
        returned = [t - start for t in back if start <= t < end]
        report[name] = {
            "readings_per_s": round(len(chosen) / (end - start)),
            "answer_ms": spread(chosen),
            "rooms_back": len(returned),
            "back_after_s": spread(returned),
        }
    text = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(text, encoding="utf-8")
    print(text)
    if count["LOST"]:
        raise SystemExit("acknowledged readings were lost")


if __name__ == "__main__":
    main()
