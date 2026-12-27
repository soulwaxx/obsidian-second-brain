"""Content-hash checkpoints and changes since. Disposable vaults, HOME and XDG state only."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import config_contract
import maintenance
from module_loading import load_source
import retrieval_reads
import wiki_changes

CLI = load_source('wiki_changes_test_cli', str(ROOT / 'scripts/obsidian-second-brain.py'))
LAYOUT = config_contract.load_state_layout()


def page(body, identity=None):
    fields = 'type: note\n' + (f'x-page-id: {identity}\n' if identity else '')
    return f'---\n{fields}---\n{body}\n'


class Base(unittest.TestCase):
    owner = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = mock.patch.dict(os.environ, {'HOME': str(self.root / 'home'), 'XDG_STATE_HOME': str(self.root / 'state'),
                                           'GIT_CONFIG_NOSYSTEM': '1'})
        env.start()
        self.addCleanup(env.stop)
        for name in ('OBSIDIAN_AGENT_CONFIG', 'OBSIDIAN_VAULT_PATH', 'XDG_CONFIG_HOME'):
            os.environ.pop(name, None)
        (self.root / 'home').mkdir()
        self.config = self.root / 'config.json'
        self.vault = self.make_vault('vault', self.owner)

    def make_vault(self, name, owner):
        vault = self.root / name
        (vault / 'wiki').mkdir(parents=True)
        self.select(vault, owner)
        if owner:
            LAYOUT.create_external(vault, owner)
        return vault

    def select(self, vault, owner):
        value = {'vaultPath': str(vault)}
        if owner:
            value['sync'] = {'owner': owner}
        self.config.write_text(json.dumps(value))

    def write(self, name, text, vault=None):
        path = (vault or self.vault) / 'wiki' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())
        return path

    def call(self, *argv, code=0):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            actual = wiki_changes.main([*argv, '--config', str(self.config), '--json'], config_path=CLI.config_path,
                                       resolve_vault=CLI.resolve_vault, load_config=config_contract.load_config,
                                       state_agreement=config_contract.state_agreement)
        self.assertEqual(actual, code, output.getvalue())
        return json.loads(output.getvalue())

    def fail_with(self, pattern, *argv):
        error = self.call(*argv, code=1)['error']
        self.assertRegex(error, pattern)
        return error

    def create(self, name='base', *extra):
        return self.call('create', '--name', name, *extra)

    def since(self, name='base', *extra):
        return self.call('since', '--name', name, '--limit', '100', *extra)

    def directory(self, vault=None):
        return LAYOUT.resolve(vault or self.vault).lifecycle / 'checkpoints'

    def checkpoint(self, name='base'):
        return self.directory() / (name + '.json')

    def tree(self):
        """Every entry below the temporary root with its bytes, type and modification time."""
        result = {}
        for current, directories, files in os.walk(self.root):
            for name in directories + files:
                path = Path(current, name)
                info = path.lstat()
                content = path.read_bytes() if path.is_file() and not path.is_symlink() else None
                result[str(path)] = (info.st_mode, info.st_mtime_ns, content)
        return result


class CompareTests(Base):
    def test_add_modify_delete_and_moves_with_evidence_and_no_git(self):
        self.write('same.md', page('same'))
        self.write('edit.md', page('before'))
        self.write('gone.md', page('gone'))
        self.write('id-old.md', page('identified', 'p-1'))
        self.write('id-edit-old.md', page('identified and edited', 'p-2'))
        self.write('bytes-old.md', page('unique bytes'))
        with mock.patch.object(subprocess, 'run', side_effect=AssertionError('no subprocess without .git')):
            created = self.create()
            self.assertEqual((created['pages'], created['pageIds'], created['status']), (6, 2, 'published'))
            self.assertEqual(self.since()['changes'], [])
            self.write('edit.md', page('after'))
            (self.vault / 'wiki/gone.md').unlink()
            self.write('new.md', page('new'))
            (self.vault / 'wiki/id-old.md').rename(self.vault / 'wiki/id-new.md')
            (self.vault / 'wiki/id-edit-old.md').unlink()
            self.write('sub/id-edit-new.md', page('rewritten', 'p-2'))
            (self.vault / 'wiki/bytes-old.md').rename(self.vault / 'wiki/bytes-new.md')
            result = self.since()
        summary = [(c['kind'], c.get('from'), c['page'], c.get('evidence'), c.get('contentChanged'))
                   for c in result['changes']]
        self.assertEqual(summary, [
            ('moved', 'wiki/bytes-old.md', 'wiki/bytes-new.md', 'content', False),
            ('modified', None, 'wiki/edit.md', None, None),
            ('deleted', None, 'wiki/gone.md', None, None),
            ('moved', 'wiki/id-old.md', 'wiki/id-new.md', 'page-id', False),
            ('added', None, 'wiki/new.md', None, None),
            ('moved', 'wiki/id-edit-old.md', 'wiki/sub/id-edit-new.md', 'page-id', True),
        ])
        self.assertEqual(result['counts'], {'added': 1, 'modified': 1, 'deleted': 1, 'moved': 3})
        self.assertEqual(result['pages'], {'checkpoint': 6, 'current': 6})
        self.assertNotIn('unique bytes', self.checkpoint().read_text())
        self.assertEqual(self.since(), result)

    def test_package_cli_routes_changes(self):
        self.write('a.md', page('one'))

        def cli(*argv):
            result = subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'changes', *argv,
                                     '--config', str(self.config), '--json'], text=True, capture_output=True, timeout=30)
            return result.returncode, json.loads(result.stdout)

        self.assertEqual(cli('create', '--name', 'base')[0], 0)
        self.write('b.md', page('two'))
        code, result = cli('since', '--name', 'base')
        self.assertEqual((code, [change['page'] for change in result['changes']]), (0, ['wiki/b.md']))
        self.assertEqual(cli('since', '--name', 'none')[0], 1)

    def test_edit_that_keeps_mtime_and_size_is_modified_and_touch_is_not(self):
        path = self.write('a.md', page('aaaa'))
        other = self.write('b.md', page('bbbb'))
        self.create()
        info = path.stat()
        path.write_bytes(page('cccc').encode())
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.utime(other, ns=(1, 1))
        self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns), (info.st_size, info.st_mtime_ns))
        self.assertEqual([(c['kind'], c['page']) for c in self.since()['changes']], [('modified', 'wiki/a.md')])

    def test_ambiguous_copies_and_duplicate_ids_are_not_moves(self):
        self.write('one.md', page('twin'))
        self.write('two.md', page('twin'))
        self.write('dup.md', page('dup', 'p-d'))
        self.write('keep.md', page('keep', 'p-k'))
        created = self.create()
        self.assertEqual(created['pageIds'], 2)
        (self.vault / 'wiki/one.md').unlink()
        (self.vault / 'wiki/two.md').unlink()
        self.write('three.md', page('twin'))
        (self.vault / 'wiki/dup.md').unlink()
        self.write('dup-a.md', page('a', 'p-d'))
        self.write('dup-b.md', page('b', 'p-d'))
        self.write('keep-copy.md', page('keep', 'p-k'))
        result = self.since()
        self.assertEqual(result['counts'], {'added': 4, 'modified': 0, 'deleted': 3, 'moved': 0})

    def test_duplicate_id_in_checkpoint_is_not_recorded_but_bytes_still_identify(self):
        self.write('a.md', page('a', 'twice'))
        self.write('b.md', page('b', 'twice'))
        self.assertEqual(self.create()['pageIds'], 0)
        (self.vault / 'wiki/a.md').rename(self.vault / 'wiki/c.md')
        self.assertEqual([(c['kind'], c['evidence']) for c in self.since()['changes']], [('moved', 'content')])

    def test_id_moves_onto_existing_paths(self):
        a, b = self.write('a.md', page('a', 'p-a')), self.write('b.md', page('b', 'p-b'))
        self.create()
        a_text, b_text = a.read_bytes(), b.read_bytes()
        a.write_bytes(b_text)
        b.write_bytes(a_text)
        result = self.since()
        self.assertEqual([(c['from'], c['page']) for c in result['changes']],
                         [('wiki/b.md', 'wiki/a.md'), ('wiki/a.md', 'wiki/b.md')])
        # Rename over another page, then a new page takes the old name.
        a.write_bytes(page('replacement').encode())
        b.write_bytes(a_text)
        self.assertEqual([(c['kind'], c['page']) for c in self.since()['changes']],
                         [('added', 'wiki/a.md'), ('deleted', 'wiki/b.md'), ('moved', 'wiki/b.md')])

    def test_malformed_pages_are_hashed_without_id(self):
        for name, content in {'open.md': b'---\nx-page-id: a\n', 'yaml.md': b'---\n: [\n---\n',
                              'tag.md': b'---\nx-page-id: b\nflag: !!bool nope\n---\n',
                              'list.md': b'---\n- x\n---\n', 'number.md': b'---\nx-page-id: 7\n---\n',
                              'binary.md': b'\xff\xfe\x00', 'twice.md': b'---\nx-page-id: a\nx-page-id: a\n---\n'}.items():
            (self.vault / 'wiki' / name).write_bytes(content)
        for name in ('index.md', 'log.md', '_plan.md', '.hidden.md', 'note.txt'):
            self.write(name, 'excluded')
        created = self.create()
        self.assertEqual((created['pages'], created['pageIds']), (7, 0))
        (self.vault / 'wiki/binary.md').write_bytes(b'\xff')
        self.assertEqual(self.since()['counts'], {'added': 0, 'modified': 1, 'deleted': 0, 'moved': 0})

    def test_pagination_and_stale_continuation(self):
        self.write('keep.md', page('keep'))
        self.create()
        for index in range(5):
            self.write(f'n{index}.md', page(str(index)))
        first = self.call('since', '--name', 'base', '--limit', '2')
        self.assertEqual((first['total'], len(first['changes']), first['continuation']['offset']), (5, 2, 2))
        pages, continuation = [c['page'] for c in first['changes']], first['continuation']
        while continuation:
            result = self.call('since', '--name', 'base', '--limit', '2', '--offset', str(continuation['offset']),
                               '--expected-snapshot', continuation['expectedSnapshot'])
            pages += [c['page'] for c in result['changes']]
            continuation = result['continuation']
        self.assertEqual(pages, [f'wiki/n{index}.md' for index in range(5)])
        snapshot = first['snapshot']
        self.fail_with('requires expected snapshot', 'since', '--name', 'base', '--offset', '2')
        self.fail_with('invalid offset', 'since', '--name', 'base', '--offset', '6', '--expected-snapshot', snapshot)
        self.fail_with('limit must be', 'since', '--name', 'base', '--limit', '101')
        self.fail_with('invalid snapshot', 'since', '--name', 'base', '--expected-snapshot', 'x')
        self.write('n0.md', page('changed'))
        self.fail_with('stale continuation', 'since', '--name', 'base', '--offset', '2', '--expected-snapshot', snapshot)

    def test_recreated_checkpoint_makes_a_continuation_stale(self):
        self.write('a.md', page('a'))
        with mock.patch.object(wiki_changes, 'datetime') as clock:
            for second in (1, 2):
                clock.now.return_value.strftime.return_value = f'2026-01-01T00:00:0{second}Z'
                self.create()
                if second == 1:
                    self.write('b.md', page('b'))
                    self.write('c.md', page('c'))
                    old = self.since()['snapshot']
                    (self.vault / 'wiki/b.md').unlink()
                    (self.vault / 'wiki/c.md').unlink()
                    self.call('delete', '--name', 'base')
        self.write('b.md', page('b'))
        self.write('c.md', page('c'))
        self.fail_with('stale continuation', 'since', '--name', 'base', '--offset', '1', '--expected-snapshot', old)

    def test_deleted_page_that_is_still_on_disk_is_marked(self):
        for name in ('linked.md', 'symlink.md', 'gone.md', 'folder/gone.md', 'keep.md'):
            self.write(name, page(name))
        self.create()
        wiki = self.vault / 'wiki'
        os.link(wiki / 'linked.md', self.root / 'second-name.md')
        (wiki / 'symlink.md').unlink()
        (wiki / 'symlink.md').symlink_to('missing-target.md')
        (wiki / 'gone.md').unlink()
        shutil.rmtree(wiki / 'folder')
        result = self.since()
        self.assertEqual({change['page']: change.get('stillPresent') for change in result['changes']},
                         {'wiki/linked.md': True, 'wiki/symlink.md': True, 'wiki/gone.md': None, 'wiki/folder/gone.md': None})
        self.assertEqual((result['counts']['deleted'], result['warnings']), (4, []))

    def test_case_only_rename_does_not_mark_the_old_name_present(self):
        self.write('keep.md', page('keep'))
        old = self.write('note.md', page('old'))
        self.create()
        old.rename(old.with_name('Note.md'))
        self.write('Note.md', page('new'))
        changes = self.since()['changes']
        self.assertEqual([(change['kind'], change['page'], 'stillPresent' in change) for change in changes],
                         [('added', 'wiki/Note.md', False), ('deleted', 'wiki/note.md', False)])

    def test_replaced_paths_and_folders_are_not_marked_present(self):
        self.write('keep.md', page('keep'))
        self.write('a.md', page('a', 'p-a'))
        self.write('b.md', page('b', 'p-b'))
        self.write('n.md', page('n'))
        self.write('Folder/note.md', page('note'))
        self.create()
        wiki = self.vault / 'wiki'
        (wiki / 'a.md').replace(wiki / 'b.md')
        (wiki / 'n.md').unlink()
        (wiki / 'n.md').mkdir()
        (wiki / 'Folder').rename(wiki / 'folder')
        self.write('folder/note.md', page('note edited'))
        changes = self.since()['changes']
        self.assertEqual([(c['kind'], c['page'], 'stillPresent' in c) for c in changes],
                         [('deleted', 'wiki/Folder/note.md', False), ('deleted', 'wiki/b.md', False),
                          ('moved', 'wiki/b.md', False), ('added', 'wiki/folder/note.md', False),
                          ('deleted', 'wiki/n.md', False)])

    def test_folder_that_became_a_symlink_is_not_opened(self):
        self.write('keep.md', page('keep'))
        self.write('priv/note.md', page('note'))
        self.create()
        folder, outside = self.vault / 'wiki/priv', self.root / 'outside'
        folder.rename(outside)
        for target in (outside, folder):  # a readable folder outside the vault, then a symlink loop
            with self.subTest(target=target.name):
                folder.symlink_to(target)
                [change] = self.since()['changes']
                self.assertEqual((change['kind'], change['page'], 'stillPresent' in change),
                                 ('deleted', 'wiki/priv/note.md', False))
                folder.unlink()
        folder.symlink_to(outside)
        outside.chmod(0)
        self.addCleanup(outside.chmod, 0o700)
        self.assertEqual(self.since()['counts']['deleted'], 1)

    def test_another_vault_at_the_same_path_is_warned_about(self):
        self.write('a.md', page('a'))
        self.write('b.md', page('b'))
        self.create()
        (self.vault / 'wiki/a.md').unlink()
        self.assertEqual(self.since()['warnings'], [])
        (self.vault / 'wiki/b.md').unlink()
        self.write('unrelated.md', page('other vault'))
        [warning] = self.since()['warnings']
        self.assertIn('no-recorded-page-remains', warning)

    def test_reads_leave_the_whole_tree_identical(self):
        self.write('a.md', page('a'))
        self.assertEqual(self.call('list')['checkpoints'], [])
        before = self.tree()
        self.fail_with('checkpoint-missing', 'since', '--name', 'base')
        self.call('list')
        self.assertEqual(self.tree(), before)
        self.create()
        self.write('a.md', page('b'))
        before = self.tree()
        self.since()
        self.call('list')
        self.fail_with('checkpoint-missing', 'since', '--name', 'other')
        self.assertEqual(self.tree(), before)


class StateTests(Base):
    def setUp(self):
        super().setUp()
        self.write('a.md', page('a'))

    def test_names_duplicates_list_and_delete(self):
        for name in ('', '.hidden', 'Upper', 'a/b', '..', 'x' * 65, 'a b', '-x'):
            with self.subTest(name=name):
                self.call('create', '--name=' + name, code=1)
        self.assertFalse((self.vault / '.vault-meta').exists())
        self.create('b.2026-01-01_x')
        self.create('a')
        before = self.checkpoint('a').read_bytes()
        self.fail_with('checkpoint-exists', 'create', '--name', 'a')
        self.assertEqual(self.checkpoint('a').read_bytes(), before)
        items = self.call('list')['checkpoints']
        self.assertEqual([(i['name'], i['pages'], i['vaultMatches']) for i in items],
                         [('a', 1, True), ('b.2026-01-01_x', 1, True)])
        self.assertEqual(self.call('delete', '--name', 'a')['status'], 'deleted')
        self.fail_with('checkpoint-missing', 'delete', '--name', 'a')
        self.assertEqual([i['name'] for i in self.call('list')['checkpoints']], ['b.2026-01-01_x'])
        self.create('a')

    def test_limits(self):
        with mock.patch.object(wiki_changes, 'MAX_CHECKPOINTS', 1):
            self.create('one')
            self.fail_with('limit reached', 'create', '--name', 'two')
        self.write('b.md', page('b'))
        with mock.patch.object(maintenance, 'MAX_PAGES', 1):
            self.fail_with('page limit', 'create', '--name', 'two')
        with mock.patch.object(maintenance, 'MAX_BYTES', 30):
            self.fail_with('bytes in total', 'create', '--name', 'two')
        with mock.patch.object(wiki_changes, 'MAX_BYTES', 10):
            self.fail_with('size limit', 'create', '--name', 'two')
        self.write('b.md', 'x' * (maintenance.MAX_FILE_BYTES + 1))
        self.fail_with('wiki/b.md: .*per page', 'create', '--name', 'two')
        self.assertEqual(os.listdir(self.directory()), ['one.json'])

    def test_refused_scan_creates_nothing(self):
        with mock.patch.object(maintenance, 'MAX_PAGES', 0):
            self.fail_with('page limit', 'create', '--name', 'base')
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_corrupt_and_unsafe_files_are_refused_and_kept(self):
        self.create()
        good = json.loads(self.checkpoint().read_text())
        entry = good['pages']['wiki/a.md']
        invalid = {
            'json': b'{', 'duplicate': b'{"version":1,"version":1}', 'nan': b'{"version":NaN}', 'deep': b'[' * 100000,
            'utf8': b'\xff',
            **{key: json.dumps({**good, **change}).encode() for key, change in {
                'version': {'version': 2}, 'bool': {'version': True}, 'name': {'name': 'other'},
                'extra': {'extra': 1}, 'created': {'created': 'today'},
                'path': {'pages': {'wiki/../x.md': entry}}, 'reserved': {'pages': {'wiki/index.md': entry}},
                'hash': {'pages': {'wiki/a.md': {'hash': 'x'}}},
                'ids': {'pages': {name: {**entry, 'pageId': 'p'} for name in ('wiki/a.md', 'wiki/b.md')}},
            }.items()},
        }
        for label, content in invalid.items():
            with self.subTest(label=label):
                self.checkpoint().write_bytes(content)
                self.fail_with('checkpoint-invalid', 'since', '--name', 'base')
                self.assertIn('checkpoint-invalid', self.call('list')['checkpoints'][0]['error'])
                self.assertEqual(self.checkpoint().read_bytes(), content)
        with mock.patch.object(wiki_changes, 'MAX_BYTES', 10):
            self.fail_with('oversized', 'since', '--name', 'base')
        os.link(self.checkpoint(), self.root / 'hardlink')
        self.fail_with('unsafe', 'since', '--name', 'base')
        deleted = self.call('delete', '--name', 'base')
        self.assertIsNone(deleted['vaultMatches'])
        self.assertFalse(self.checkpoint().exists())

    def test_symlinked_file_and_directory_are_refused(self):
        self.create()
        target = self.root / 'target.json'
        self.checkpoint().rename(target)
        self.checkpoint().symlink_to(target)
        before = target.read_bytes()
        self.fail_with('cannot open .* safely', 'since', '--name', 'base')
        self.assertIn('checkpoint-invalid', self.call('list')['checkpoints'][0]['error'])
        self.fail_with('checkpoint-exists', 'create', '--name', 'base')
        self.fail_with('not a regular file', 'delete', '--name', 'base')
        self.assertTrue(self.checkpoint().is_symlink())
        self.assertEqual(target.read_bytes(), before)

        outside = self.root / 'outside'
        shutil.move(self.directory(), outside)
        self.directory().symlink_to(outside)
        listed = sorted(os.listdir(outside))
        for argv in (('list',), ('since', '--name', 'base'), ('create', '--name', 'new'), ('delete', '--name', 'base')):
            with self.subTest(argv=argv):
                self.fail_with('unsafe checkpoint directory', *argv)
        self.assertEqual(sorted(os.listdir(outside)), listed)

    def test_concurrent_change_during_create_and_since(self):
        real = retrieval_reads.read_snapshot
        for action in ('edit', 'add', 'delete'):
            with self.subTest(action=action):
                self.write('a.md', page('a'))
                self.write('z.md', page('z'))
                calls = []

                def racing(vault, path, **options):
                    result = real(vault, path, **options)
                    if not calls:
                        calls.append(1)
                        if action == 'delete':
                            (self.vault / 'wiki/z.md').unlink()
                        else:
                            self.write('a.md' if action == 'edit' else 'b.md', page('raced'))
                    return result

                with mock.patch.object(retrieval_reads, 'read_snapshot', side_effect=racing):
                    self.call('create', '--name', 'race', code=1)
                self.assertFalse((self.vault / '.vault-meta').exists())
                (self.vault / 'wiki/b.md').unlink(missing_ok=True)
        self.create()
        calls = []

        def racing_since(vault, path, **options):
            result = real(vault, path, **options)
            if not calls:
                calls.append(1)
                self.write('a.md', page('raced again'))
            return result

        with mock.patch.object(retrieval_reads, 'read_snapshot', side_effect=racing_since):
            self.fail_with('changed during the scan', 'since', '--name', 'base')

    def test_change_after_staging_is_not_published(self):
        real = wiki_changes._verify_unchanged
        calls = []

        def racing(*args):
            calls.append(1)
            if len(calls) == 2:  # after the stage file is written
                self.write('a.md', page('late'))
            return real(*args)

        with mock.patch.object(wiki_changes, '_verify_unchanged', side_effect=racing):
            self.fail_with('changed during the scan', 'create', '--name', 'base')
        self.assertEqual(os.listdir(self.directory()), [])

    def late(self, action):
        """Run ``action`` once the stage file exists, just before the last checks of ``create``."""
        real = wiki_changes._verify_unchanged
        calls = []

        def racing(*args):
            real(*args)
            calls.append(1)
            if len(calls) == 2:
                action()

        return mock.patch.object(wiki_changes, '_verify_unchanged', side_effect=racing)

    def test_name_taken_after_staging_is_not_overwritten(self):
        self.write('a.md', page('a'))
        with self.late(lambda: self.checkpoint().write_bytes(b'theirs')):
            self.fail_with('checkpoint-exists', 'create', '--name', 'base')
        self.assertEqual(os.listdir(self.directory()), ['base.json'])
        self.assertEqual(self.checkpoint().read_bytes(), b'theirs')

    def test_layout_folder_and_stage_changes_before_publication_are_refused(self):
        self.write('a.md', page('a'))
        with self.late(lambda: self.select(self.vault, 'external')):
            self.fail_with('state-layout', 'create', '--name', 'base')
        self.select(self.vault, None)
        self.assertEqual(os.listdir(self.directory()), [])

        def replace_folder():
            self.directory().rename(self.root / 'moved-folder')
            self.directory().mkdir()

        with self.late(replace_folder):
            self.fail_with('directory changed', 'create', '--name', 'base')
        self.assertEqual(os.listdir(self.directory()) + os.listdir(self.root / 'moved-folder'), [])

        def tamper():
            [stage] = self.directory().iterdir()
            stage.write_bytes(b'tampered')

        with self.late(tamper):
            self.fail_with('staging file changed', 'create', '--name', 'base')
        self.assertEqual(os.listdir(self.directory()), [])

    def test_interrupted_publication_leaves_no_partial_checkpoint(self):
        for target in ('os.replace', 'os.fsync'):
            with self.subTest(target=target), mock.patch(f'wiki_changes.{target}', side_effect=OSError('injected')):
                self.fail_with('injected', 'create', '--name', 'base')
            self.assertEqual(os.listdir(self.directory()), [])
        # A killed process cannot clean up: only an unreferenced private stage file remains.
        script = ('import os, sys\nsys.path.insert(0, sys.argv[1])\nimport wiki_changes, config_contract, wiki_lifecycle\n'
                  'from pathlib import Path\nvault = Path(sys.argv[2])\nos.replace = lambda *a, **k: os._exit(9)\n'
                  'wiki_changes.create(vault, "base", lambda: wiki_lifecycle.state_layout(vault))\n')
        child = subprocess.run([sys.executable, '-B', '-c', script, str(ROOT / 'scripts'), str(self.vault)])
        self.assertEqual(child.returncode, 9)
        [leftover] = os.listdir(self.directory())
        self.assertTrue(leftover.startswith('.checkpoint-'))
        self.assertEqual(self.call('list')['checkpoints'], [])
        self.fail_with('checkpoint-missing', 'since', '--name', 'base')
        self.create()
        self.assertEqual(self.since()['total'], 0)

    def test_directory_fsync_failure_is_reported(self):
        with mock.patch('wiki_changes.os.fsync', side_effect=[None, OSError('injected')]):
            self.assertEqual(self.create()['status'], 'published-durability-unconfirmed')

    def test_missing_dependency_is_named(self):
        with mock.patch.object(wiki_changes, 'create', side_effect=ModuleNotFoundError(name='markdown_it')):
            self.assertEqual(self.call('create', '--name', 'base', code=1)['code'], 'dependency-missing')


class UnavailableVaultTests(Base):
    def setUp(self):
        super().setUp()
        self.write('a.md', page('a'))
        self.create()

    def test_missing_vault_is_refused_for_every_command(self):
        self.vault.rename(self.root / 'elsewhere')
        for argv in (('since', '--name', 'base'), ('create', '--name', 'x'), ('list',), ('delete', '--name', 'base')):
            with self.subTest(argv=argv):
                self.fail_with('vault-unavailable', *argv)
        self.assertFalse(self.vault.exists())
        self.vault.write_text('not a directory')
        self.fail_with('vault-unavailable', 'since', '--name', 'base')

    def test_missing_symlinked_or_empty_wiki_is_never_all_deleted(self):
        before = self.checkpoint().read_bytes()
        (self.vault / 'wiki').rename(self.vault / 'moved-wiki')
        self.fail_with('wiki-unavailable', 'since', '--name', 'base')
        self.fail_with('wiki-unavailable', 'create', '--name', 'x')
        (self.vault / 'wiki').symlink_to(self.vault / 'moved-wiki')
        self.fail_with('wiki-unavailable', 'since', '--name', 'base')
        (self.vault / 'wiki').unlink()
        (self.vault / 'wiki').mkdir()
        self.write('index.md', 'generated')
        self.fail_with('wiki-empty', 'since', '--name', 'base')
        self.assertEqual(self.checkpoint().read_bytes(), before)

    def test_empty_wiki_checkpoint_reports_additions(self):
        (self.vault / 'wiki/a.md').unlink()
        self.create('empty')
        self.assertEqual(self.since('empty')['total'], 0)
        self.write('b.md', page('b'))
        self.assertEqual(self.since('empty')['counts']['added'], 1)

    def test_moved_obsidian_git_vault_carries_state_but_is_not_compared(self):
        moved = self.root / 'renamed'
        self.vault.rename(moved)
        self.select(moved, None)
        original = str(self.vault)
        self.vault = moved
        before = self.tree()
        error = self.fail_with('checkpoint-other-vault', 'since', '--name', 'base')
        self.assertIn(original, error)
        [item] = self.call('list')['checkpoints']
        self.assertEqual((item['recordedVault'], item['vaultMatches']), (original, False))
        self.fail_with('checkpoint-exists', 'create', '--name', 'base')
        self.assertEqual(self.tree(), before)
        deleted = self.call('delete', '--name', 'base')
        self.assertEqual((deleted['recordedVault'], deleted['vaultMatches']), (original, False))


class ExternalLayoutTests(Base):
    def test_external_and_none_keep_state_outside_and_survive_moves_safely(self):
        for owner in ('external', 'none'):
            with self.subTest(owner=owner):
                self.vault = self.make_vault('vault-' + owner, owner)
                self.write('a.md', page('a', 'p-1'))
                self.create()
                self.assertTrue(self.checkpoint().is_relative_to(self.root / 'state'))
                self.assertFalse((self.vault / '.vault-meta').exists())
                (self.vault / 'wiki/a.md').rename(self.vault / 'wiki/b.md')
                self.assertEqual(self.since()['changes'][0]['evidence'], 'page-id')

                old_checkpoint = self.checkpoint()
                moved = self.root / ('renamed-' + owner)
                self.vault.rename(moved)
                self.fail_with('vault-unavailable', 'since', '--name', 'base')
                self.vault = moved
                self.select(moved, owner)
                self.fail_with('state-layout-missing', 'since', '--name', 'base')
                self.fail_with('state-layout-missing', 'create', '--name', 'x')
                self.assertFalse((moved / '.vault-meta').exists())
                LAYOUT.create_external(moved, owner)
                self.fail_with('checkpoint-missing.*orphaned-state', 'since', '--name', 'base')
                self.assertTrue(old_checkpoint.is_file())
                # A state folder copied to the new identity still names the old path.
                self.directory().mkdir(parents=True)
                shutil.copy(old_checkpoint, self.checkpoint())
                self.fail_with('checkpoint-other-vault', 'since', '--name', 'base')

    def test_config_and_marker_disagreement_is_refused(self):
        self.write('a.md', page('a'))
        self.select(self.vault, 'external')
        self.fail_with('state-layout-missing', 'create', '--name', 'base')
        self.fail_with('state-layout-missing', 'list')
        self.assertFalse((self.vault / '.vault-meta').exists())
        LAYOUT.create_external(self.vault, 'none')
        self.select(self.vault, None)
        for argv in (('create', '--name', 'base'), ('since', '--name', 'base'), ('list',), ('delete', '--name', 'base')):
            with self.subTest(argv=argv):
                self.fail_with('state-layout-unexpected', *argv)
        self.assertFalse((self.vault / '.vault-meta').exists())
        self.assertFalse(self.directory().exists())


@unittest.skipUnless(shutil.which('git'), 'git is not installed')
class GitVaultTests(Base):
    def setUp(self):
        super().setUp()
        self.write('a.md', page('a'))
        subprocess.run(['git', 'init', '-q', str(self.vault)], check=True)

    def git_tree(self):
        return {key: value for key, value in self.tree().items() if '/.git' in key}

    def test_unignored_state_is_refused_before_writing(self):
        self.fail_with('not effectively Git-ignored', 'create', '--name', 'base')
        (self.vault / '.gitignore').write_text('.vault-meta/lifecycle/*\n!.vault-meta/lifecycle/checkpoints/\n')
        self.fail_with('Git-ignored', 'create', '--name', 'base')
        # The actual checkpoint names are checked too, not only the lifecycle scope.
        with mock.patch.object(wiki_changes.wiki_lifecycle, 'exclusion_diagnostic', return_value=[]):
            self.fail_with('checkpoint files are not effectively Git-ignored', 'create', '--name', 'base')
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_ignored_state_and_no_git_writes(self):
        (self.vault / '.gitignore').write_text('.vault-meta/\n')
        before = self.git_tree()
        self.create()
        self.since()
        self.call('list')
        self.assertEqual(self.git_tree(), before)
        subprocess.run(['git', '-C', str(self.vault), 'add', '-f', str(self.checkpoint())], check=True)
        self.fail_with('tracked Git state', 'delete', '--name', 'base')
        self.fail_with('tracked Git state', 'create', '--name', 'other')
        self.assertTrue(self.checkpoint().exists())


if __name__ == '__main__':
    unittest.main()
