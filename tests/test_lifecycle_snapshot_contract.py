"""Production lifecycle reporting and isolation contracts."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import wiki_lifecycle as life
from module_loading import load_source
INDEX = load_source("lifecycle_snapshot_contract_index", str(ROOT / "scripts/bm25-index.py"))
MIDDLEWARE = ROOT / "skills/wiki/scripts/okf_mw"

def page(text):
    return f'---\ntype: note\ntitle: Fixture\nlast_updated: 2026-01-01\n---\n# Fixture\n\n{text}\n'


class LifecycleSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='snapshot-test-')
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        (self.vault / 'wiki').mkdir()
        self.a = self.vault / 'wiki/a.md'
        self.b = self.vault / 'wiki/b.md'
        self.a.write_text(page('alpha'))
        self.b.write_text(page('beta'))

    def test_racing_edit_rejected_during_deep_hash_read(self):
        original = INDEX.bm25_sources.read_source
        def mutate(root, path, reserved):
            raw, fingerprint = original(root, path, reserved)
            if path == 'wiki/a.md':
                self.a.write_text(page('changed during scan'))
            return raw, fingerprint
        self.a.write_text(page('hash'))
        with mock.patch.object(INDEX.bm25_sources, 'read_source', side_effect=mutate):
            with self.assertRaises(ValueError):
                INDEX.source_manifest(self.vault)

    def test_lifecycle_reporting_and_session_isolation(self):
        owner = 'fixture-run'
        # Avoid host Git/config and use an isolated lifecycle directory inside the temporary vault.
        life_dir = self.vault / '.vault-meta/lifecycle'
        def layout(vault, create):
            if create:
                life_dir.mkdir(parents=True, exist_ok=True)
            return life_dir, life_dir / 'state.json', life_dir / 'finalize.lock'
        with mock.patch.object(life, 'layout', side_effect=layout), mock.patch.object(life, 'scope_not_ignored', return_value=False):
            self.assertEqual(life.take_snapshot(self.vault, owner), 'taken')
            self.a.write_text(page('-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----'))
            self.b.unlink()
            (self.vault / 'wiki/c.md').write_text(page('created'))
            report = {}
            life.merge_out_of_band(self.vault, MIDDLEWARE, owner, lambda x: x == owner, report)
            self.assertEqual(report['updated'], ['wiki/a.md'])
            self.assertEqual(report['removed'], ['wiki/b.md'])
            self.assertEqual(report['created'], ['wiki/c.md'])
            self.assertIn('wiki/a.md', report['secrets'])
            notice = life.out_of_band_report('synced', report)['modelNotice']
            self.assertIn('private key block', notice)
            self.assertNotIn('-----BEGIN', notice)
            # Clear the synthetic pending batch; an edit with no run snapshot is not attributed.
            (life_dir / 'state.json').unlink()
            self.a.write_text(page('between sessions'))
            empty = {}
            self.assertEqual(life.merge_out_of_band(self.vault, MIDDLEWARE, owner, lambda x: x == owner, empty), {})
            self.assertEqual(empty, {})
            self.assertEqual(life.take_snapshot(self.vault, owner), 'taken')
            original = self.a.read_bytes()
            before = self.a.stat()
            os.utime(self.a, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
            self.assertNotEqual(self.a.stat().st_mtime_ns, before.st_mtime_ns)
            self.assertEqual(self.a.read_bytes(), original)
            subsequent = {}
            life.merge_out_of_band(self.vault, MIDDLEWARE, owner, lambda x: x == owner, subsequent)
            self.assertEqual(subsequent['updated'], [])

    def test_foreign_pending_writer_defers_and_preserves_snapshot(self):
        owner = 'first-run'
        life_dir = self.vault / '.vault-meta/lifecycle'
        def layout(vault, create):
            if create:
                life_dir.mkdir(parents=True, exist_ok=True)
            return life_dir, life_dir / 'state.json', life_dir / 'finalize.lock'
        with mock.patch.object(life, 'layout', side_effect=layout), mock.patch.object(life, 'scope_not_ignored', return_value=False):
            self.assertEqual(life.take_snapshot(self.vault, owner), 'taken')
            self.a.write_text(page('shell edit'))
            state = {'version': 1, 'vault': str(self.vault), 'pending': {
                str(self.b): {'captures': {'other-run': {'edit': 'active'}}}}}
            (life_dir / 'state.json').write_text(json.dumps(state))
            report = {}
            self.assertEqual(life.merge_out_of_band(self.vault, MIDDLEWARE, owner, lambda x: x == owner, report), {})
            self.assertTrue(report['busy'])
            self.assertTrue((life_dir / life.snapshot_name(owner)).exists())
            (life_dir / 'state.json').unlink()
            report = {}
            life.merge_out_of_band(self.vault, MIDDLEWARE, owner, lambda x: x == owner, report)
            self.assertEqual(report['updated'], ['wiki/a.md'])


if __name__ == "__main__":
    unittest.main()
