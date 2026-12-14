"""Snapshot freshness and two-slot history publication regressions."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from module_loading import load_source

B = load_source("snapshot_bm25", str(ROOT / "scripts/bm25-index.py"))
CLI = load_source("snapshot_cli", str(ROOT / "scripts/obsidian-second-brain.py"))


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        (self.vault / "wiki").mkdir()
        self.a = self.vault / "wiki/a.md"
        self.b = self.vault / "wiki/b.md"
        self.a.write_text("# Alpha\n## 2025-02-14\n~~obsolete quince~~\ncurrent apple\n", encoding="utf-8")
        self.b.write_text("# Beta\ncurrent banana\n", encoding="utf-8")
        B.build(self.vault)
        self.index = self.vault / B.DEFAULT_INDEX

    def load(self):
        return B.load_index(self.index)

    def sidecar(self, data):
        return self.index.with_name(B.bm25_history.sidecar_name(self.index.name, data["history"]["slot"]))

    def test_freshness_uses_stats_then_hashes_only_changed_metadata(self):
        data = self.load()
        with mock.patch.object(B.bm25_sources, "read_source", wraps=B.bm25_sources.read_source) as read:
            self.assertEqual(B.source_freshness(self.vault, data), "current-by-stat")
            read.assert_not_called()
            self.assertEqual(B.source_freshness(self.vault, data, deep=True), "current-by-hash")
            self.assertCountEqual([call.args[1] for call in read.call_args_list], ["wiki/a.md", "wiki/b.md"])
            read.reset_mock()
            st = self.a.stat()
            os.utime(self.a, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
            self.assertEqual(B.source_freshness(self.vault, data), "current-by-stat")
            self.assertEqual([call.args[1] for call in read.call_args_list], ["wiki/a.md"])
            self.assertTrue(B.query(data, "apple"))
            read.reset_mock()
            self.assertEqual(B.source_freshness(self.vault, data, deep=True), "current-by-hash")
            self.assertCountEqual([call.args[1] for call in read.call_args_list], ["wiki/a.md", "wiki/b.md"])

    def test_freshness_detects_restored_mtime_edit_add_delete_and_symlink(self):
        data = self.load()
        original = self.a.read_bytes()
        st = self.a.stat()
        self.a.write_bytes(original.replace(b"apple", b"peach"))
        os.utime(self.a, ns=(st.st_atime_ns, st.st_mtime_ns))
        after = self.a.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (st.st_size, st.st_mtime_ns))
        self.assertNotEqual(after.st_ctime_ns, st.st_ctime_ns)
        self.assertEqual(B.source_freshness(self.vault, data), "stale")
        self.a.write_bytes(original)
        B.build(self.vault)
        data = self.load()
        extra = self.vault / "wiki/extra.md"
        extra.write_text("new page", encoding="utf-8")
        self.assertEqual(B.source_freshness(self.vault, data), "stale")
        extra.unlink()
        self.b.unlink()
        self.assertEqual(B.source_freshness(self.vault, data), "stale")
        self.b.symlink_to(self.a)
        self.assertEqual(B.source_freshness(self.vault, data), "stale")

    def test_current_load_and_cli_never_open_history_date_validates_digest(self):
        data = self.load()
        side = self.sidecar(data)
        real_open = os.open
        opened = []
        def track_open(path, *args, **kwargs):
            opened.append(str(path))
            return real_open(path, *args, **kwargs)
        with mock.patch.object(os, "open", side_effect=track_open):
            current = self.load()
            result = CLI.search(self.vault, "apple", 10, hybrid=False)
        self.assertFalse(any(Path(name).name == side.name for name in opened))
        self.assertTrue(B.query(current, "apple"))
        self.assertEqual(B.query(current, "quince"), [])
        self.assertTrue(result["results"])
        historic = B.load_index(self.index, historical=True)
        self.assertTrue(B.query(historic, "quince"))
        dated = CLI.search(self.vault, "quince 2025-02-14", 10, hybrid=False)
        self.assertEqual(dated["view"], "historical")
        self.assertTrue(dated["results"])
        payload = side.read_bytes()
        for damaged in (bytes([payload[0] ^ 1]) + payload[1:], None):
            with self.subTest(damage="digest" if damaged else "missing"):
                if damaged is None:
                    side.unlink()
                else:
                    side.write_bytes(damaged)
                with self.assertRaises((ValueError, OSError)):
                    B.load_index(self.index, historical=True)
                failed = CLI.search(self.vault, "quince 2025-02-14", 10, hybrid=False)
                self.assertFalse(failed["results"])
                self.assertEqual(failed["freshness"], "unavailable")
                self.assertEqual(B.query(self.load(), "apple"), B.query(data, "apple"))
                self.assertTrue(CLI.search(self.vault, "apple", 10, hybrid=False)["results"])

    def test_doctor_rejects_same_size_history_corruption_and_startup_repairs_cache(self):
        sidecar = self.sidecar(self.load())
        payload = sidecar.read_bytes()
        sidecar.write_bytes(bytes([payload[0] ^ 1]) + payload[1:])
        config = self.vault / 'absent-agent-config.json'
        result = subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'),
                                 'doctor', '--json', '--config', str(config), '--vault', str(self.vault)],
                                check=True, text=True, capture_output=True)
        import json
        retrieval = json.loads(result.stdout)['readiness']['diagnostics']['retrieval']
        self.assertFalse(retrieval['ready'])
        self.assertIn('historical index', retrieval['reason'])
        status = CLI.LIFECYCLE_MODULE.heal_retrieval(self.vault, str(ROOT / 'scripts/bm25-index.py'), 4)
        self.assertEqual(status, 'rebuilt')
        self.assertTrue(B.query(B.load_index(self.index, historical=True), 'quince'))

    def test_unaddressable_backslash_name_does_not_strand_discovery(self):
        unsupported = self.vault / 'wiki/bad\\name.md'
        unsupported.write_text('should not be indexed', encoding='utf-8')
        B.build(self.vault)
        self.assertFalse(B.eligible(unsupported, self.vault))
        self.assertEqual(set(B.source_manifest(self.vault)), {'wiki/a.md', 'wiki/b.md'})
        self.assertTrue(B.query(self.load(), 'apple'))

    def test_failed_publication_preserves_active_then_rotates_two_slots(self):
        before = self.load()
        active = self.sidecar(before)
        primary_bytes, active_bytes = self.index.read_bytes(), active.read_bytes()
        real_replace = os.replace
        def fail_primary(src, dst, *args, **kwargs):
            if dst == self.index.name:
                raise OSError("simulated primary replace failure")
            return real_replace(src, dst, *args, **kwargs)
        with mock.patch.object(os, "replace", side_effect=fail_primary):
            with self.assertRaisesRegex(OSError, "simulated primary"):
                B.build(self.vault)
        self.assertEqual(self.index.read_bytes(), primary_bytes)
        self.assertEqual(active.read_bytes(), active_bytes)
        self.assertTrue(B.query(B.load_index(self.index, historical=True), "quince"))
        slots = [before["history"]["slot"]]
        for _ in range(3):
            B.build(self.vault)
            current = self.load()
            slots.append(current["history"]["slot"])
            self.assertTrue(B.query(B.load_index(self.index, historical=True), "quince"))
        self.assertEqual(slots, [slots[0], 1 - slots[0], slots[0], 1 - slots[0]])
        self.assertEqual({p.name for p in self.index.parent.glob(self.index.name + ".history-*")},
                         {B.bm25_history.sidecar_name(self.index.name, n) for n in (0, 1)})

    def test_exclusion_diagnostics_cover_sidecars_and_staging_names(self):
        def git(*args):
            return subprocess.run(['git', '-C', str(self.vault), *args], check=True, capture_output=True)

        git('init', '-q')
        ignores = self.vault / '.gitignore'
        slot = '.vault-meta/retrieval/bm25.json.history-1.123-0123456789abcdef.tmp'
        exclusive = '/.vault-meta/lifecycle/\n/.vault-meta/retrieval/\n'
        ignores.write_text(exclusive, encoding='utf-8')
        self.assertFalse(CLI.LIFECYCLE_MODULE.scope_not_ignored(self.vault, 'retrieval'))
        ignores.write_text(exclusive + '!/.vault-meta/retrieval/\n/.vault-meta/retrieval/*\n!/' + slot + '\n', encoding='utf-8')
        messages = CLI.LIFECYCLE_MODULE.exclusion_diagnostic(self.vault, ('retrieval',))
        self.assertTrue(any(slot in message for message in messages), messages)
        self.assertFalse(CLI.exclusion_status(self.vault)['effective'])
        ignores.write_text(exclusive, encoding='utf-8')
        tracked = self.sidecar(self.load()).relative_to(self.vault).as_posix()
        git('add', '-f', tracked)
        self.assertTrue(CLI.LIFECYCLE_MODULE.scope_not_ignored(self.vault, 'retrieval'))
        self.assertTrue(CLI.exclusion_status(self.vault)['tracked'])

    def test_symlink_in_inactive_slot_is_refused(self):
        data = self.load()
        active = self.sidecar(data)
        inactive = self.index.with_name(B.bm25_history.sidecar_name(self.index.name, 1 - data["history"]["slot"]))
        target = self.vault / "untouched"
        target.write_text("untouched", encoding="utf-8")
        inactive.symlink_to(target)
        primary_bytes, active_bytes = self.index.read_bytes(), active.read_bytes()
        with self.assertRaisesRegex(ValueError, "non-regular history destination"):
            B.build(self.vault)
        self.assertTrue(inactive.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8"), "untouched")
        self.assertEqual(self.index.read_bytes(), primary_bytes)
        self.assertEqual(active.read_bytes(), active_bytes)
        self.assertTrue(B.query(B.load_index(self.index, historical=True), "quince"))


if __name__ == "__main__":
    unittest.main()
