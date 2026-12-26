"""Manual throughput checks for the write-path secret scanner."""
import time
import unittest

from test_secret_scan import SCAN, pathological_inputs, private_key_inputs


class SecretScanThroughputTests(unittest.TestCase):
    def test_pathological_inputs_scan_in_linear_time(self):
        slowest = 0.0
        for unit, suffix, text in pathological_inputs():
            started = time.perf_counter()
            SCAN.scan_text(text)
            elapsed = time.perf_counter() - started
            slowest = max(slowest, elapsed)
            self.assertLess(elapsed, 0.5, f"{unit!r}+{suffix!r} took {elapsed:.2f}s")
        self.assertLess(slowest, 0.5)

    def test_private_key_headers_without_footers_scan_in_linear_time(self):
        for name, text in private_key_inputs().items():
            with self.subTest(name=name):
                started = time.perf_counter()
                findings = SCAN.scan_text(text)
                elapsed = time.perf_counter() - started
                self.assertTrue(findings)
                self.assertLess(elapsed, 1.0, f"{name} took {elapsed:.2f}s")


if __name__ == "__main__":
    unittest.main()
