"""The live demo page must show rooms carrying on while the server is stopped."""

import asyncio
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request

from hostel_cooling import native
from tools.live_demo import Demo


@unittest.skipUnless(
    native.available() or os.environ.get("REQUIRE_NATIVE_PLANNER"), "C++ planner is not built"
)
class LiveDemoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        asyncio.get_running_loop().set_debug(False)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.demo = Demo(temporary.name, 12, 3000, 0)
        self.demo.forecast()
        await self.demo.start_server()
        self.demo.port = self.demo.fleet.port
        for room in self.demo.rooms:
            room.agent.servers = [("127.0.0.1", self.demo.port)]
            room.agent.max_wait_s = 0.3
        await self.demo.open_page(0)
        self.running = asyncio.create_task(self.demo.run())

    async def asyncTearDown(self):
        for task in (self.running, *self.demo.tasks):
            task.cancel()
        await asyncio.gather(self.running, *self.demo.tasks, return_exceptions=True)
        self.demo.page.close()
        await self.demo.stop_server()

    async def ask(self, path, method="GET", **headers):
        url = f"http://127.0.0.1:{self.demo.page_port}{path}"
        request = urllib.request.Request(url, method=method, headers=headers)

        def send():
            with urllib.request.urlopen(request, timeout=5) as answer:
                return answer.read()

        return await asyncio.to_thread(send)

    async def until(self, condition):
        async with asyncio.timeout(15):
            while not condition(state := json.loads(await self.ask("/state"))):
                await asyncio.sleep(0.05)
        return state

    async def test_rooms_survive_a_stopped_server(self):
        self.assertIn(b"Hostel rooms, live", await self.ask("/"))
        await self.until(lambda s: len(s["rooms"]) == 12 and all(r[6] and r[7] for r in s["rooms"]))
        await self.ask("/stop", "POST")
        state = await self.until(lambda s: not any(r[6] for r in s["rooms"]))
        self.assertFalse(state["server"])
        self.assertTrue(all(r[7] for r in state["rooms"]))  # still on the last plan
        await self.ask("/start", "POST")
        state = await self.until(lambda s: all(r[6] for r in s["rooms"]))
        self.assertGreater(state["recovered"], 0)

    async def test_other_sites_cannot_use_the_page(self):
        for headers in ({"Host": "example.com"}, {"Origin": "http://example.com"}):
            with self.subTest(headers), self.assertRaises(urllib.error.HTTPError) as raised:
                await self.ask("/stop", "POST", **headers)
            self.assertEqual(raised.exception.code, 403)
        self.assertTrue(self.demo.fleet)


if __name__ == "__main__":
    unittest.main()
