"""Small offline contract checks; the full performance run is opt-in."""
import importlib.util
import os
import signal
import tempfile
import time
from pathlib import Path
import unittest
from unittest import mock

PATH = Path(__file__).with_name('bench_scale.py')
spec = importlib.util.spec_from_file_location('bench_scale', PATH)
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


class ScaleBenchmarkTests(unittest.TestCase):
    def test_page_is_deterministic_and_queries_are_rare(self):
        self.assertEqual(bench.page(0), bench.page(0))
        self.assertIn(bench.QUERY, bench.page(0))
        self.assertNotIn(bench.QUERY, bench.page(1))

    def test_full_small_run_is_isolated_and_checks_freshness(self):
        with mock.patch.dict(os.environ, {'OBSIDIAN_VAULT_PATH': '/not/a/vault'}):
            result = bench.run(12, 8)
        self.assertEqual(result['build']['pages'], 12)
        self.assertEqual(result['search']['first']['freshness'], 'current-by-stat')
        self.assertEqual(result['changed_search']['first']['freshness'], 'stale')
        self.assertEqual(result['after_rebuild']['first']['freshness'], 'current-by-stat')
        self.assertGreater(result['semantic']['cache_bytes'], 0)
        self.assertEqual(result['semantic']['gate_full_budget'], 'fallback: None')
        self.assertEqual(result['semantic']['gate_after_bm25_recall'], 'fallback: None')

    def test_production_gate_refuses_oversized_cache_without_search(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            cache = vault / 'chunks.json'
            cache.write_bytes(b'1234')
            class CLI:
                class INDEX_MODULE:
                    @staticmethod
                    def state_file(root, rel):
                        return cache
                class RETRIEVAL_MODULE:
                    DEFAULT_CHUNKS = 'chunks.json'
                @staticmethod
                def search(*args, **kwargs):
                    raise AssertionError('oversized cache must not trigger search')
            outcome = {}
            with mock.patch.object(bench.auto_recall, 'HYBRID_CACHE_BYTES_PER_SECOND', 1):
                try:
                    result = bench.auto_recall._hybrid_order(CLI, vault, bench.QUERY, {}, [],
                                                             time.monotonic(), 3.0, outcome)
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
            self.assertIsNone(result)
            self.assertIn('exceeds', outcome['hybrid'])


if __name__ == '__main__':
    unittest.main()
