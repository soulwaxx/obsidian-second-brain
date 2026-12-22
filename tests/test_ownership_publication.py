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
import sync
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

    def test_native_lookup_controls_directory_spelling(self):
        wiki = self.root / 'wiki'
        folder = wiki / 'Topics' / 'Nested'
        folder.mkdir(parents=True)
        (folder / 'a.md').write_text('# First\n')
        requested = 'topics/NESTED'
        result = sync.sync_directory(str(wiki), requested)
        if not (wiki / requested).exists():
            self.assertEqual(result[0], 'ERROR')
            self.assertEqual(self.journal.read_bytes(), self.original)
            self.assertFalse((folder / 'index.md').exists())
            return
        canonical = 'wiki/Topics/Nested/index.md'
        self.assertEqual(result[:2], ('WRITE', canonical))
        self.assertEqual(list(json.loads(self.journal.read_bytes())['entries']), [canonical])

    def legacy_index(self):
        wiki = self.root / 'wiki'
        folder = wiki / 'Topics'
        folder.mkdir(parents=True)
        if not (wiki / 'topics').exists():
            self.skipTest('requires case-insensitive lookup')
        page = folder / 'a.md'
        page.write_text('---\ntype: note\n---\n# First\n')
        self.assertEqual(sync.sync_directory(str(wiki), 'Topics')[0], 'WRITE')
        index = folder / 'index.md'
        self.canonical = 'wiki/Topics/index.md'
        self.alias = 'wiki/topics/index.md'
        self.before = ownership.fingerprint(b'original')
        entry = {'path': self.alias, 'before': self.before, 'after': ownership.fingerprint(index.read_bytes())}
        self.journal.write_text(json.dumps({'schema': 1, 'entries': {self.alias: entry}}))
        return wiki, index

    def test_alias_sync_preserves_origin_and_on_disk_spelling(self):
        wiki, index = self.legacy_index()
        (index.parent / 'b.md').write_text('# Second\n')
        old = self.journal.read_bytes()
        self.assertEqual(sync.sync_directory(str(wiki), 'topics', dry_run=True)[0], 'DRY-RUN')
        self.assertEqual(self.journal.read_bytes(), old)
        result = sync.sync_directory(str(wiki), 'topics')
        self.assertEqual(result[:2], ('WRITE', self.canonical))
        self.assertEqual(json.loads(self.journal.read_bytes())['entries'], {self.canonical: {
            'path': self.canonical, 'before': self.before, 'after': ownership.fingerprint(index.read_bytes())}})

    def test_unchanged_alias_reconciles_without_rewriting_index(self):
        wiki, index = self.legacy_index()
        inode = index.stat().st_ino
        self.assertEqual(sync.sync_directory(str(wiki), 'Topics')[0], 'OK')
        self.assertEqual(index.stat().st_ino, inode)
        entries = json.loads(self.journal.read_bytes())['entries']
        self.assertEqual(list(entries), [self.canonical])
        self.assertEqual(entries[self.canonical]['before'], self.before)

    def test_alias_rejects_conflicting_keys(self):
        wiki, index = self.legacy_index()
        state = json.loads(self.journal.read_bytes())
        state['entries'][self.canonical] = dict(state['entries'][self.alias], path=self.canonical, before=None)
        self.journal.write_text(json.dumps(state))
        old = self.journal.read_bytes(), index.read_bytes()
        self.assertEqual(sync.sync_directory(str(wiki), 'Topics')[0], 'ERROR')
        self.assertEqual((self.journal.read_bytes(), index.read_bytes()), old)

    def test_alias_rejects_intervening_edit_after_authorization(self):
        wiki, index = self.legacy_index()
        (index.parent / 'b.md').write_text('# Second\n')
        old = self.journal.read_bytes()
        edited = index.read_bytes() + b'owner edit\n'
        replace = sync._replace_index_at
        def intervene(*args):
            index.write_bytes(edited)
            return replace(*args)
        with mock.patch.object(sync, '_replace_index_at', side_effect=intervene) as publish:
            result = sync.sync_directory(str(wiki), 'Topics')
        publish.assert_called_once()
        self.assertEqual(result[0], 'ERROR')
        self.assertEqual(index.read_bytes(), edited)
        self.assertEqual(self.journal.read_bytes(), old)

    def test_alias_rejects_edit_through_open_descriptor_during_link(self):
        wiki, index = self.legacy_index()
        (index.parent / 'b.md').write_text('# Second\n')
        old = self.journal.read_bytes()
        edited = index.read_bytes() + b'owner edit\n'
        link = os.link
        with index.open('ab', buffering=0) as writer:
            def intervene(src, dst, **kwargs):
                if dst == 'index.md' and src.endswith('.tmp'):
                    writer.write(b'owner edit\n')
                return link(src, dst, **kwargs)
            with mock.patch.object(sync.os, 'link', side_effect=intervene):
                result = sync.sync_directory(str(wiki), 'Topics')
        self.assertEqual(result[0], 'ERROR')
        recovery, = index.parent.glob('.index.md.*.recovery')
        self.assertIn(recovery.name, str(result))
        self.assertEqual(recovery.read_bytes(), edited)
        self.assertEqual(self.journal.read_bytes(), old)

    def test_alias_refuses_same_bytes_on_replaced_inode(self):
        wiki, index = self.legacy_index()
        (index.parent / 'b.md').write_text('# Second\n')
        old = self.journal.read_bytes()
        replace = sync._replace_index_at
        def intervene(*args):
            other = index.with_suffix('.new')
            other.write_bytes(index.read_bytes())
            other.replace(index)
            return replace(*args)
        with mock.patch.object(sync, '_replace_index_at', side_effect=intervene) as publish:
            result = sync.sync_directory(str(wiki), 'Topics')
        publish.assert_called_once()
        self.assertEqual(result[0], 'ERROR')
        self.assertEqual(self.journal.read_bytes(), old)
        self.assertNotIn(b'b.md', index.read_bytes())

    def test_external_alias_removal_preserves_origin(self):
        with tempfile.TemporaryDirectory() as state, mock.patch.dict(os.environ, {'XDG_STATE_HOME': state}):
            layout = ownership.state_layout.create_external(self.root, 'external')
            self.journal = layout.root / ownership.JOURNAL_NAME
            wiki, index = self.legacy_index()
            (index.parent / 'a.md').unlink()
            self.assertEqual(sync.sync_directory(str(wiki), 'Topics')[0], 'WRITE')
            self.assertFalse(index.exists())
            self.assertEqual(json.loads(self.journal.read_bytes())['entries'], {self.canonical: {
                'path': self.canonical, 'before': self.before, 'after': None}})
            self.assertEqual((self.meta / ownership.JOURNAL_NAME).read_bytes(), self.original)

    def test_alias_does_not_authorize_unrecorded_bytes(self):
        wiki, index = self.legacy_index()
        index.write_bytes(index.read_bytes() + b'owner edit\n')
        old = self.journal.read_bytes(), index.read_bytes()
        self.assertEqual(sync.sync_directory(str(wiki), 'topics')[0], 'ERROR')
        self.assertEqual((self.journal.read_bytes(), index.read_bytes()), old)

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
