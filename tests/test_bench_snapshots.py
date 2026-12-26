"""Contract and lifecycle correctness checks for the snapshot experiment."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bench_snapshots as bench

METHODS = ('hash', 'fingerprint', 'content', 'hybrid')


def page(text):
    return f'---\ntype: note\ntitle: Fixture\nlast_updated: 2026-01-01\n---\n# Fixture\n\n{text}\n'


class SnapshotExperimentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='snapshot-test-')
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        (self.vault / 'wiki').mkdir()
        self.a = self.vault / 'wiki/a.md'
        self.b = self.vault / 'wiki/b.md'
        self.a.write_text(page('alpha'))
        self.b.write_text(page('beta'))


    def test_changes_and_metadata_only(self):
        before = {m: bench.snapshot(self.vault, m) for m in METHODS}
        self.a.write_text(page('gamma'))
        self.b.unlink()
        (self.vault / 'wiki/c.md').write_text(page('created'))
        for method in METHODS:
            after = bench.snapshot(self.vault, method, before[method])
            self.assertEqual(bench.changed(before[method], after, method), {'wiki/a.md', 'wiki/b.md', 'wiki/c.md'})
        before = {m: bench.snapshot(self.vault, m) for m in METHODS}
        st = self.a.stat()
        os.utime(self.a, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000000))
        for method in METHODS:
            result = bench.changed(before[method], bench.snapshot(self.vault, method, before[method]), method)
            self.assertEqual(result, {'wiki/a.md'} if method == 'fingerprint' else set())

    def test_racing_edit_rejected_during_deep_read(self):
        original = bench.SOURCES.read_source
        def mutate(root, path, reserved):
            raw, fingerprint = original(root, path, reserved)
            if path == 'wiki/a.md':
                self.a.write_text(page('changed during scan'))
            return raw, fingerprint
        for method in ('hash', 'content', 'hybrid'):
            with self.subTest(method=method), mock.patch.object(bench.SOURCES, 'read_source', side_effect=mutate):
                # Force a different size even if this subtest follows a previous mutation.
                self.a.write_text(page(method))
                with self.assertRaises(ValueError):
                    bench.snapshot(self.vault, method)

    def test_hybrid_reused_page_changed_before_final_scan_is_rejected(self):
        start = bench.snapshot(self.vault, 'hybrid')
        class TrackingBaseline(dict):
            def __init__(self, values):
                super().__init__(values)
                self.reads = []

            def __getitem__(self, key):
                self.reads.append(key)
                return super().__getitem__(key)

        baseline = TrackingBaseline(start)
        original_scan = bench.SOURCES.scan
        scans = []
        def racing_scan(root, reserved):
            if scans:
                # The hybrid loop has reused the unchanged fingerprint and hash.
                self.a.write_text(page('changed between the two scans'))
            scanned = original_scan(root, reserved)
            scans.append(scanned)
            return scanned

        with mock.patch.object(bench.SOURCES, 'scan', side_effect=racing_scan), \
             mock.patch.object(bench.SOURCES, 'read_source', wraps=bench.SOURCES.read_source) as read:
            with self.assertRaisesRegex(ValueError, 'index sources changed while reading'):
                bench.snapshot(self.vault, 'hybrid', baseline)
        self.assertEqual(len(scans), 2)
        self.assertEqual(scans[0]['wiki/a.md'], start['wiki/a.md'][0])
        self.assertNotEqual(scans[1]['wiki/a.md'], scans[0]['wiki/a.md'])
        self.assertEqual(baseline.reads.count('wiki/a.md'), 2)
        read.assert_not_called()



    def test_hybrid_cannot_detect_fingerprint_collision(self):
        before = bench.snapshot(self.vault, 'hybrid')
        self.a.write_text(page('other'))
        # Model a filesystem or adversary presenting the old stat fingerprint.
        original_scan = bench.SOURCES.scan
        def collision(root, reserved):
            scanned = original_scan(root, reserved)
            scanned['wiki/a.md'] = before['wiki/a.md'][0]
            return scanned
        with mock.patch.object(bench.SOURCES, 'scan', side_effect=collision):
            after = bench.snapshot(self.vault, 'hybrid', before)
        self.assertEqual(bench.changed(before, after, 'hybrid'), set())
        self.assertNotEqual(before['wiki/a.md'][1], bench.snapshot(self.vault, 'hash')['wiki/a.md'])

    def test_benchmark_smoke(self):
        result = bench.benchmark(3, 10, 1)
        self.assertEqual(set(result['results']), set(METHODS))
        for row in result['results'].values():
            self.assertGreater(row['representationBytes'], 0)
            self.assertGreaterEqual(row['startMedianMs'], 0)


if __name__ == '__main__':
    unittest.main()
