"""A second computer that keeps a live copy of the room service and can take over.

The main server confirms a reading only when both computers have it on disk. So:

* if the main server goes silent, the standby has every confirmed reading and may
  take over without asking anyone;
* a main server that is only cut off cannot confirm anything on its own, so two
  servers can never both confirm readings.

The price is that readings wait whenever either computer is down. Each takeover raises
the "term". Rooms and standbys refuse a server from an earlier term.

    main:    {"type": "copy", "term": 1, "history": "9f..."}
    standby: {"type": "ready"}, or {"type": "in_charge", "term": 2} if it took over
    main:    {"rooms": {...}} as often as needed, then {"install": true}
    main:    {"records": [...]} for each batch; an empty one shows it is still there
    standby: {"stored": true} after each install or batch is on disk
"""

import asyncio
import hmac
import json
import logging
import random
import socket

from .journal import Journal

log = logging.getLogger("hostel_cooling.fleet")
MAX_LINE = 32_000_000
ROOMS_PER_LINE = 1000


class Replaced(RuntimeError):
    """Another server is in charge now."""


def apply(state, record):
    """Bring the saved state {room: [profile, seq, t, indoor_c, rh]} up to date.

    The entry "", which no room can be called, holds [term, history, sole]. The history
    is a random name for this set of data, so that copies are never mixed up. "sole" is
    true from a takeover until this computer gets a standby of its own: nobody else can
    have newer data.
    """
    room, kind, *values = record
    if kind == "term":
        state[room] = values
        return
    saved = state.setdefault(room, [None, 0, 0, None, None])
    if kind == "profile":
        saved[0] = values[0]
    else:
        saved[1:] = values


class Copier:
    """The main server's side: sends every batch to the standby and waits for it."""

    def __init__(self, host, port, timeout_s=10, token=None, tls=None, rng=random):
        self.host, self.port = host, port
        self.timeout_s = timeout_s
        self.token = token
        self.tls = tls  # an ssl.SSLContext that trusts the standby's certificate
        self.rng = rng
        self.connected = False  # the standby has everything
        self._warned = False
        self._reader = self._writer = None

    async def store(self, records, state):
        """Return once the standby has these records on disk, however long it takes."""
        while True:
            try:
                if self.connected:
                    await self._store({"records": records})
                else:
                    # The full state, so it no longer matters what the standby missed.
                    await self._connect(state())
                return
            except (OSError, EOFError, ValueError) as exc:
                if not self._warned:
                    log.warning("no standby, so no reading is confirmed: %r", exc)
                    self._warned = True
                self.close()
            await asyncio.sleep(self.rng.uniform(0.1, 1))

    async def _connect(self, state):
        async with asyncio.timeout(self.timeout_s):
            self._reader, self._writer = await asyncio.open_connection(
                self.host, self.port, ssl=self.tls, limit=MAX_LINE
            )
        term, history, _ = state[""]
        hello = {"type": "copy", "term": term, "history": history, "token": self.token}
        answer = await self._exchange(hello)
        if answer.get("type") == "in_charge":
            raise Replaced(
                f"{self.host}:{self.port} is in charge (term {answer.get('term')}, this "
                f"server has term {term}). Start this one with --follow to make it the standby"
            )
        if answer.get("type") != "ready":
            raise ValueError(f"the standby refused: {answer}")
        rooms = list(state.items())
        for i in range(0, len(rooms), ROOMS_PER_LINE):
            await self._send({"rooms": dict(rooms[i : i + ROOMS_PER_LINE])})
        await self._store({"install": True})
        self.connected, self._warned = True, False
        log.info("the standby has a full copy")

    async def _send(self, message):
        self._writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        async with asyncio.timeout(self.timeout_s):
            await self._writer.drain()

    async def _exchange(self, message):
        await self._send(message)
        async with asyncio.timeout(self.timeout_s):
            line = await self._reader.readline()
        if not line.endswith(b"\n"):
            raise EOFError("the standby closed the connection")
        return json.loads(line)

    async def _store(self, message):
        answer = await self._exchange(message)
        if answer != {"stored": True}:
            raise ValueError(f"the standby did not store it: {answer}")

    def close(self):
        self.connected = False
        if self._writer:
            self._writer.transport.abort()
        self._reader = self._writer = None


class Standby:
    """The copy's side: stores what the main server sends until that goes silent."""

    def __init__(
        self, folder, takeover_s=10, rotate_bytes=16_000_000, token=None, tls=None
    ):
        self.journal = Journal(folder, rotate_bytes)
        self.takeover_s = takeover_s
        self.token = token
        self.tls = tls
        self.state = {}  # exactly what is on disk
        # Only a copy that has been complete since this start may take over by itself.
        # Before that, the main server may have been running without it.
        self.complete = False
        self._source = None  # the main server's connection
        self._heard = 0
        self._busy = asyncio.Lock()
        self._links = {}

    async def start(self, host="127.0.0.1", port=0):
        records = self.journal.recover()
        self.state = next(records) or {}
        for record in records:
            apply(self.state, record)
        self.failed = asyncio.get_running_loop().create_future()
        self.server = await asyncio.start_server(
            self._serve, host, port, limit=MAX_LINE, ssl=self.tls
        )
        self.port = self.server.sockets[0].getsockname()[1]

    def _hear(self):
        self._heard = asyncio.get_running_loop().time()

    async def wait_until_needed(self):
        """Return when the main server has been silent for too long."""
        if self.state.get("", [0, "", False])[2]:
            return  # it stopped during or after a takeover, so it is still in charge
        now = asyncio.get_running_loop().time
        while True:
            left = self._heard + self.takeover_s - now() if self.complete else 1
            if left <= 0:
                async with self._busy:  # a write in progress must finish first
                    if self._heard + self.takeover_s <= now():
                        self._source = None  # nothing more is accepted
                        return
                continue
            await asyncio.wait([self.failed], timeout=left)
            if self.failed.done():
                self.failed.result()

    async def stop(self):
        self.server.close()
        async with self._busy:
            self._source = None
        for writer in list(self._links):
            writer.transport.abort()
        self.journal.close()

    async def _serve(self, reader, writer):
        self._links[writer] = True
        writer.get_extra_info("socket").setsockopt(
            socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1
        )
        try:
            async with asyncio.timeout(10):
                hello = json.loads(await reader.readline())
            refusal = self._refuse(hello)
            self._answer(writer, refusal or {"type": "ready"})
            if not refusal:
                if self._source:
                    self._source.transport.abort()
                self._source = writer
                self._hear()
                await self._copy(reader, writer)
        except (OSError, EOFError, ValueError, RecursionError) as exc:
            log.info("connection to the standby ended: %r", exc)
        finally:
            del self._links[writer]
            writer.close()

    @staticmethod
    def _answer(writer, message):
        writer.write(json.dumps(message).encode() + b"\n")

    def _refuse(self, hello):
        if not isinstance(hello, dict) or hello.get("type") != "copy":
            return {"type": "error", "error": "this is a standby, use the main server"}
        token = hello.get("token")
        if self.token and not (
            isinstance(token, str)
            and hmac.compare_digest(token.encode(), self.token.encode())
        ):
            return {"type": "error", "error": "wrong token"}
        if "" in self.state:
            term, history, _ = self.state[""]
            if hello.get("history") != history:
                return {"type": "error", "error": "this folder holds another service's data"}
            if type(hello.get("term")) is not int or hello["term"] < term:
                return {"type": "in_charge", "term": term}
        return None

    async def _copy(self, reader, writer):
        incoming, installed = {}, False
        while line := await reader.readline():
            message = json.loads(line)
            if "rooms" in message:
                if self._source is writer:
                    self._hear()
                incoming.update(message["rooms"])
                continue
            async with self._busy:
                if self._source is not writer:
                    return  # a newer connection, or a takeover, has replaced this one
                self._hear()
                if message.get("install"):
                    await self._on_disk(self.journal.compact, incoming)
                    self.state, incoming = incoming, {}
                    installed = self.complete = True
                elif installed:
                    await self._store(message["records"])
                else:
                    raise ValueError("records before a full copy")
                self._hear()
            self._answer(writer, {"stored": True})

    async def _store(self, records):
        if not records:
            return
        await self._on_disk(self.journal.append, records)
        for record in records:
            apply(self.state, record)
        if self.journal.full:
            await self._on_disk(self.journal.compact, self.state)

    async def _on_disk(self, work, *args):
        """After a failed write nobody knows what was saved, so stop."""
        try:
            await asyncio.to_thread(work, *args)
        except Exception as exc:
            if not self.failed.done():
                self.failed.set_exception(exc)
            raise
