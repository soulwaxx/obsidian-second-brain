"""P8 regressions, entirely in temporary fixture homes."""
import json
import sys
import tomllib
from unittest import mock
from pathlib import Path
from test_connect import ConnectCase


class P8Tests(ConnectCase):
    def test_codex_policy_and_old_entry_drift(self):
        self.registry[:] = ['connect_adapters.codex']
        self.apply('codex')
        path = self.home / '.codex/config.toml'
        entry = tomllib.loads(path.read_text())['mcp_servers']['obsidian-wiki']
        self.assertEqual(entry['tool_timeout_sec'], 120)
        self.assertEqual(entry['tools']['wiki_batch_apply']['approval_mode'], 'prompt')
        self.assertEqual(entry['tools']['wiki_batch_recover']['approval_mode'], 'prompt')
        entry.pop('tool_timeout_sec'); entry.pop('tools')
        path.write_text(connect_module.toml_block(('mcp_servers',), 'obsidian-wiki', entry))
        manifest = json.loads(self.manifest.read_text())
        manifest['agents']['codex']['mcp']['entrySha256'] = connect_module.entry_hash(entry)
        self.manifest.write_text(json.dumps(manifest))
        reasons = self.status()['agents']['codex']['reasons']
        self.assertTrue(any('connect codex' in r['detail'] for r in reasons), reasons)
        self.apply('codex')
        self.assertEqual(self.status()['agents']['codex']['state'], 'connected')

    def test_opencode_absent_conflicting_permission_is_manual(self):
        self.registry[:] = ['connect_adapters.opencode']
        path = self.home / '.config/opencode/opencode.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'permission': {'obsidian-wiki_wiki_batch_apply': 'allow'}}))
        self.assertEqual(self.status()['agents']['opencode']['state'], 'manual-only')

    def test_opencode_adopted_permission_drift(self):
        self.registry[:] = ['connect_adapters.opencode']
        path = self.home / '.config/opencode/opencode.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'permission': {f'obsidian-wiki_{tool}': 'ask' for tool in ('wiki_batch_apply', 'wiki_batch_recover', 'wiki_batch_rollback')}}))
        self.apply('opencode')
        doc = json.loads(path.read_text())
        doc['permission']['obsidian-wiki_wiki_batch_apply'] = 'allow'
        path.write_text(json.dumps(doc))
        self.assertTrue(any(r['code'] == 'mcp-policy-outdated' for r in self.status()['agents']['opencode']['reasons']))

    def test_crlf_rules_roundtrip(self):
        path = self.json_dir / 'RULES.md'
        self.json_dir.mkdir()
        path.write_bytes(b'Existing rules\r\n')
        self.apply('fixture-json')
        data = path.read_bytes()
        self.assertNotIn(b'\n', data.replace(b'\r\n', b''))
        self.apply('fixture-json', extra=('--remove',))
        self.assertEqual(path.read_bytes(), b'Existing rules\r\n')

    def test_bom_refusal_and_crlf(self):
        self.json_dir.mkdir()
        path = self.json_dir / 'config.json'
        # Exercise the merge functions directly as well as file-level fixtures.
        with self.assertRaisesRegex(connect_module.Refusal, 'BOM'):
            connect_module.parse_config('json', '\ufeff{}')
        for fmt, text in [('json', '{\r\n  "other": 1\r\n}\r\n'), ('yaml', 'other: 1\r\n'), ('toml', 'other = 1\r\n')]:
            with self.subTest(fmt=fmt):
                out = connect_module.merge_config(fmt, text, ('servers',), 'wiki', {'command': 'x'}, None, False)
                self.assertNotIn('\n', out.replace('\r\n', ''))
                restored = connect_module.merge_config(fmt, out, ('servers',), 'wiki', None, connect_module.entry_hash({'command': 'x'}), False, created_keys=1)
                self.assertNotIn('\n', restored.replace('\r\n', ''))

    def test_remove_suppresses_adapter_notes(self):
        self.apply('fixture-json')
        notes = self.preview('fixture-json', extra=('--remove',))['notes']
        self.assertNotIn('fixture-json: restart the fixture agent', notes)

    def test_copilot_shares_agents_skills(self):
        self.registry[:] = ['connect_adapters.copilot_cli']
        shared = self.home / '.agents/skills/wiki'
        shared.mkdir(parents=True)
        (shared / 'SKILL.md').write_text('external')
        self.assertIn('wiki', self.preview('copilot-cli')['plan']['skillsElsewhere']['copilot-cli'])

    def test_adopted_codex_legacy_entry_is_not_replaced(self):
        self.registry[:] = ['connect_adapters.codex']
        self.apply('codex')
        path = self.home / '.codex/config.toml'
        entry = tomllib.loads(path.read_text())['mcp_servers']['obsidian-wiki']
        entry.pop('tool_timeout_sec'); entry.pop('tools')
        path.write_text(connect_module.toml_block(('mcp_servers',), 'obsidian-wiki', entry))
        manifest = json.loads(self.manifest.read_text())
        manifest['agents']['codex']['mcp'].update(adopted=True, entrySha256=connect_module.entry_hash(entry))
        self.manifest.write_text(json.dumps(manifest))
        before = path.read_bytes()
        self.refused('codex')
        self.assertEqual(path.read_bytes(), before)
        self.apply('codex', extra=('--remove',))
        self.assertEqual(path.read_bytes(), before)

    def test_crlf_trailing_blank_lines_roundtrip(self):
        path = self.json_dir / 'RULES.md'
        self.json_dir.mkdir()
        original = b'Existing rules\r\n\r\n\r\n'
        path.write_bytes(original)
        self.apply('fixture-json')
        self.apply('fixture-json', extra=('--remove',))
        self.assertEqual(path.read_bytes(), original)

    def test_rules_original_bytes_survive_shared_owners(self):
        path = self.json_dir / 'RULES.md'
        self.json_dir.mkdir()
        for original in (b'', b'no newline', b'line\n\n\n', b'  \r\n\r\n'):
            with self.subTest(original=original):
                path.write_bytes(original)
                self.apply('fixture-json', 'fixture-shared')
                self.apply('fixture-json', extra=('--remove',))
                self.apply('fixture-shared', extra=('--remove',))
                self.assertEqual(path.read_bytes(), original)

    def test_earlier_wildcard_does_not_override_approval(self):
        self.registry[:] = ['connect_adapters.opencode']
        path = self.home / '.config/opencode/opencode.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'permission': {'obsidian-wiki_*': 'allow'}}))
        self.apply('opencode')
        self.assertEqual(self.status()['agents']['opencode']['state'], 'connected')

    def test_native_mcp_shadow_is_manual(self):
        self.registry[:] = ['connect_adapters.opencode']
        path = self.home / '.config/opencode/opencode.json'
        path.parent.mkdir(parents=True)
        original = json.dumps({'mcp': {'servers': {'obsidian-wiki': {'type': 'local', 'command': ['mine']}}}})
        path.write_text(original)
        self.assertEqual(self.status()['agents']['opencode']['state'], 'manual-only')
        self.refused('opencode')
        self.assertEqual(path.read_text(), original)

    def test_later_opencode_wildcard_drifts(self):
        self.registry[:] = ['connect_adapters.opencode']
        self.apply('opencode')
        path = self.home / '.config/opencode/opencode.json'
        doc = json.loads(path.read_text())
        doc['permission']['obsidian-wiki_*'] = 'allow'
        path.write_text(json.dumps(doc))
        self.assertEqual(self.status()['agents']['opencode']['state'], 'stale')
        before = path.read_bytes()
        self.refused('opencode')
        self.assertEqual(path.read_bytes(), before)

    def test_concurrent_save_during_staging(self):
        path = self.root / 'file'
        path.write_bytes(b'old')
        real_fsync = connect_module.os.fsync
        def save(fd):
            real_fsync(fd)
            path.write_bytes(b'user save')
        with mock.patch.object(connect_module.os, 'fsync', side_effect=save):
            with self.assertRaises(connect_module.ConnectError):
                connect_module.write_atomic(path, b'new', 0o600, b'old')
        self.assertEqual(path.read_bytes(), b'user save')

import connect as connect_module

if __name__ == '__main__':
    import unittest
    unittest.main()
