from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import review_inbox as inbox


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.vault = self.root / 'vault'
        (self.vault / 'wiki').mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {'HOME': str(self.root), 'XDG_STATE_HOME': str(self.root / 'state')})
        self.env.start()
        self.addCleanup(self.env.stop)
        for name in ('a', 'b'):
            (self.vault / 'wiki' / (name + '.md')).write_text(name)

    def candidate(self):
        refs = []
        for name in ('a', 'b'):
            content = (self.vault / 'wiki' / (name + '.md')).read_bytes()
            refs.append({'page': f'wiki/{name}.md', 'expectedHash': hashlib.sha256(content).hexdigest(),
                         'start': 0, 'end': len(content), 'view': 'current'})
        return inbox.identify({'kind': 'duplicate', 'reason': 'advisory', 'evidence': refs})

    def run_inbox(self, args, candidate=None):
        return inbox.run(self.vault, args, [candidate or self.candidate()])

    def test_list_does_not_write_and_scan_decisions_and_reconsideration(self):
        original = self.candidate()
        self.assertEqual(self.run_inbox(['list'])['items'], [])
        self.assertFalse((self.vault / '.vault-meta').exists())
        self.run_inbox(['scan'])
        self.run_inbox(['accept', '--id', original['id'], '--evidence-hash', original['evidenceHash']])
        self.run_inbox(['scan'])
        item = self.run_inbox(['list'])['items'][0]
        self.assertEqual(item['decision'], 'accept')
        self.assertEqual(len(item['history']), 1)
        (self.vault / 'wiki/a.md').write_text('changed')
        changed = self.candidate()
        self.assertEqual(changed['id'], original['id'])
        self.assertNotEqual(changed['evidenceHash'], original['evidenceHash'])
        self.assertTrue(self.run_inbox(['list'], changed)['items'][0]['stale'])
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.run_inbox(['dismiss', '--id', original['id'], '--evidence-hash', original['evidenceHash']], changed)
        self.run_inbox(['scan'], changed)
        item = self.run_inbox(['list'], changed)['items'][0]
        self.assertIsNone(item['decision'])
        self.assertEqual(len(item['history']), 1)
        self.run_inbox(['comment', '--id', changed['id'], '--evidence-hash', changed['evidenceHash'], '--comment', 'check later'], changed)
        self.assertEqual(self.run_inbox(['list'], changed)['items'][0]['history'][-1]['comment'], 'check later')

    def test_missing_candidates_and_stale_sources_refuse(self):
        c = self.candidate()
        self.run_inbox(['scan'])
        (self.vault / 'wiki/a.md').write_text('new')
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.run_inbox(['defer', '--id', c['id'], '--evidence-hash', c['evidenceHash']], c)
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.run_inbox(['scan'], c)
        inbox.run(self.vault, ['scan'], [])
        self.assertFalse(inbox.run(self.vault, ['list'], [])['items'][0]['active'])

    def test_schema_refusal_and_symlink_refusal(self):
        self.run_inbox(['scan'])
        path = self.vault / '.vault-meta/lifecycle/review/inbox.json'
        path.write_text(json.dumps({'version': 2, 'vault': str(self.vault), 'items': {}}))
        before = path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'schema'):
            self.run_inbox(['scan'])
        self.assertEqual(path.read_bytes(), before)
        path.unlink()
        target = self.root / 'target'
        target.write_text('untouched')
        path.symlink_to(target)
        with self.assertRaises((ValueError, OSError)):
            self.run_inbox(['scan'])
        self.assertEqual(target.read_text(), 'untouched')

    def test_external_layout_and_no_vault_state(self):
        from config_contract import load_state_layout
        layout = load_state_layout().create_external(self.vault, 'none')
        self.run_inbox(['scan'])
        self.assertTrue((layout.lifecycle / 'review/inbox.json').exists())
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_concurrent_state_change_is_not_overwritten(self):
        self.run_inbox(['scan'])
        path = self.vault / '.vault-meta/lifecycle/review/inbox.json'
        real_check = inbox._check_sources
        count = 0
        def modify(*args):
            nonlocal count
            count += 1
            real_check(*args)
            if count == 1:
                path.write_bytes(path.read_bytes() + b' ')
        with mock.patch.object(inbox, '_check_sources', side_effect=modify):
            with self.assertRaisesRegex(ValueError, 'concurrently'):
                self.run_inbox(['scan'])
        self.assertTrue(path.read_bytes().endswith(b' '))


    def test_external_and_none_modes(self):
        from config_contract import load_state_layout
        for owner in ('external', 'none'):
            with self.subTest(owner=owner):
                vault = self.root / ('vault-' + owner)
                (vault / 'wiki').mkdir(parents=True)
                layout = load_state_layout().create_external(vault, owner)
                inbox.run(vault, ['scan'], [])
                self.assertTrue((layout.lifecycle / 'review/inbox.json').is_file())
                self.assertFalse((vault / '.vault-meta').exists())

    def test_tracked_lifecycle_and_unignored_output_refused_before_writing(self):
        life = inbox.wiki_lifecycle
        with mock.patch.object(life, 'git_worktree', return_value=self.vault), \
             mock.patch.object(life, 'visible_outputs', return_value=[]), \
             mock.patch.object(life, 'tracked_outputs', return_value=['.vault-meta/lifecycle/review/other']):
            with self.assertRaisesRegex(ValueError, 'tracked Git state'):
                self.run_inbox(['scan'])
        self.assertFalse((self.vault / '.vault-meta').exists())
        with mock.patch.object(life, 'git_worktree', return_value=self.vault), \
             mock.patch.object(life, 'visible_outputs', return_value=[]), \
             mock.patch.object(life, 'tracked_outputs', return_value=[]), \
             mock.patch.object(inbox.subprocess, 'run', return_value=mock.Mock(returncode=1, stdout=b'')):
            with self.assertRaisesRegex(ValueError, 'not effectively Git-ignored'):
                self.run_inbox(['scan'])
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_changed_or_substituted_staging_file_refused(self):
        self.run_inbox(['scan'])
        destination = self.vault / '.vault-meta/lifecycle/review/inbox.json'
        before = destination.read_bytes()
        original = inbox._verify_stage
        for substitution in (False, True):
            def tamper(fd, name, info, payload):
                if substitution:
                    os.unlink(name, dir_fd=fd)
                    replacement = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=fd)
                    os.write(replacement, payload)
                    os.close(replacement)
                else:
                    writer = os.open(name, os.O_WRONLY, dir_fd=fd)
                    os.write(writer, b'X')
                    os.close(writer)
                return original(fd, name, info, payload)
            with self.subTest(substitution=substitution), mock.patch.object(inbox, '_verify_stage', side_effect=tamper):
                with self.assertRaisesRegex(ValueError, 'staging file changed'):
                    self.run_inbox(['scan'])
                self.assertEqual(destination.read_bytes(), before)

    def test_source_growth_is_bounded_before_publication(self):
        c = self.candidate()
        self.run_inbox(['scan'])
        destination = self.vault / '.vault-meta/lifecycle/review/inbox.json'
        before = destination.read_bytes()
        (self.vault / 'wiki/a.md').write_bytes(b'x' * (inbox.maintenance.MAX_FILE_BYTES + 1))
        with self.assertRaisesRegex(ValueError, 'size limit'):
            self.run_inbox(['scan'], c)
        self.assertEqual(destination.read_bytes(), before)


    def test_malformed_persisted_candidates_refuse_cleanly(self):
        c = self.candidate()
        self.run_inbox(['scan'])
        path = self.vault / '.vault-meta/lifecycle/review/inbox.json'
        original = json.loads(path.read_text())
        for defect in ('kind', 'page', 'empty'):
            data = json.loads(json.dumps(original))
            stored = data['items'][c['id']]['candidate']
            if defect == 'kind':
                stored['kind'] = []
            elif defect == 'page':
                del stored['evidence'][0]['page']
            else:
                stored['evidence'][0]['end'] = stored['evidence'][0]['start']
            path.write_text(json.dumps(data))
            before = path.read_bytes()
            with self.subTest(defect=defect), self.assertRaises(ValueError):
                self.run_inbox(['scan'])
            self.assertEqual(path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
