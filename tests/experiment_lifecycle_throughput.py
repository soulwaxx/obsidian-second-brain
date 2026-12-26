"""Manual timing check for the required lifecycle large-batch regression."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


class LifecycleThroughputTests(unittest.TestCase):
    def test_large_batch_throughput(self):
        env = {**os.environ, "OSB_LIFECYCLE_THROUGHPUT_REPORT": "1"}
        result = subprocess.run([sys.executable, str(ROOT / "tests/test_wiki_lifecycle.py")],
                                cwd=ROOT, env=env, text=True, capture_output=True, check=True)
        measurements = [line.split("=", 1)[1] for line in result.stdout.splitlines()
                        if line.startswith("LIFECYCLE_LARGE_BATCH_SECONDS=")]
        self.assertEqual(len(measurements), 1)
        elapsed = float(measurements[0])
        self.assertLess(elapsed, 10, f"300 out-of-band pages took {elapsed:.1f}s")


if __name__ == "__main__":
    unittest.main()
