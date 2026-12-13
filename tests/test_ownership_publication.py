"""Deterministic publication and bundle preflight race regressions."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'skills/wiki/scripts'))
sys.path.insert(0, str(ROOT / 'skills/wiki/scripts/okf_mw'))
import ownership
import validate


class PublicationRaces(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.meta = self.root / '.vault-meta'
        self.meta.mkdir()
        self.journal = self.meta / ownership.JOURNAL_NAME
        self.original = (json.dumps({'schema': 1, 'entries': {}}) + '\n').encode()
        self.journal.write_bytes(self.original)

    def test_orphan_backup_refuses_initialization(self):
        backup = self.meta / f'.{ownership.JOURNAL_NAME}.interrupted.old'
        self.journal.rename(backup)
        with ownership.locked(self.root) as context:
            with self.assertRaisesRegex(OSError, 'recover prior journal'):
                ownership._load_locked(context)
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertFalse(self.journal.exists())

    def test_final_callback_and_lock_check_follow_quarantine_read(self):
        with ownership.locked(self.root) as context:
            state = ownership._load_locked(context)
            events = []
            original_open = os.open
            original_assert = ownership._assert_lock
            def opened(path, flags, *args, **kwargs):
                result = original_open(path, flags, *args, **kwargs)
                if isinstance(path, str) and path.endswith('.old'):
                    events.append('old-open')
                return result
            def check(ctx):
                events.append('lock')
                return original_assert(ctx)
            def approval():
                events.append('approval')
                if 'old-open' in events:
                    raise OSError('approval changed')
            with mock.patch.object(ownership.os, 'open', side_effect=opened), \
                 mock.patch.object(ownership, '_assert_lock', side_effect=check):
                with self.assertRaisesRegex(OSError, 'approval changed'):
                    ownership._store_locked(context, state, before_publish=approval)
            self.assertLess(events.index('old-open'), len(events) - 1)
            self.assertEqual(events[-1], 'approval')
            self.assertEqual(self.journal.read_bytes(), self.original)

    def test_concurrent_arrival_during_final_approval_is_not_clobbered(self):
        with ownership.locked(self.root) as context:
            state = ownership._load_locked(context)
            def approval():
                if not self.journal.exists():
                    self.journal.write_bytes(b'concurrent')
                    raise OSError('approval changed')
            with self.assertRaisesRegex(OSError, 'recover prior journal'):
                ownership._store_locked(context, state, before_publish=approval)
        self.assertEqual(self.journal.read_bytes(), b'concurrent')
        backups = list(self.meta.glob(f'.{ownership.JOURNAL_NAME}.*.old'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), self.original)

    def test_final_lock_check_follows_approval(self):
        with ownership.locked(self.root) as context:
            state = ownership._load_locked(context)
            def approval():
                if not self.journal.exists():
                    (self.meta / ownership.LOCK_NAME).unlink()
            with self.assertRaises(OSError):
                ownership._store_locked(context, state, before_publish=approval)
        self.assertEqual(self.journal.read_bytes(), self.original)

    def test_present_nonregular_root_is_not_a_legacy_bundle(self):
        wiki = self.root / 'wiki'
        wiki.mkdir()
        page = wiki / 'page.md'
        page.write_text('---\ntype: note\nsources: [{id: legacy}]\n---\n')
        target = self.root / 'target.md'
        target.write_text('---\nokf_version: "0.3"\n---\n')
        self.assertTrue(validate.validate_file(str(page))['valid'])
        for kind in ('directory', 'symlink', 'fifo'):
            with self.subTest(kind=kind):
                index = wiki / 'index.md'
                if kind == 'directory':
                    index.mkdir()
                elif kind == 'symlink':
                    index.symlink_to(target)
                else:
                    os.mkfifo(index)
                try:
                    for tested_path in (page, index):
                        for options in ((), (str(wiki),)):
                            result = validate.validate_file(str(tested_path), *options)
                            self.assertFalse(result['valid'], result)
                            self.assertIn('root index is not a regular file', str(result['errors']))
                finally:
                    if kind == 'directory':
                        index.rmdir()
                    else:
                        index.unlink()

    def test_fifo_replacement_does_not_block_preflight(self):
        wiki = self.root / 'wiki'
        wiki.mkdir()
        index = wiki / 'index.md'
        index.write_text('---\nokf_version: "0.3"\n---\n')
        original_open = os.open
        def swap(path, flags, *args, **kwargs):
            if path == 'index.md' and kwargs.get('dir_fd') is not None:
                self.assertTrue(flags & os.O_NONBLOCK)
                index.unlink()
                os.mkfifo(index)
            return original_open(path, flags, *args, **kwargs)
        with mock.patch.object(validate.os, 'open', side_effect=swap):
            version, error = validate._bundle_version_info(wiki / 'page.md', wiki)
        self.assertIsNone(version)
        self.assertIn('cannot read root index', error)


if __name__ == '__main__':
    unittest.main()
