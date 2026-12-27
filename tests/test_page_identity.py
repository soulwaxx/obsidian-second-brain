from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import maintenance
from page_identity import IdentityIndex, identity, valid_id


class PageIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name)
        (self.vault / "wiki").mkdir()

    def write_page(self, name, extra=""):
        path = self.vault / "wiki" / name
        path.write_text(f"---\ntype: Note\n{extra}---\n# Page\n", encoding="utf-8")
        return path

    def scan(self):
        pages, hashes = maintenance.scan(self.vault, include_links=False)
        return pages, dict(hashes)

    def test_valid_ids(self):
        for value in ("a", "page-123", "A.b_9", "x" * 128):
            self.assertTrue(valid_id(value))
        for value in (None, True, 1, "", "-x", "x/y", "x\n", "é", "x" * 129):
            self.assertFalse(valid_id(value))

    def test_move_path_reuse_and_external_history_key(self):
        old = self.write_page("old.md", "x-page-id: stable-1\n")
        pages, hashes = self.scan()
        before = identity(pages, hashes, page="wiki/old.md")
        old.rename(self.vault / "wiki/new.md")
        self.write_page("old.md", "x-page-id: other\n")
        pages, hashes = self.scan()
        index = IdentityIndex(pages)
        self.assertEqual(index.resolve(page="wiki/old.md", page_id=before["pageId"]), "wiki/new.md")
        after = identity(pages, hashes, page="wiki/old.md", page_id=before["pageId"])
        self.assertEqual(after["pageId"], before["pageId"])
        self.assertEqual(after["contentHash"], before["contentHash"])
        self.assertEqual(after["page"], "wiki/new.md")
        json.dumps(after)
        self.assertIsNone(index.resolve(page="wiki/old.md", page_id="missing"))

    def test_unassigned_migration_and_rollback(self):
        path = self.write_page("a.md")
        original = path.read_bytes()
        pages, hashes = self.scan()
        self.assertEqual(identity(pages, hashes, page="wiki/a.md")["pageId"], None)
        self.assertIsNone(IdentityIndex(pages).resolve(page_id="a"))
        self.write_page("a.md", "x-page-id: stable\n")
        pages, hashes = self.scan()
        self.assertEqual(identity(pages, hashes, page_id="stable")["page"], "wiki/a.md")
        path.write_bytes(original)
        pages, hashes = self.scan()
        self.assertEqual(identity(pages, hashes, page_id="stable")["status"], "missing")
        self.assertIsNone(identity(pages, hashes, page="wiki/a.md")["pageId"])

    def test_collisions_and_invalid_metadata_are_not_silently_selected(self):
        self.write_page("a.md", "x-page-id: duplicate\n")
        self.write_page("b.md", "x-page-id: duplicate\n")
        self.write_page("bad.md", "x-page-id: [invalid]\n")
        self.write_page("ok.md")
        pages, hashes = self.scan()
        index = IdentityIndex(pages)
        for kwargs in ({"page_id": "duplicate"}, {"page": "wiki/a.md"}, {"page": "wiki/bad.md"}):
            with self.assertRaises(ValueError):
                index.resolve(**kwargs)
        self.assertEqual(index.resolve(page="wiki/ok.md"), "wiki/ok.md")
        self.assertEqual(index.resolve(page="wiki/bad.md", page_id="duplicate-not-present"), None)
        with self.assertRaises(ValueError):
            identity(pages, hashes, page_id="duplicate")

    def test_invalid_queries_and_missing_hash(self):
        self.write_page("a.md", "x-page-id: stable\n")
        pages, hashes = self.scan()
        index = IdentityIndex(pages)
        for kwargs in ({}, {"page": "../a.md"}, {"page": "wiki/index.md"}, {"page_id": "bad id"},
                       {"page": "../bad", "page_id": "stable"}):
            with self.assertRaises(ValueError):
                index.resolve(**kwargs)
        self.assertIsNone(index.resolve(page="wiki/missing.md"))
        for bad in ({}, {"wiki/a.md": "sha256:" + "a" * 64}):
            with self.assertRaises(ValueError):
                identity(pages, bad, page_id="stable")
        self.assertEqual(identity(pages, hashes, page_id="absent"),
                         {"status": "missing", "page": None, "pageId": "absent", "contentHash": None})


if __name__ == "__main__":
    unittest.main()
