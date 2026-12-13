"""Automatic index ownership adoption, using disposable vaults only."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

MW = Path(__file__).resolve().parents[1] / 'skills/wiki/scripts/okf_mw'
sys.path.insert(0, str(MW))
import ownership
import sync


class IndexAutoAdopt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.wiki = self.root / 'wiki'
        self.wiki.mkdir()
        (self.wiki / 'page.md').write_text('---\ntype: note\n---\n')
        self.assertEqual(sync.sync_directory(str(self.wiki), '')[0], 'WRITE')
        self.index = self.wiki / 'index.md'
        self.original = self.index.read_bytes()
        shutil.rmtree(self.root / '.vault-meta')
        self.journal = self.root / '.vault-meta' / ownership.JOURNAL_NAME

    def run_sync(self, dry_run=False):
        return sync.sync_directory(str(self.wiki), '', dry_run)

    def test_exact_match_adopts_and_enables_later_update(self):
        before = self.index.stat()
        self.assertEqual(self.run_sync()[0], 'OK')
        self.assertEqual(self.index.read_bytes(), self.original)
        self.assertEqual(self.index.stat().st_ino, before.st_ino)
        entry = json.loads(self.journal.read_text())['entries']['wiki/index.md']
        self.assertEqual(entry['before'], ownership.fingerprint(self.original))
        self.assertEqual(entry['after'], entry['before'])
        (self.wiki / 'new.md').write_text('---\ntype: note\n---\n')
        self.assertEqual(self.run_sync()[0], 'WRITE')

    def test_nonmatch_unmarked_and_dry_run_do_not_adopt(self):
        self.assertEqual(self.run_sync(True)[0], 'OK')
        self.assertFalse(self.journal.exists())
        marker = (sync.GENERATED_MARKER + '\n').encode()
        self.index.write_bytes(self.original.replace(marker, b'', 1))
        self.assertEqual(self.run_sync()[0], 'OK')
        self.assertFalse(self.journal.exists())
        self.index.write_bytes(self.original + b'user edit\n')
        self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.index.read_bytes(), self.original + b'user edit\n')

    def test_git_journal_adopts_without_losing_other_entries(self):
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        self.assertEqual(self.run_sync()[0], 'OK')
        journal = self.root / '.git' / ownership.JOURNAL_NAME
        state = json.loads(journal.read_text())
        state['entries']['wiki/other/index.md'] = {
            'path': 'wiki/other/index.md', 'before': None, 'after': 'other'}
        del state['entries']['wiki/index.md']
        journal.write_text(json.dumps(state))
        self.assertEqual(self.run_sync()[0], 'OK')
        updated = json.loads(journal.read_text())['entries']
        self.assertEqual(updated['wiki/other/index.md']['after'], 'other')
        self.assertEqual(updated['wiki/index.md']['after'], ownership.fingerprint(self.original))

    def test_existing_entry_is_not_reset(self):
        self.assertEqual(self.run_sync()[0], 'OK')
        state = json.loads(self.journal.read_text())
        state['entries']['wiki/index.md']['before'] = 'prior-origin'
        state['entries']['wiki/index.md']['after'] = 'different-postimage'
        self.journal.write_text(json.dumps(state))
        before = self.journal.read_bytes()
        self.assertEqual(self.run_sync()[0], 'OK')
        self.assertEqual(self.journal.read_bytes(), before)

    def test_refuses_hardlink_symlink_alias_and_noncanonical_root(self):
        alias = self.wiki / 'other'
        os.link(self.index, alias)
        self.assertEqual(self.run_sync()[0], 'ERROR')
        alias.unlink()
        alias.symlink_to(self.index)
        self.index.unlink()
        self.index.symlink_to(alias)
        self.assertEqual(self.run_sync()[0], 'ERROR')
        self.index.unlink()
        alias.unlink()
        self.index.write_bytes(self.original)
        # On case-insensitive filesystems the spelling already aliases index.md.
        upper = self.wiki / 'Index.md'
        if not upper.exists():
            upper.write_bytes(self.original)
            self.assertEqual(self.run_sync()[0], 'ERROR')
            upper.unlink()
        linked_root = self.root.parent / (self.root.name + '-alias')
        linked_root.symlink_to(self.root, target_is_directory=True)
        self.addCleanup(linked_root.unlink)
        result = sync.sync_directory(str(linked_root / 'wiki'), '')
        self.assertEqual(result[0], 'ERROR')
        self.assertFalse(self.journal.exists())

    def test_replaced_with_identical_bytes_is_not_published(self):
        load = ownership._load_locked
        def replace(context):
            state = load(context)
            other = self.wiki / 'replacement'
            other.write_bytes(self.original)
            os.replace(other, self.index)
            return state
        with mock.patch.object(ownership, '_load_locked', side_effect=replace):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_changed_during_lock_is_not_published(self):
        load = ownership._load_locked
        def change(context):
            state = load(context)
            self.index.write_bytes(self.original + b'concurrent edit\n')
            return state
        with mock.patch.object(ownership, '_load_locked', side_effect=change):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.index.read_bytes(), self.original + b'concurrent edit\n')

    def test_directory_replaced_with_same_index_inode(self):
        original = sync.adopt_unchanged
        def swap(*args, **kwargs):
            moved = self.root / 'old-wiki'
            self.wiki.rename(moved)
            self.wiki.mkdir()
            (moved / 'index.md').rename(self.index)
            return original(*args, **kwargs)
        with mock.patch.object(sync, 'adopt_unchanged', side_effect=swap):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertFalse(self.journal.exists())

    def test_candidate_changed_after_journal_staged(self):
        fsync = ownership.os.fsync
        def alter(fd):
            fsync(fd)
            if not self.journal.exists():
                self.index.write_bytes(self.original + b'late edit')
        with mock.patch.object(ownership.os, 'fsync', side_effect=alter):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertFalse(self.journal.exists())
        self.assertTrue(self.index.read_bytes().endswith(b'late edit'))

    def test_journal_replacement_after_load_preserved(self):
        self.assertEqual(self.run_sync()[0], 'OK')
        state = json.loads(self.journal.read_text())
        del state['entries']['wiki/index.md']
        self.journal.write_text(json.dumps(state))
        replacement = json.dumps({'schema': 1, 'entries': {
            'wiki/other/index.md': {'path': 'wiki/other/index.md', 'before': None, 'after': 'new'}}}).encode()
        load = ownership._load_locked
        def swap(context):
            result = load(context)
            tmp = self.journal.with_suffix('.new')
            tmp.write_bytes(replacement)
            os.replace(tmp, self.journal)
            return result
        with mock.patch.object(ownership, '_load_locked', side_effect=swap):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertEqual(self.journal.read_bytes(), replacement)

    def test_fifo_substitution_during_candidate_open_is_nonblocking(self):
        real_open = ownership.os.open
        load = ownership._load_locked
        armed = False
        def arm(context):
            nonlocal armed
            result = load(context)
            armed = True
            return result
        def substitute(path, flags, *args, **kwargs):
            nonlocal armed
            if armed and path == 'index.md' and kwargs.get('dir_fd') is not None:
                armed = False
                self.index.unlink()
                os.mkfifo(self.index)
            return real_open(path, flags, *args, **kwargs)
        with mock.patch.object(ownership, '_load_locked', side_effect=arm), \
             mock.patch.object(ownership.os, 'open', side_effect=substitute):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertFalse(self.journal.exists())

    def test_directory_replaced_after_staging_with_same_index(self):
        fsync = ownership.os.fsync
        moved = self.root / 'old-wiki'
        def swap_after_stage(fd):
            fsync(fd)
            if not moved.exists():
                self.wiki.rename(moved)
                self.wiki.mkdir()
                (moved / 'index.md').rename(self.index)
        with mock.patch.object(ownership.os, 'fsync', side_effect=swap_after_stage):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.index.read_bytes(), self.original)

    def test_hardlink_added_after_staging_is_refused(self):
        fsync = ownership.os.fsync
        alias = self.root / 'alias'
        def link_after_stage(fd):
            fsync(fd)
            if not alias.exists():
                os.link(self.index, alias)
        with mock.patch.object(ownership.os, 'fsync', side_effect=link_after_stage):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertFalse(self.journal.exists())
        self.assertEqual(alias.read_bytes(), self.original)

    def test_in_place_journal_edit_after_load_is_preserved(self):
        self.assertEqual(self.run_sync()[0], 'OK')
        state = json.loads(self.journal.read_text())
        del state['entries']['wiki/index.md']
        self.journal.write_text(json.dumps(state))
        replacement = b'{"schema":1,"entries":{}}\n '
        load = ownership._load_locked
        def edit(context):
            result = load(context)
            self.journal.write_bytes(replacement)
            return result
        with mock.patch.object(ownership, '_load_locked', side_effect=edit):
            self.assertEqual(self.run_sync()[0], 'ERROR')
        self.assertEqual(self.journal.read_bytes(), replacement)


if __name__ == '__main__':
    unittest.main()
