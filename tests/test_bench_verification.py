"""A08 snapshot experiment exercises the shipped validation and scoring paths."""
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import bench_verification as bench


class VerificationBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        bench.fixture(self.vault, 2)
        self.pages = bench.validated(self.vault)
        self.page = self.vault / 'wiki/page-000000.md'

    def baseline(self):
        return bench.retrieval.score_semantic_pages(self.pages, [1.0, 0.5], self.vault)

    def snapshot(self):
        return bench.prototype(self.vault, self.pages, [1.0, 0.5])

    def test_unchanged_rank_parity(self):
        self.assertEqual(len(self.pages), 2)
        self.assertEqual(self.baseline(), self.snapshot())

    def test_concurrent_mutation_is_rechecked(self):
        # Synchronize an actual writer after validation but before scoring/recheck.
        ready, done = threading.Event(), threading.Event()
        original = self.page.read_bytes()
        before = self.page.stat()
        def writer():
            ready.wait()
            self.page.write_bytes(original.replace(b'alpha', b'omega'))
            os.utime(self.page, ns=(before.st_atime_ns, before.st_mtime_ns))
            done.set()
        thread = threading.Thread(target=writer)
        thread.start()
        ready.set()
        self.assertTrue(done.wait(5))
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.baseline(), self.snapshot())
        self.assertNotIn('wiki/page-000000.md', [item[0] for item in self.snapshot()])

    def test_edit_during_guarded_recheck_is_rejected(self):
        started, finished = threading.Event(), threading.Event()
        original = self.page.read_bytes()
        real_read = os.read
        first = [True]
        def writer():
            if started.wait(5):
                self.page.write_bytes(original.replace(b'alpha', b'omega'))
                finished.set()
        def interrupted_read(fd, size):
            data = real_read(fd, size)
            if first[0]:
                first[0] = False
                started.set()
                if not finished.wait(5):
                    raise RuntimeError('writer did not finish')
            return data
        thread = threading.Thread(target=writer)
        thread.start()
        try:
            with patch.object(bench.retrieval_reads.os, 'read', side_effect=interrupted_read):
                result = self.snapshot()
        finally:
            started.set()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(finished.is_set())
        self.assertNotIn('wiki/page-000000.md', [item[0] for item in result])

    def test_deleted_and_symlinked_sources_rejected(self):
        self.page.unlink()
        self.assertEqual(self.baseline(), self.snapshot())
        target = self.vault / 'outside.md'
        target.write_text('outside', encoding='utf-8')
        self.page.symlink_to(target)
        self.assertEqual(self.baseline(), self.snapshot())
        self.assertNotIn('wiki/page-000000.md', [item[0] for item in self.snapshot()])

    def test_guarded_recheck_failure_is_closed(self):
        with patch.object(bench.retrieval_reads, 'read_snapshot', side_effect=bench.retrieval_reads.SourceChanged('race')):
            self.assertEqual(self.snapshot(), [])

    def test_profile_executes_actual_validation_and_recheck(self):
        report = bench.run(3, 2)
        self.assertEqual(report['actual_source_reads'], {'validation': 6, 'recheck': 6})
        self.assertTrue(report['ranking_parity'])
        self.assertTrue(report['profile_validation_top_cumulative'])


if __name__ == '__main__':
    unittest.main()
