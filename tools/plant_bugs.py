"""Check the fault simulator itself: plant one bug at a time and see if it notices.

Each bug is planted in a temporary copy, so your files are never changed.

    python tools/plant_bugs.py --seeds 80
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FLEET = "hostel_cooling/fleet.py"
JOURNAL = "hostel_cooling/journal.py"
AGENT = "hostel_cooling/room_agent.py"
STANDBY = "hostel_cooling/standby.py"

# Name: file, the correct code, the bug that replaces it.
BUGS = {
    "answer without a disk sync": (
        JOURNAL,
        "        self._file.flush()\n        os.fsync(self._file.fileno())\n",
        "        self._file.flush()\n",
    ),
    "answer before writing": (
        FLEET,
        "            try:\n                if records:\n                    await self._on_disk(self.journal.append",
        "            for link, reply, _ in replies:\n"
        "                link.send(reply)\n"
        "            replies = []\n"
        "            try:\n                if records:\n                    await self._on_disk(self.journal.append",
    ),
    "no sync during recovery": (
        JOURNAL,
        "            file.truncate(offset)\n            os.fsync(file.fileno())",
        "            file.truncate(offset)",
    ),
    "half-written line not cut off": (JOURNAL, "file.truncate(offset)", "pass"),
    "snapshot not synced": (
        JOURNAL,
        '"state": state}))\n            file.flush()\n            os.fsync(file.fileno())',
        '"state": state}))\n            file.flush()',
    ),
    "logs deleted before the snapshot": (
        JOURNAL,
        '        temporary = self.folder / "snapshot.tmp"',
        "        for number in self._segments():\n"
        "            if number < self._number:\n"
        "                self._segment(number).unlink()\n"
        '        temporary = self.folder / "snapshot.tmp"',
    ),
    "snapshot's log number ignored": (
        JOURNAL,
        'saved["state"], saved["segment"]',
        'saved["state"], 0',
    ),
    "replaced connection still accepted": (
        FLEET,
        "        if state.link is not link:\n            # The",
        "        if False:\n            # The",
    ),
    "last reading accepted twice": (FLEET, "if seq <= self.seq:", "if seq < self.seq:"),
    "old readings accepted": (FLEET, "if seq <= self.seq:", "if False:"),
    "room never resends": (AGENT, "if self.sending and known >= self.seq:", "if True:"),
    "room reuses old numbers": (AGENT, "self.seq = max(self.seq, known)", "pass"),
    "room skips the safety check": (
        AGENT,
        "return nearest, source",
        "return Action(fan, window, int(curtain)), source",
    ),
    "room waits forever for an answer": (
        AGENT,
        "async with asyncio.timeout(self.reply_timeout_s):\n                answer",
        "if True:\n                answer",
    ),
    "room forgets a reading when the server is busy": (
        AGENT,
        '            await asyncio.sleep(self.rng.uniform(0, 2 * answer["retry_s"]))',
        '            return {"type": expected, "seq": 0, "result": "stored"}',
    ),
    "answer before the standby has it": (
        FLEET,
        "                if copying:\n                    await copying\n",
        "",
    ),
    "standby confirms before writing": (
        STANDBY,
        "            async with self._busy:\n                if self._source is not writer:",
        '            self._answer(writer, {"stored": True})\n'
        "            async with self._busy:\n                if self._source is not writer:",
    ),
    "restarted standby takes over at once": (
        STANDBY,
        "self.complete = False",
        "self.complete = True",
    ),
    "standby still obeys the old main server": (
        STANDBY,
        'hello["term"] < term',
        'hello["term"] < 0',
    ),
    "welcome without asking the standby": (
        FLEET,
        "copying = self.copier and asyncio",
        "copying = self.copier and records and asyncio",
    ),
    "interrupted takeover not finished": (
        STANDBY,
        'if self.state.get("", [0, "", False])[2]:',
        "if False:",
    ),
}


def simulate(bug, first, seeds, workers):
    """The simulator's exit code and output, with the bug planted (or None)."""
    with tempfile.TemporaryDirectory() as folder:
        for name in ("hostel_cooling", "tools"):
            shutil.copytree(
                ROOT / name,
                Path(folder, name),
                ignore=shutil.ignore_patterns("__pycache__", "web"),
            )
        if bug:
            name, correct, wrong = BUGS[bug]
            path = Path(folder, name)
            code = path.read_text(encoding="utf-8")
            if code.count(correct) != 1:
                raise SystemExit(f"cannot plant '{bug}': {name} has changed")
            path.write_text(code.replace(correct, wrong), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", "tools/simulate_faults.py"]
            + ["--first", str(first), "--seeds", str(seeds), "--workers", str(workers)],
            cwd=folder,
            capture_output=True,
            text=True,
        )
        return result.returncode, result.stdout + result.stderr


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--first", type=int, default=0, help="first seed")
    parser.add_argument("--seeds", type=int, default=80, help="seeds to try for each bug")
    parser.add_argument("--only", help="plant only the bugs whose name contains this")
    args = parser.parse_args()
    bugs = [bug for bug in BUGS if not args.only or args.only in bug]
    workers = max(1, (os.cpu_count() or 4) // 5)

    def check(bug):
        return bug, *simulate(bug, args.first, args.seeds, workers)

    caught = 0
    with ThreadPoolExecutor(4) as pool:
        for bug, code, output in pool.map(check, [None, *bugs]):
            summary = [line for line in output.splitlines() if " seeds, " in line]
            if not summary:
                raise SystemExit(f"the simulator did not finish:\n{output[-2000:]}")
            if bug is None:
                if code:
                    raise SystemExit(f"the simulator fails without any bug:\n{output}")
                continue
            caught += code != 0
            print(f"{'caught' if code else 'MISSED':8}{bug:48}{summary[-1]}", flush=True)
    print(f"{caught} of {len(bugs)} caught, no false alarm without a bug")


if __name__ == "__main__":
    main()
