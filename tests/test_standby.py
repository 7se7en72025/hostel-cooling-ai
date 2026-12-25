"""A second computer must be able to take over without losing a confirmed reading."""

import asyncio
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path

from hostel_cooling import native
from hostel_cooling.fleet import Fleet, room_token
from hostel_cooling.room_agent import RoomAgent
from hostel_cooling.standby import Copier, Replaced, Standby

NOON = 1_782_100_800 // 86400 * 86400 + 12 * 3600


@unittest.skipUnless(
    native.available() or os.environ.get("REQUIRE_NATIVE_PLANNER"), "C++ planner is not built"
)
class StandbyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.tasks, self.running = [], []
        self.now = NOON

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for server in self.running:
            await server.stop()

    async def start(self, server, port=0):
        await server.start(port=port)
        self.running.append(server)
        return server

    async def stop(self, server):
        self.running.remove(server)
        await server.stop()

    async def standby(self, name="copy", takeover_s=0.5, **options):
        return await self.start(Standby(self.folder / name, takeover_s, **options))

    async def main(self, standby=None, name="main", port=0, token=None, **options):
        copier = standby and Copier("127.0.0.1", standby.port, timeout_s=2, token=token)
        fleet = Fleet(
            self.folder / name,
            clock=lambda: self.now,
            plan_every_s=0.01,
            heartbeat_s=0.05,
            copier=copier,
            **options,
        )
        return await self.start(fleet, port)

    def agent(self, name, main, standby):
        agent = RoomAgent(
            name,
            main.port,
            people=[{"target_c": 27, "sleep": [23, 7], "away": [9, 11]}],
            clock=lambda: self.now,
            reply_timeout_s=0.5,
            max_wait_s=0.2,
            standby=("127.0.0.1", standby.port),
        )
        self.tasks.append(asyncio.create_task(agent.run()))
        return agent

    async def until(self, condition):
        async with asyncio.timeout(15):
            while not condition():
                await asyncio.sleep(0.005)

    @staticmethod
    def sent(agents):
        return all(not a.readings and not a.sending and a.connected for a in agents)

    async def test_takeover_keeps_every_confirmed_reading(self):
        copy = await self.standby(rotate_bytes=2000)
        main = await self.main(copy, rotate_bytes=2000)
        agents = [self.agent(f"r{i}", main, copy) for i in range(20)]
        for round_ in range(10):
            self.now += 1
            for i, agent in enumerate(agents):
                agent.report(28 + i / 10 + round_ / 100, 50)
        await self.until(lambda: self.sent(agents))
        before = main._saved()
        self.assertEqual(copy.state, before)
        await self.stop(main)
        await asyncio.wait_for(copy.wait_until_needed(), 5)
        await self.stop(copy)
        after = await self.main(name="copy", port=copy.port, take_over=True)
        self.assertEqual(after.term, 2)
        self.assertEqual(after._saved(), before | {"": [2, before[""][1], True]})
        for agent in agents:
            agent.report(31, 45)
        await self.until(lambda: self.sent(agents) and all(a.term == 2 for a in agents))

        # The old main server comes back, still thinking it is in charge.
        old = await self.main(after, port=main.port)
        with self.assertRaisesRegex(Replaced, "is in charge"):
            await asyncio.wait_for(asyncio.shield(old.failed), 5)

    async def test_nothing_is_confirmed_without_the_standby(self):
        copy = await self.standby()
        main = await self.main(copy)
        agent = self.agent("a", main, copy)
        agent.report(30, 50)
        await self.until(lambda: self.sent([agent]))
        await self.stop(copy)
        agent.report(31, 50)
        await asyncio.sleep(1)
        self.assertEqual(agent.results, {"stored": 1})
        self.assertFalse(main.stats()["standby"])
        copy = await self.start(Standby(self.folder / "copy", 0.5), copy.port)
        await self.until(lambda: self.sent([agent]))
        self.assertEqual(copy.state, main._saved())

    async def test_a_restarted_standby_waits_for_the_main_server(self):
        copy = await self.standby()
        main = await self.main(copy)
        await self.until(lambda: copy.complete)
        await self.stop(main)
        await self.stop(copy)
        copy = await self.standby(takeover_s=0.05)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(copy.wait_until_needed(), 0.5)

    async def test_an_interrupted_takeover_is_finished(self):
        copy = await self.standby()
        main = await self.main(copy)
        await self.until(lambda: copy.complete)
        await self.stop(copy)
        taking_over = Fleet(self.folder / "copy", take_over=True)
        taking_over._recover()
        taking_over._begin_term()
        taking_over.journal.close()  # power fails before it serves anyone
        copy = await self.start(Standby(self.folder / "copy"), copy.port)
        await asyncio.wait_for(copy.wait_until_needed(), 1)
        with self.assertRaises(Replaced):
            await asyncio.wait_for(asyncio.shield(main.failed), 5)
        await self.stop(copy)
        # With a standby of its own it no longer knows that it has the newest data.
        again = await self.main(await self.standby("third"), "copy")
        self.assertFalse(again.sole)

    async def test_refuses_a_main_server_from_an_earlier_term(self):
        copy = await self.standby()
        newer = Copier("127.0.0.1", copy.port)
        await newer.store([], lambda: {"": [2, "x", False], "a": [None, 5, 1, 30, 50]})
        older = Copier("127.0.0.1", copy.port)
        with self.assertRaisesRegex(Replaced, "term 2, this server has term 1"):
            await older.store([], lambda: {"": [1, "x", False]})
        self.assertEqual(copy.state["a"][1], 5)
        newer.close()
        older.close()

    async def test_refuses_the_wrong_main_server(self):
        copy = await self.standby(token=room_token(b"secret", ""))
        for token in (None, room_token(b"secret", "a")):
            main = await self.main(copy, "stranger", token=token)
            await asyncio.sleep(0.2)
            self.assertEqual(copy.state, {})
            await self.stop(main)
        main = await self.main(copy, token=copy.token)
        await self.until(lambda: copy.complete)
        await self.stop(main)
        state = dict(copy.state)
        other = await self.main(copy, "other data", token=copy.token)
        await asyncio.sleep(0.2)
        self.assertEqual(copy.state, state)
        self.assertFalse(other.copier.connected)

    @unittest.skipUnless(shutil.which("openssl"), "openssl is needed to make a certificate")
    async def test_encrypted_copy(self):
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
        copy = await self.standby(tls=tls)
        wary = Copier("127.0.0.1", copy.port, tls=ssl.create_default_context())
        with self.assertRaises(ssl.SSLCertVerificationError):
            await wary._connect({"": [1, "x", False]})
        good = Copier("127.0.0.1", copy.port, tls=ssl.create_default_context(cafile=cert))
        await good.store([], lambda: {"": [1, "x", False]})
        self.assertTrue(copy.complete)
        good.close()

    async def test_a_room_that_finds_the_standby_is_turned_away(self):
        copy = await self.standby()
        reader, writer = await asyncio.open_connection("127.0.0.1", copy.port)
        writer.write(b'{"type":"hello","room":"a"}\n')
        self.assertEqual(json.loads(await reader.readline())["type"], "error")
        writer.close()

    async def test_a_room_refuses_a_replaced_server(self):
        main = await self.main()
        agent = self.agent("a", main, main)
        agent.term = 2
        await self.until(lambda: agent.last_error)
        self.assertIn("replaced", str(agent.last_error))
        self.assertFalse(agent.connected)


if __name__ == "__main__":
    unittest.main()
