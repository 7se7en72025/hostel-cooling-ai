"""Crash-safe storage for the room service.

Accepted events are appended to a log and synced to disk before anyone is told they
were stored. Each batch is one line with one checksum, so after a crash it is there in
full or not at all. A snapshot replaces old log files so that recovery stays short.
"""

import json
import os
import zlib
from pathlib import Path


class JournalError(RuntimeError):
    """The files are damaged in a way a crash cannot explain."""


def _encode(record):
    body = json.dumps(record, separators=(",", ":"), allow_nan=False).encode()
    return b"%08x %s\n" % (zlib.crc32(body), body)


def _decode(line):
    """The record, or None if the line is damaged or incomplete."""
    if len(line) < 11 or line[8:9] != b" " or not line.endswith(b"\n"):
        return None
    body = line[9:-1]
    try:
        return json.loads(body) if int(line[:8], 16) == zlib.crc32(body) else None
    except ValueError:
        return None


def _lock(file):
    """Take the file for this process. The system frees it when the process ends."""
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _sync_folder(folder):
    if os.name != "nt":  # Windows cannot sync a folder
        handle = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


class Journal:
    def __init__(self, folder, rotate_bytes=16_000_000):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.rotate_bytes = rotate_bytes
        self.recovered = {"records": 0, "torn_bytes": 0}
        self._file = None
        self._owner = None

    def _segment(self, number):
        return self.folder / f"log-{number:08}.jsonl"

    def _segments(self):
        return sorted(int(p.stem[4:]) for p in self.folder.glob("log-*.jsonl"))

    def recover(self):
        """Yield the snapshot (or None), then every later record, oldest first."""
        self._owner = (self.folder / "lock").open("ab")
        try:
            _lock(self._owner)
        except OSError as exc:
            self._owner.close()
            raise JournalError(f"{self.folder} is used by another server") from exc
        path = self.folder / "snapshot.json"
        snapshot, first = None, 0
        if path.exists():
            saved = _decode(path.read_bytes())
            if saved is None:
                raise JournalError(f"{path} is damaged")
            snapshot, first = saved["state"], saved["segment"]
        yield snapshot
        # A crash between writing a snapshot and tidying up leaves older logs behind.
        # Make sure the snapshot's new name is on disk before deleting them.
        _sync_folder(self.folder)
        for number in self._segments():
            if number < first:
                self._segment(number).unlink()
        numbers = self._segments()
        if numbers != list(range(first, first + len(numbers))) or (
            snapshot is not None and not numbers
        ):
            raise JournalError(f"log files are missing from {self.folder}")
        for number in numbers:
            yield from self._read(self._segment(number), last=number == numbers[-1])
        self._number = numbers[-1] if numbers else first
        self._open()

    def _read(self, path, last):
        data = path.read_bytes()
        offset = 0
        for line in data.splitlines(keepends=True):
            batch = _decode(line)
            if batch is None:
                break
            yield from batch
            self.recovered["records"] += len(batch)
            offset += len(line)
        rest = data[offset:]
        if not rest and not last:
            return
        # A batch is written only after the one before it is safely on disk, so a crash
        # can damage just the last. Anything else means the file was changed later.
        if not last or any(
            _decode(line) is not None for line in rest.splitlines(keepends=True)
        ):
            raise JournalError(f"{path} is damaged at byte {offset}")
        self.recovered["torn_bytes"] += len(rest)
        # What was just read may be in memory only, if the last server died before its
        # sync. Rooms are about to be told it is stored, so sync even an intact file.
        with path.open("r+b") as file:
            file.truncate(offset)
            os.fsync(file.fileno())

    def _open(self):
        self._file = self._segment(self._number).open("ab")
        _sync_folder(self.folder)

    def append(self, records):
        """Return only once every record is on disk."""
        self._file.write(_encode(records))
        self._file.flush()
        os.fsync(self._file.fileno())

    @property
    def full(self):
        return self._file.tell() >= self.rotate_bytes

    def compact(self, state):
        """Start a new log file, then replace all older ones with a snapshot.

        A crash at any point leaves either the old snapshot with every log, or the
        new snapshot with the new log.
        """
        self._file.close()
        self._number += 1
        self._open()
        temporary = self.folder / "snapshot.tmp"
        with temporary.open("wb") as file:
            file.write(_encode({"segment": self._number, "state": state}))
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.folder / "snapshot.json")
        _sync_folder(self.folder)
        for number in self._segments():
            if number < self._number:
                self._segment(number).unlink()

    def close(self):
        for file in (self._file, self._owner):
            if file:
                file.close()
