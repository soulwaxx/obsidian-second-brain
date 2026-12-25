import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import wiki_catalog as catalog


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / "vault"
        (self.vault / "wiki").mkdir(parents=True)

    def page(self, name):
        target = self.vault / "wiki" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("page", encoding="utf-8")
        return target

    def scan(self, **kwargs):
        return catalog.catalog(self.vault, **kwargs)

    def test_visibility_independent_of_indexes_and_page_contents(self):
        self.page("B.md")
        self.page("sub/a.MD")
        self.page("index.md")
        self.page("sub/LOG.MD")
        self.page("_plan.md")
        self.page(".private/secret.md")
        self.page("sub/.secret.md")
        self.page("sub/attachment.txt")
        self.page("back\\slash.md")
        self.page("control\nname.md")
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("private")
        (self.vault / "wiki" / "link").symlink_to(outside, target_is_directory=True)
        (self.vault / "wiki" / "link.md").symlink_to(outside / "secret.md")
        linked = self.page("hard.md")
        os.link(linked, self.vault / "wiki" / "hard-alias.md")
        self.assertEqual(self.scan()["paths"], ["wiki/B.md", "wiki/sub/a.MD"])
        self.assertFalse((self.vault / ".vault-meta").exists())

    def test_prefix_and_snapshot_pagination(self):
        for name in ("b.md", "sub/c.md", "sub/a.md", "sub/b.md"):
            self.page(name)
        first = self.scan(prefix="wiki/sub", limit=1)
        self.assertEqual(first["paths"], ["wiki/sub/a.md"])
        continuation = first["continuation"]
        second = self.scan(prefix="wiki/sub", limit=2, offset=continuation["offset"],
                           expected_snapshot=continuation["expectedSnapshot"])
        self.assertEqual(second["paths"], ["wiki/sub/b.md", "wiki/sub/c.md"])
        self.assertIsNone(second["continuation"])
        with self.assertRaises(catalog.CatalogChanged):
            self.scan(offset=1, expected_snapshot=first["snapshot"])
        self.page("sub/new.md")
        with self.assertRaises(catalog.CatalogChanged):
            self.scan(prefix="wiki/sub", offset=1, expected_snapshot=first["snapshot"])

    def test_unsafe_prefix_and_collisions_never_leak_paths(self):
        self.page("foo/a.md")
        self.page("foo/x.md")
        self.page("other/secret.md")
        # Avoid relying on a case-sensitive filesystem for directory aliases.
        with patch.object(catalog, "_identity", side_effect=lambda n: "alias" if n in {"foo", "other"} else n.casefold()):
            self.assertEqual(self.scan()["paths"], [])
            with self.assertRaises(catalog.CatalogError) as caught:
                self.scan(prefix="wiki/foo")
            self.assertNotIn("foo", str(caught.exception))
        for prefix in ("wiki/../other", "wiki/.private", "wiki//foo", "wiki/foo/", "wiki/LOG.md", "/wiki", "wiki/foo\\bar", "wiki/no-such-secret"):
            with self.subTest(prefix=prefix), self.assertRaises(catalog.CatalogError) as caught:
                self.scan(prefix=prefix)
            self.assertNotIn(prefix, str(caught.exception))
        with patch.object(catalog, "_identity", side_effect=lambda n: "alias" if n in {"a.md", "x.md"} else n.casefold()):
            self.assertEqual(self.scan(prefix="wiki/foo")["paths"], [])

    def test_shared_path_validation_and_no_content_reads(self):
        self.page('team/page.md')
        for prefix in ('wiki/LOG.md', 'wiki/_PLAN.MD/a', 'wiki/.hidden', 'wiki/a//b',
                       'wiki/a\\b', 'wiki/a\x7fb', 'wiki/a\ud800b', 'wiki/./a'):
            with self.subTest(prefix=prefix), self.assertRaises(catalog.CatalogError):
                self.scan(prefix=prefix)
        with patch.object(catalog.reads, 'read_snapshot', side_effect=AssertionError('content read')):
            self.assertEqual(self.scan(prefix='wiki/team')['paths'], ['wiki/team/page.md'])
        with patch.object(catalog, 'MAX_DEPTH', 1):
            with self.assertRaises(catalog.CatalogError):
                self.scan(prefix='wiki/team/sub')
        with patch.object(catalog, 'MAX_PATH_CHARS', 8):
            with self.assertRaises(catalog.CatalogError):
                self.scan(prefix='wiki/team')

    def test_limits_are_explicit_and_count_hidden_and_attachments(self):
        self.page(".hidden")
        self.page("attachment.txt")
        self.page("page.md")
        with patch.object(catalog, "MAX_ENTRIES", 3):
            with self.assertRaises(catalog.CatalogLimit):
                self.scan()
        self.page("sub/deep/page.md")
        with patch.object(catalog, "MAX_DEPTH", 1):
            with self.assertRaises(catalog.CatalogLimit):
                self.scan()
        with patch.object(catalog, "MAX_PATH_CHARS", 10):
            with self.assertRaises(catalog.CatalogLimit):
                self.scan()

    def test_serialized_page_limit_continues_without_omissions(self):
        for name in ("aa.md", "bb.md", "cc.md"):
            self.page(name)
        with patch.object(catalog, "MAX_PAGE_BYTES", 28):
            result = self.scan(limit=3)
            self.assertEqual(result["paths"], ["wiki/aa.md", "wiki/bb.md"])
            continuation = result["continuation"]
            result = self.scan(limit=3, offset=continuation["offset"], expected_snapshot=continuation["expectedSnapshot"])
            self.assertEqual(result["paths"], ["wiki/cc.md"])
            self.assertIsNone(result["continuation"])

    def test_invalid_inputs_and_sanitized_os_errors(self):
        for kwargs in ({"limit": True}, {"limit": 0}, {"limit": 101}, {"offset": -1},
                       {"offset": 1}, {"expected_snapshot": "x"}, {"prefix": None}):
            with self.subTest(kwargs=kwargs), self.assertRaises(catalog.CatalogError):
                self.scan(**kwargs)
        with patch.object(catalog.os, "scandir", side_effect=PermissionError("private/path")):
            with self.assertRaises(catalog.CatalogError) as caught:
                self.scan()
            self.assertNotIn("private/path", str(caught.exception))

    def test_detects_mutation_during_scan(self):
        self.page("a.md")
        original = catalog.os.stat
        mutated = False

        def changing_stat(path, *args, **kwargs):
            nonlocal mutated
            result = original(path, *args, **kwargs)
            if path == "a.md" and not mutated:
                mutated = True
                self.page("new.md")
            return result

        with patch.object(catalog.os, "stat", side_effect=changing_stat):
            with self.assertRaises(catalog.CatalogChanged):
                self.scan()

    def test_cross_directory_move_after_first_walk_refuses_snapshot(self):
        old = self.page("a/old.md")
        destination = self.vault / "wiki/b"
        destination.mkdir()
        b_info = destination.stat()
        original = catalog.os.scandir
        moved = False

        def move_before_b_scan(fd):
            nonlocal moved
            info = os.fstat(fd)
            if not moved and (info.st_dev, info.st_ino) == (b_info.st_dev, b_info.st_ino):
                os.rename(old, destination / "new.md")
                moved = True
            return original(fd)

        with patch.object(catalog.os, "scandir", side_effect=move_before_b_scan):
            with self.assertRaises(catalog.CatalogChanged):
                self.scan()
        self.assertTrue(moved)
        self.assertEqual(self.scan()["paths"], ["wiki/b/new.md"])

    def test_external_hardlink_changes_refuse_mixed_or_incomplete_inventory(self):
        a = self.page("a/shared.md")
        b = self.page("b/shared.md")
        external_a = Path(self.temp.name) / "external-a"
        external_b = Path(self.temp.name) / "external-b"
        b_info = b.parent.stat()
        directory_stamps = [catalog._stamp(parent.stat()) for parent in (a.parent, b.parent)]
        original_scandir = catalog.os.scandir
        original_open = catalog.os.open

        def no_page_open(name, *args, **kwargs):
            if isinstance(name, str) and name.casefold().endswith(".md"):
                raise AssertionError("catalog must not open page content")
            return original_open(name, *args, **kwargs)

        for initially_excluded in (False, True):
            with self.subTest(initially_excluded=initially_excluded):
                os.link(b, external_b)
                if initially_excluded:
                    os.link(a, external_a)
                moved = False

                def change_before_b_scan(fd):
                    nonlocal moved
                    info = os.fstat(fd)
                    if not moved and (info.st_dev, info.st_ino) == (b_info.st_dev, b_info.st_ino):
                        if initially_excluded:
                            external_a.unlink()
                        else:
                            os.link(a, external_a)
                        external_b.unlink()
                        moved = True
                    return original_scandir(fd)

                with patch.object(catalog.os, "scandir", side_effect=change_before_b_scan), \
                     patch.object(catalog.os, "open", side_effect=no_page_open):
                    with self.assertRaises(catalog.CatalogChanged):
                        self.scan()
                self.assertTrue(moved)
                self.assertEqual([catalog._stamp(parent.stat()) for parent in (a.parent, b.parent)], directory_stamps)
                if external_a.exists():
                    external_a.unlink()
                self.assertEqual(self.scan()["paths"], ["wiki/a/shared.md", "wiki/b/shared.md"])

    def test_output_is_bounded_and_json_serializable(self):
        for i in range(100):
            self.page(f"{i:03d}" + "é" * 80 + ".md")
        result = self.scan(limit=100)
        self.assertLess(len(json.dumps(result, ensure_ascii=True).encode()), 64 * 1024)
        self.assertIsNotNone(result["continuation"])


if __name__ == "__main__":
    unittest.main()
