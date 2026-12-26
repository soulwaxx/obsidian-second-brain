"""Deterministic production recall admission contract."""
import sys
import tempfile
from pathlib import Path
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import auto_recall


class RecallBudgetTests(unittest.TestCase):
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
            with mock.patch.object(auto_recall, 'HYBRID_CACHE_BYTES_PER_SECOND', 1), \
                 mock.patch.object(auto_recall.time, 'monotonic', return_value=0):
                result = auto_recall._hybrid_order(CLI, vault, "quokka gateway migration", {}, [],
                                                   0, 3.0, outcome)
            self.assertIsNone(result)
            self.assertIn('exceeds', outcome['hybrid'])


if __name__ == "__main__":
    unittest.main()
