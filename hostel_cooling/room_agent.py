"""Runs in one room: sends readings, follows the plan, and copes without the server.

The agent, not the server, has the last word on every setting. It checks each action
against the rain, sleep and away rules, and uses a fixed schedule when it has no plan.
"""

import asyncio
import json
import random
import time
from collections import deque

from .domain import Action, Conditions
from .roommates import Roommate, daily_routine, shared_actions


class RoomAgent:
    def __init__(
        self,
        room,
        port,
        host="127.0.0.1",
        people=({"target_c": 28, "sleep": (23, 7), "away": (9, 17)},),
        utc_offset_s=0,
        clock=time.time,
        buffer=120,
        reply_timeout_s=10,
        max_wait_s=60,
        rng=random,
        token=None,
        tls=None,
        standby=None,
    ):
        self.room = room
        self.servers = [(host, port), *([standby] if standby else [])]
        self.server = 0  # which one to use now
        self.term = 0  # the newest term seen; an older server has been replaced
        self.people = [dict(p) for p in people]
        self.routines = [daily_routine(p) for p in self.people]
        self.utc_offset_s = utc_offset_s
        self.clock = clock
        self.reply_timeout_s = reply_timeout_s
        self.max_wait_s = max_wait_s
        self.rng = rng
        self.token = token
        self.tls = tls  # an ssl.SSLContext that trusts the server's certificate
        self.readings = deque(maxlen=buffer)  # unsent, oldest first; the oldest drop out
        self.seq = 0  # of the newest reading sent
        self.sending = None  # the reading waiting for an answer
        self.plan = None  # (start time, actions)
        self.results = {}
        self.connected = False
        self.last_error = None
        self._new = asyncio.Event()

    # Control

    def action(self, rain=False, now=None):
        """The setting to use now, and where it came from."""
        now = self.clock() if now is None else now
        hour = int((now + self.utc_offset_s) // 3600 % 24)
        activities = [day[hour] for _, day in self.routines]
        people = [Roommate(p, ()) for p, _ in self.routines]
        allowed = shared_actions(Conditions(hour=hour, rain=rain), people, activities)
        source, wanted = "schedule", None
        if self.plan:
            start, actions = self.plan
            index = int((now - start) // 3600)
            if 0 <= index < len(actions):
                source, wanted = "plan", actions[index]
        if wanted is None:
            asleep = "sleep" in activities
            wanted = (1 if asleep else 2, int(hour < 8 or hour >= 20), 8 <= hour < 19)
        fan, window, curtain = wanted
        nearest = min(
            allowed,
            key=lambda a: abs(a.fan - fan)
            + abs(a.window - window)
            + abs(a.curtain - curtain),
        )
        return nearest, source

    def accept_plan(self, message):
        """Keep a plan only if every action is one the hardware understands."""
        start, actions = message.get("start"), message.get("actions")
        if type(start) is not int or not isinstance(actions, list) or len(actions) > 24:
            return False
        try:
            checked = [Action(fan, window, curtain) for fan, window, curtain in actions]
        except (TypeError, ValueError):
            return False
        self.plan = start, [(a.fan, a.window, a.curtain) for a in checked]
        return True

    # Reporting

    def report(self, indoor_c, rh):
        self.readings.append({"t": self.clock(), "indoor_c": indoor_c, "rh": rh})
        self._new.set()

    async def run(self):
        """Stay connected until cancelled, waiting longer after each round of failures."""
        wait = 0.5
        while True:
            try:
                async with asyncio.timeout(self.reply_timeout_s):
                    reader, writer = await asyncio.open_connection(
                        *self.servers[self.server], ssl=self.tls
                    )
                try:
                    await self._session(reader, writer)
                finally:
                    writer.close()
            except Exception as exc:  # whatever went wrong, the cure is to reconnect
                self.last_error = exc
            if self.connected:
                self.connected = False
                wait = 0.5
            else:
                self.server = (self.server + 1) % len(self.servers)
                if self.server:  # try the other one before waiting longer
                    await asyncio.sleep(self.rng.uniform(0, 0.5))
                    continue
            # Random waits keep thousands of rooms from returning at the same moment.
            await asyncio.sleep(self.rng.uniform(0, wait))
            wait = min(2 * wait, self.max_wait_s)

    async def _session(self, reader, writer):
        answers = asyncio.Queue()
        tasks = [
            asyncio.create_task(self._listen(reader, answers)),
            asyncio.create_task(self._talk(writer, answers)),
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _listen(self, reader, answers):
        while line := await reader.readline():
            message = json.loads(line)
            if message["type"] == "plan":
                self.accept_plan(message)
            else:
                answers.put_nowait(message)
        raise EOFError("the server closed the connection")

    async def _ask(self, writer, answers, message, expected):
        """Send until the server has room for the message, and return its answer."""
        while True:
            writer.write(json.dumps(message).encode() + b"\n")
            async with asyncio.timeout(self.reply_timeout_s):
                answer = await answers.get()
            if answer["type"] == expected:
                return answer
            if answer["type"] != "busy":
                raise ValueError(f"unexpected answer: {answer}")
            await asyncio.sleep(self.rng.uniform(0, 2 * answer["retry_s"]))

    async def _talk(self, writer, answers):
        profile = {"people": self.people}
        hello = {"type": "hello", "room": self.room, "profile": profile}
        if self.token:
            hello["token"] = self.token
        welcome = await self._ask(writer, answers, hello, "welcome")
        if welcome["term"] < self.term:
            raise ValueError("this server has been replaced")
        self.term, known = welcome["term"], welcome["seq"]
        if self.sending and known >= self.seq:
            self.sending = None  # it was stored, only the answer got lost
        self.seq = max(self.seq, known)  # a restarted agent has lost count
        self.connected = True
        while True:
            if not self.sending:
                while not self.readings:
                    self._new.clear()
                    await self._new.wait()
                self.sending = self.readings.popleft()
                self.seq += 1
            reading = {"type": "reading", "seq": self.seq, **self.sending}
            result = (await self._ask(writer, answers, reading, "ack"))["result"]
            self.results[result] = self.results.get(result, 0) + 1
            self.sending = None
