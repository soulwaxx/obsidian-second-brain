"""Reviewed index adoption on isolated synthetic vaults."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import sys
from unittest import mock
import contextlib
import io

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import index_adopt as adopt


class IndexAdopt(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.vault = self.root / 'vault'
        (self.vault / 'wiki').mkdir(parents=True)
        self.index = self.vault / 'wiki/index.md'
        self.content = adopt.MARKER + b'user reviewed content\n'
        self.index.write_bytes(self.content)
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'vaultPath': str(self.vault)}))
        self.env = {**os.environ, 'HOME': str(self.root), 'OBSIDIAN_AGENT_CONFIG': str(self.config),
                    'OBSIDIAN_VAULT_PATH': '', 'PYTHONDONTWRITEBYTECODE': '1'}

    def cli(self, *args):
        p = subprocess.run(['node', str(ROOT / 'scripts/obsidian-second-brain.mjs'), 'index-adopt',
                            'wiki/index.md', '--json', *args], env=self.env, capture_output=True, text=True)
        return p.returncode, json.loads(p.stdout)

    def preview(self):
        code, result = self.cli()
        self.assertEqual(code, 0, result)
        return result['planHash']

    def test_index_adopt_after_global_option_never_builds(self):
        p = subprocess.run(['node', str(ROOT / 'scripts/obsidian-second-brain.mjs'),
                            '--vault', str(self.vault), 'index-adopt', '--json'],
                           env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        error = json.loads(p.stdout)
        self.assertEqual(error['code'], 'invalid-arguments')
        self.assertIn('index-adopt must be the first argument', error['error'])
        self.assertFalse((self.vault / '.vault-meta').exists())
        self.assertEqual(self.index.read_bytes(), self.content)

    def test_apply_and_replay(self):
        before = self.index.stat()
        h = self.preview()
        self.assertFalse((self.vault / '.vault-meta').exists())
        code, result = self.cli('--apply', '--confirm', h)
        self.assertEqual(code, 0, result)
        journal = self.vault / '.vault-meta' / adopt.ownership.JOURNAL_NAME
        recorded = journal.read_bytes()
        self.assertEqual(json.loads(recorded)['entries']['wiki/index.md']['after'],
                         adopt.ownership.fingerprint(self.content))
        self.assertNotEqual(self.cli('--apply', '--confirm', h)[0], 0)
        self.assertEqual(journal.read_bytes(), recorded)
        self.assertEqual(self.index.read_bytes(), self.content)
        self.assertEqual(self.index.stat().st_ino, before.st_ino)

    def test_conflicting_second_approval_is_refused(self):
        h = self.preview()
        self.assertEqual(self.cli('--apply', '--confirm', h)[0], 0)
        journal = self.vault / '.vault-meta' / adopt.ownership.JOURNAL_NAME
        recorded = journal.read_bytes()
        self.index.write_bytes(self.content + b'new content')
        changed = self.index.read_bytes()
        self.assertNotEqual(self.cli('--apply', '--confirm', self.preview())[0], 0)
        self.assertEqual(journal.read_bytes(), recorded)
        self.assertEqual(self.index.read_bytes(), changed)

    def test_prepublication_races_refuse(self):
        for change in ('index', 'config', 'directory'):
            with self.subTest(change=change):
                old = self.vault / 'old-wiki'
                if old.exists():
                    old.rmdir()
                self.index.write_bytes(self.content)
                self.config.write_text(json.dumps({'vaultPath': str(self.vault)}))
                _, bound, identity = adopt.config_snapshot(self.config)
                _, digest, _, _ = adopt.inspect(self.vault, 'wiki/index.md', bound, identity)
                original = adopt.ownership._store_locked
                def staged(context, state, before_publish=None):
                    def mutate():
                        if change == 'index':
                            self.index.write_bytes(self.content + b'changed')
                        elif change == 'config':
                            self.config.write_text(self.config.read_text() + ' ')
                        else:
                            old = self.vault / 'old-wiki'
                            (self.vault / 'wiki').rename(old)
                            (self.vault / 'wiki').mkdir()
                            os.link(old / 'index.md', self.index)
                            (old / 'index.md').unlink()
                        before_publish()
                    return original(context, state, before_publish=mutate)
                with mock.patch.object(adopt.ownership, '_store_locked', side_effect=staged), contextlib.redirect_stdout(io.StringIO()):
                    result = adopt.main(['wiki/index.md', '--apply', '--confirm', digest, '--json'],
                        config_path=lambda _: self.config,
                        resolve_vault=lambda _, settings: Path(settings['vaultPath']))
                self.assertNotEqual(result, 0)
                self.assertFalse((self.vault / '.vault-meta' / adopt.ownership.JOURNAL_NAME).exists())

    def test_stale_content_config_and_replacement(self):
        for change in ('content', 'config', 'config-replace', 'replace'):
            with self.subTest(change=change):
                self.index.write_bytes(self.content)
                self.config.write_text(json.dumps({'vaultPath': str(self.vault)}))
                h = self.preview()
                if change == 'content': self.index.write_bytes(self.content + b'x')
                if change == 'config': self.config.write_text(self.config.read_text() + ' ')
                if change == 'config-replace':
                    p = self.config.with_name('temp-config'); p.write_bytes(self.config.read_bytes()); os.replace(p, self.config)
                if change == 'replace':
                    p = self.index.with_name('temp'); p.write_bytes(self.content); os.replace(p, self.index)
                self.assertNotEqual(self.cli('--apply', '--confirm', h)[0], 0)
                self.assertFalse((self.vault / '.vault-meta').exists())

    def test_invalid_targets(self):
        h = self.preview()
        os.link(self.index, self.index.with_name('hardlink'))
        self.assertNotEqual(self.cli('--apply', '--confirm', h)[0], 0)
        self.index.with_name('hardlink').unlink()
        self.index.unlink(); self.index.symlink_to('missing')
        self.assertNotEqual(self.cli()[0], 0)
        self.index.unlink(); self.index.mkdir()
        self.assertNotEqual(self.cli()[0], 0)
        self.index.rmdir(); self.index.write_bytes(b'not generated')
        self.assertNotEqual(self.cli()[0], 0)

    def test_wrong_path_alias_and_git_journal(self):
        page = self.vault / 'wiki/page.md'
        page.write_bytes(self.content)
        code, result = self.cli('--vault', str(self.vault))
        self.assertEqual(code, 0, result)
        proc = subprocess.run(['node', str(ROOT / 'scripts/obsidian-second-brain.mjs'), 'index-adopt',
                               'wiki/page.md', '--json'], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        alias = self.index.with_name('Index.md')
        if not alias.exists():
            alias.write_bytes(self.content)
            self.assertNotEqual(self.cli()[0], 0)
            alias.unlink()
        subprocess.run(['git', 'init', '-q', str(self.vault)], check=True)
        h = self.preview()
        self.assertEqual(self.cli('--apply', '--confirm', h)[0], 0)
        self.assertTrue((self.vault / '.git' / adopt.ownership.JOURNAL_NAME).exists())
        self.assertEqual(self.index.read_bytes(), self.content)

    def test_directory_replacement_with_same_index_is_stale(self):
        h = self.preview()
        old = self.vault / 'old-wiki'
        (self.vault / 'wiki').rename(old)
        (self.vault / 'wiki').mkdir()
        os.link(old / 'index.md', self.index)
        (old / 'index.md').unlink()
        self.assertNotEqual(self.cli('--apply', '--confirm', h)[0], 0)
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_config_snapshot_refuses_aliases_and_fifo(self):
        self.config.unlink()
        os.mkfifo(self.config)
        p = subprocess.run(['node', str(ROOT / 'scripts/obsidian-second-brain.mjs'), 'index-adopt',
                            'wiki/index.md', '--json', '--vault', str(self.vault)],
                           env=self.env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(p.returncode, 0)
        self.config.unlink()
        real = self.root / 'real'; real.mkdir()
        (real / 'config.json').write_text('{}')
        (self.root / 'alias').symlink_to(real, target_is_directory=True)
        self.assertNotEqual(self.cli('--vault', str(self.vault), '--config',
                                     str(self.root / 'alias/config.json'))[0], 0)
        self.assertEqual(self.cli('--vault', str(self.vault), '--config',
                                  str(self.root / 'missing.json'))[0], 0)
        for bad in ('{', '{"n":NaN}', '[' * 200000):
            (real / 'config.json').write_text(bad)
            with self.assertRaisesRegex(OSError, 'invalid selected integration config'):
                adopt.config_snapshot(real / 'config.json')
            self.assertNotEqual(self.cli('--vault', str(self.vault), '--config',
                                         str(real / 'config.json'))[0], 0)

    def test_path_components_and_nfd(self):
        for name in ('bad\\name', 'bad\x1bname'):
            directory = self.vault / 'wiki' / name
            directory.mkdir()
            (directory / 'index.md').write_bytes(self.content)
            with self.assertRaises(OSError):
                adopt.inspect(self.vault, f'wiki/{name}/index.md', {}, None)
        name = 'e\u0301'
        directory = self.vault / 'wiki' / name
        directory.mkdir()
        (directory / 'index.md').write_bytes(self.content)
        adopt.inspect(self.vault, f'wiki/{name}/index.md', {}, None)

    def test_preview_escapes_terminal_controls_but_json_preserves_content(self):
        content = adopt.MARKER + b'hello\x1b[2J\r\tworld\n'
        self.index.write_bytes(content)
        code, result = self.cli()
        self.assertEqual(code, 0)
        self.assertEqual(result['content'], content.decode())
        p = subprocess.run(['node', str(ROOT / 'scripts/obsidian-second-brain.mjs'), 'index-adopt',
                            'wiki/index.md'], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn('\x1b', p.stdout)
        self.assertIn('\\u001b', p.stdout)
        self.assertIn('\\u000d', p.stdout)

    def test_second_device_sync_names_recovery(self):
        sys.path.insert(0, str(ROOT / 'skills/wiki/scripts/okf_mw'))
        import sync
        (self.vault / 'wiki/page.md').write_text('---\ntype: note\n---\n')
        status = sync.sync_directory(str(self.vault / 'wiki'), '')
        self.assertEqual(status[0], 'ERROR')
        self.assertIn('index-adopt', status[2])
        self.assertEqual(self.cli('--apply', '--confirm', self.preview())[0], 0)
        self.assertEqual(self.index.read_bytes(), self.content)
        self.assertNotEqual(sync.sync_directory(str(self.vault / 'wiki'), '')[0], 'ERROR')


if __name__ == '__main__': unittest.main()
