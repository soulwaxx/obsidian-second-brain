"""Small offline contract checks; the full performance run is opt-in."""
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
import unittest
from unittest import mock

PATH = Path(__file__).with_name('bench_scale.py')
sys.path.insert(0, str(PATH.parent))
import bench_scale as bench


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

    def test_removed_worker_arguments_cannot_overwrite_existing_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / 'vault'
            cache = vault / '.vault-meta/retrieval/chunks.json'
            cache.parent.mkdir(parents=True)
            cache.write_bytes(b'protected existing cache')
            result = subprocess.run([sys.executable, str(PATH), '--worker', 'semantic',
                                     '--vault', str(vault), '--size', '1'],
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(cache.read_bytes(), b'protected existing cache')
            with mock.patch.dict(os.environ, {'OBSIDIAN_VAULT_PATH': str(vault)}):
                bench.run(12, 8)
            self.assertEqual(cache.read_bytes(), b'protected existing cache')

    def test_real_recall_timeout_is_reported_without_gate_or_abort(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / '.vault-meta/retrieval').mkdir(parents=True)
            recall = bench.auto_recall.recall
            def timeout(*args, **kwargs):
                return recall(*args, **kwargs, deadline=0.005)
            with mock.patch.object(bench.auto_recall, 'recall', side_effect=timeout), \
                 mock.patch.object(bench.auto_recall, 'load_source', side_effect=lambda *args: time.sleep(0.1)), \
                 mock.patch.object(bench.auto_recall, '_hybrid_order', side_effect=AssertionError('gate called')):
                result = bench.worker('semantic', vault, 1, 8)
            self.assertGreaterEqual(result['bm25_recall_seconds'], 0)
            self.assertEqual(result['bm25_recall_outcome']['status'], 'failed')
            self.assertFalse(result['bm25_recall_has_block'])
            self.assertEqual(result['gate_full_budget'], 'not applicable: no recall block')
            self.assertEqual(result['gate_after_bm25_recall'], 'not applicable: no recall block')

    def test_completed_recall_without_block_is_not_applicable(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / '.vault-meta/retrieval').mkdir(parents=True)
            def no_block(*args, **kwargs):
                kwargs['outcome']['status'] = 'completed'
                return None
            with mock.patch.object(bench.auto_recall, 'recall', side_effect=no_block), \
                 mock.patch.object(bench.auto_recall, '_hybrid_order', side_effect=AssertionError('gate called')):
                result = bench.worker('semantic', vault, 1, 8)
            self.assertEqual(result['bm25_recall_outcome']['status'], 'completed')
            self.assertFalse(result['bm25_recall_has_block'])
            self.assertEqual(result['gate_full_budget'], 'not applicable: no recall block')
            self.assertEqual(result['gate_after_bm25_recall'], 'not applicable: no recall block')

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
