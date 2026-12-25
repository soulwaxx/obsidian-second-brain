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

    def test_aba_during_parse_uses_hashed_buffer(self):
        path = self.write("a.md", "---\ntype: concept\nstatus: draft\n---\n# Original\n")
        initial = path.read_bytes()
        original_parse = bench.parse_page
        def mutate(data, *args):
            path.write_text("---\ntype: concept\nstatus: stable\n---\n# Changed!\n")
            page = original_parse(data, *args)
            path.write_bytes(initial)
            return page
        with patch.object(bench, "parse_page", side_effect=mutate):
            report = self.cache.scan(self.root)
        doc = next(iter(self.cache.documents.values()))
        self.assertIn(("original",), doc.page.headings)
        self.assertEqual(doc.status, "draft")
        self.assertEqual(doc.digest, bench.hashlib.sha256(initial).hexdigest())
        self.assertEqual(report, bench.lint.lint_vault(self.root, as_of="2026-01-01"))

    def test_buffer_decoding_matches_reference(self):
        path = self.root / "wiki" / "a.md"
        path.write_bytes(b"\xef\xbb\xbf---\r\ntype: concept\r\nstatus: draft\r\n---\r\n# Title\rtext\r")
        self.parity()
        self.parity()

    def test_changed_fingerprint_during_read_reports_error(self):
        self.write("a.md", "---\ntype: concept\n---\n# Title\n")
        with patch.object(bench, "fingerprint", side_effect=[(1, 2, 3, 4, 5), (1, 2, 3, 4, 6)]):
            report = self.cache.scan(self.root)
        self.assertEqual(len(report["read_errors"]), 1)
        self.assertFalse(self.cache.documents)
        self.parity()

    def test_warm_metadata_reused_and_edit_parity(self):
        path = self.write("a.md", "---\ntype: concept\nstatus: unusual\nresource: missing.md\n---\n# Title\ntext\n")
        self.parity()
        validator = bench.lint._validator()
        with (patch.object(bench, "parse_page", wraps=bench.parse_page) as page,
              patch.object(validator, "_parse_frontmatter_yaml", wraps=validator._parse_frontmatter_yaml) as yaml,
              patch.object(bench.lint, "_status_outside_vocabulary", wraps=bench.lint._status_outside_vocabulary) as status,
              patch.object(bench.lint, "_orphan_candidate", wraps=bench.lint._orphan_candidate) as eligible):
            warm = self.cache.scan(self.root)
            self.assertEqual((page.call_count, yaml.call_count, status.call_count, eligible.call_count), (0, 0, 0, 0))
        self.assertEqual(warm, bench.lint.lint_vault(self.root, as_of="2026-01-01"))
        self.assertEqual(warm["status_out_of_vocabulary"][0]["status"], "unusual")
        self.assertEqual(warm["orphans"], [{"path": "wiki/a.md"}])
        path.write_text("---\ntype: concept\nstatus: stable\nresource: target.md\n---\n# Changed\n[[target]]\n")
        self.write("target.md", "---\ntype: concept\n---\n# Target\ntext\n")
        edited = self.parity()
        self.assertFalse(edited["status_out_of_vocabulary"])
        self.assertNotIn({"path": "wiki/target.md"}, edited["orphans"])
        meta = self.root / "wiki" / "meta"
        meta.mkdir()
        path.rename(meta / "a.md")
        moved = self.parity()
        self.assertNotIn({"path": "wiki/meta/a.md"}, moved["orphans"])

    def test_small_benchmark(self):
        result = bench.run(4, 2)
        self.assertTrue(result["parity"])
        self.assertEqual(result["hits"], 11)
        self.assertEqual(result["misses"], 5)


if __name__ == "__main__":
    unittest.main()
