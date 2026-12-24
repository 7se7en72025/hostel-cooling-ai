"""Random faults against the real room service. See tools/simulate_faults.py."""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from hostel_cooling import native
from hostel_cooling.journal import Journal, _encode
from tools.simulate_faults import simulate

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(
    native.available() or os.environ.get("REQUIRE_NATIVE_PLANNER"), "C++ planner is not built"
)
class FaultTests(unittest.TestCase):
    def tool(self, *arguments, **environment):
        return subprocess.run(
            [sys.executable, "tools/simulate_faults.py", *arguments],
            cwd=ROOT,
            env={**os.environ, **environment},
            capture_output=True,
            text=True,
            timeout=300,
        )

    def test_many_random_faults(self):
        result = self.tool("--seeds", "80")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("80 seeds, 0 failed", result.stdout)

    def test_a_seed_always_replays_the_same_way(self):
        runs = {self.tool("--seed", "7", PYTHONHASHSEED=h).stdout for h in ("1", "2")}
        self.assertEqual(len(runs), 1)
        self.assertIn("fingerprint", runs.pop())

    def test_the_simulator_notices_a_missing_disk_sync(self):
        def append_without_sync(journal, records):
            journal._file.write(_encode(records))
            journal._file.flush()

        with patch.object(Journal, "append", append_without_sync):
            self.assertTrue(any(simulate(seed)[0] for seed in range(20)))


if __name__ == "__main__":
    unittest.main()
