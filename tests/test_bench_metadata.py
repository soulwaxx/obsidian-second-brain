"""Parity checks for the non-production shared metadata experiment."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import bench_metadata as bench


class MetadataParityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "wiki").mkdir()
        self.cache = bench.MetadataPrototype()

    def write(self, name, text):
        path = self.root / "wiki" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def parity(self):
        report = self.cache.scan(self.root)
        self.assertEqual(report, bench.lint.lint_vault(self.root, as_of="2026-01-01"))
        return report

    def test_cross_page_targets_recomputed_even_when_source_is_cached(self):
        self.write("source.md", "---\ntype: concept\n---\n# Source\n[[target#Old]] [[nickname]]\n")
        target = self.write("target.md", "---\ntype: concept\naliases: [nickname]\n---\n# Old\ntext\n")
        self.assertFalse(self.parity()["dead_links"])
        target.write_text("---\ntype: concept\naliases: [other]\n---\n# New\ntext\n")
        report = self.parity()
        self.assertEqual(len(report["dead_links"]), 2)
        self.write("second.md", "---\ntype: concept\naliases: [nickname]\n---\n# Heading\ntext\n")
        self.assertEqual(len(self.parity()["dead_links"]), 1)
        target.unlink()
        self.assertEqual(len(self.parity()["dead_links"]), 1)
        self.write("target.md", "---\ntype: concept\n---\n# Old\ntext\n")
        self.assertFalse(self.parity()["dead_links"])
        self.write("third.md", "---\ntype: concept\naliases: [nickname]\n---\n# Heading\ntext\n")
        self.assertEqual(len(self.parity()["ambiguous_targets"]), 1)

    def test_hash_detects_changed_bytes_even_with_identical_stat_fingerprint(self):
        path = self.write("a.md", "---\ntype: concept\nstatus: stable\n---\n# Old\ntext\n")
        self.parity()
        old = next(iter(self.cache.documents.values()))
        path.write_text(path.read_text().replace("Old", "New"))
        os.utime(path, ns=(path.stat().st_atime_ns, old.stat[3]))
        with patch.object(bench, "fingerprint", return_value=old.stat):
            report = self.parity()
        new = next(iter(self.cache.documents.values()))
        self.assertNotEqual(old.digest, new.digest)
        self.assertIn(("new",), new.page.headings)
        self.assertEqual(report["summary"]["pages_scanned"], 1)

    def test_deletion_and_metadata_content(self):
        path = self.write("a.md", "---\ntype: concept\nstatus: draft\n---\n# Title\n[[missing]]\n")
        self.parity()
        doc = next(iter(self.cache.documents.values()))
        self.assertEqual(doc.frontmatter["type"], "concept")
        self.assertEqual(doc.status, "draft")
        self.assertTrue(doc.eligible)
        self.assertEqual(len(doc.links), 1)
        path.unlink()
        self.parity()
        self.assertFalse(self.cache.documents)

    def test_source_changes_during_parse_are_not_cached(self):
        path = self.write("a.md", "---\ntype: concept\n---\n# Original\n")
        original = bench.lint._page_metadata
        def mutate(*args):
            page = original(*args)
            path.write_text("---\ntype: concept\n---\n# Changed\n")
            return page
        with patch.object(bench.lint, "_page_metadata", side_effect=mutate):
            report = self.cache.scan(self.root)
        self.assertEqual(len(report["read_errors"]), 1)
        self.assertFalse(self.cache.documents)
        self.parity()

    def test_small_benchmark(self):
        result = bench.run(4, 2)
        self.assertTrue(result["parity"])
        self.assertEqual(result["hits"], 11)
        self.assertEqual(result["misses"], 5)


if __name__ == "__main__":
    unittest.main()
