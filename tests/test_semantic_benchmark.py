"""Semantic cache publication concurrency regression."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source
RETRIEVAL = load_source("semantic_score_contract", str(ROOT / "scripts/retrieval.py"))
CHUNKS = load_source(
    "integration_semantic_chunks", str(ROOT / "scripts/semantic-chunks.py"))


class SemanticIntegrationTests(unittest.TestCase):
    def test_semantic_scoring_rechecks_changed_deleted_and_symlinked_sources(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Path(temporary).resolve()
            (vault / "wiki").mkdir()
            page = vault / "wiki/page.md"
            source = "alpha evidence"
            page.write_text(source)
            pages = {"wiki/page.md": [{"pageHash": hashlib.sha256(source.encode()).hexdigest(),
                                      "vector": [1.0, 0.5]}]}
            score = lambda: RETRIEVAL.score_semantic_pages(pages, [1.0, 0.5], vault)
            self.assertEqual([row[0] for row in score()], ["wiki/page.md"])
            stat = page.stat()
            page.write_text("omega evidence")
            os.utime(page, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(score(), [])
            page.unlink()
            self.assertEqual(score(), [])
            outside = vault / "outside.md"
            outside.write_text(source)
            page.symlink_to(outside)
            self.assertEqual(score(), [])

    def test_concurrent_atomic_cache_publication_never_leaves_partial_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            vault = Path(temporary)
            (vault / "wiki").mkdir()
            barrier = threading.Barrier(2)
            outcomes = []

            def publish(value):
                barrier.wait()
                try:
                    CHUNKS.publish_cache(vault, {"version": CHUNKS.CACHE_VERSION,
                                                 "pages": {"writer": {"value": value}}})
                    outcomes.append("published")
                except (FileExistsError, ValueError):
                    outcomes.append("conflict")

            workers = [threading.Thread(target=publish, args=(value,)) for value in ("a", "b")]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(timeout=5)
            self.assertTrue(all(not worker.is_alive() for worker in workers))
            self.assertEqual(len(outcomes), 2)
            cache = json.loads((vault / ".vault-meta/retrieval/chunks.json").read_text(encoding="utf-8"))
            self.assertIn(cache["pages"]["writer"]["value"], {"a", "b"})
            self.assertFalse((vault / ".vault-meta/retrieval/chunks.json.tmp").exists())


if __name__ == "__main__":
    unittest.main()
