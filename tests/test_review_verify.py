"""Independent review uses only disposable source and draft files."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import review_verify


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.vault = self.root / 'vault'
        (self.vault / 'wiki').mkdir(parents=True)
        self.source = self.vault / 'wiki' / 'source.md'
        self.source.write_text('Source with 12 citations and history.\n')
        self.draft = self.root / 'draft.md'
        self.draft.write_text('Draft.\n')
        self.mfile = self.root / 'manifest.json'
        self.vfile = self.root / 'verdict.json'
        result = review_verify.run(self.vault, ['prepare', '--source', 'wiki/source.md',
                                               '--draft', str(self.draft), '--author', 'Alice'])
        self.manifest = result['manifest']
        self.verdict = {'manifestHash': result['manifestHash'], 'reviewer': 'Bob',
                        'verdict': 'accept', 'checks': {key: 'pass' for key in review_verify.CHECKS}}

    def check(self):
        self.mfile.write_text(json.dumps(self.manifest))
        self.vfile.write_text(json.dumps(self.verdict))
        return review_verify.run(self.vault, ['check', '--manifest', str(self.mfile), '--verdict', str(self.vfile)])

    def test_accept_and_no_vault_writes(self):
        before = self.source.read_bytes()
        self.assertEqual(self.check()['status'], 'reviewed')
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(list((self.vault / 'wiki').iterdir()), [self.source])

    def test_rejection_and_independence(self):
        for change in ('reviewer', 'verdict', 'check', 'missing', 'binding'):
            with self.subTest(change=change):
                original = json.loads(json.dumps(self.verdict))
                if change == 'reviewer': self.verdict['reviewer'] = 'ALICE'
                if change == 'verdict': self.verdict['verdict'] = 'reject'
                if change == 'check': self.verdict['checks']['numbers'] = 'fail'
                if change == 'missing': del self.verdict['checks']['links']
                if change == 'binding': self.verdict['manifestHash'] = '0' * 64
                with self.assertRaises(ValueError): self.check()
                self.verdict = original

    def test_every_check_is_required_and_can_reject(self):
        for key in review_verify.CHECKS:
            with self.subTest(key=key):
                self.verdict['checks'][key] = 'fail'
                with self.assertRaises(ValueError): self.check()
                self.verdict['checks'][key] = 'pass'
                del self.verdict['checks'][key]
                with self.assertRaises(ValueError): self.check()
                self.verdict['checks'][key] = 'pass'

    def test_duplicate_json_keys_refused(self):
        self.mfile.write_text(json.dumps(self.manifest))
        self.vfile.write_text('{"reviewer":"Bob","reviewer":"Eve"}')
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            review_verify.run(self.vault, ['check', '--manifest', str(self.mfile), '--verdict', str(self.vfile)])

    def test_stale_source_and_draft(self):
        for path in (self.source, self.draft):
            with self.subTest(path=path):
                old = path.read_bytes()
                path.write_bytes(old + b'changed')
                with self.assertRaisesRegex(ValueError, 'stale'): self.check()
                path.write_bytes(old)

    def test_changes_during_verification_are_refused(self):
        prepare = ['prepare', '--source', 'wiki/source.md', '--draft', str(self.draft), '--author', 'Alice']
        for action in ('prepare', 'check'):
            for changed in ('source', 'draft'):
                with self.subTest(action=action, changed=changed):
                    source_bytes, draft_bytes = self.source.read_bytes(), self.draft.read_bytes()
                    read_external = review_verify._external_file
                    read_source = review_verify._source_snapshot
                    source_calls = 0
                    def external(vault, name, limit):
                        result = read_external(vault, name, limit)
                        if changed == 'source' and name == str(self.draft):
                            self.source.write_bytes(source_bytes + b' changed')
                        return result
                    def source(vault, page, budget):
                        nonlocal source_calls
                        source_calls += 1
                        result = read_source(vault, page, budget)
                        if changed == 'draft' and source_calls == 2:
                            self.draft.write_bytes(draft_bytes + b' changed')
                        return result
                    try:
                        with patch.object(review_verify, '_external_file', side_effect=external), \
                             patch.object(review_verify, '_source_snapshot', side_effect=source):
                            with self.assertRaisesRegex(ValueError, 'stale ' + changed):
                                if action == 'check': self.check()
                                else: review_verify.run(self.vault, prepare)
                    finally:
                        self.source.write_bytes(source_bytes)
                        self.draft.write_bytes(draft_bytes)

    def test_both_passes_are_bounded(self):
        size = self.source.stat().st_size
        original = review_verify._source_snapshot
        calls = []
        def source(vault, page, budget):
            calls.append(budget)
            return original(vault, page, budget)
        with patch.object(review_verify, 'MAX_TOTAL_SOURCE_BYTES', size), \
             patch.object(review_verify, '_source_snapshot', side_effect=source):
            self.check()
        self.assertEqual(len(calls), 2)
        self.assertIsNot(calls[0], calls[1])
        self.assertTrue(all(b.bytes_left == 0 for b in calls))

    def test_unsafe_inputs_and_invalid_arguments(self):
        with self.assertRaises(ValueError):
            review_verify.run(self.vault, ['prepare', '--source', 'wiki/../secret.md', '--draft', str(self.draft), '--author', 'Alice'])
        with self.assertRaises(ValueError):
            review_verify.run(self.vault, ['prepare', '--source', 'wiki/source.md', '--draft', str(self.source), '--author', 'Alice'])
        with self.assertRaises(ValueError): review_verify.run(self.vault, ['check'])
        self.draft.unlink()
        self.draft.symlink_to(self.source)
        with self.assertRaises(ValueError): self.check()

    def test_external_file_limits_before_and_during_read(self):
        data = b'x' * 16
        self.draft.write_bytes(data)
        self.assertEqual(review_verify._external_file(self.vault, str(self.draft), 16), data)
        with self.assertRaisesRegex(ValueError, 'size limit'):
            review_verify._external_file(self.vault, str(self.draft), 15)
        # Simulate growth after fstat: bounded read still catches the extra byte.
        original = review_verify.os.fstat
        def understated(fd):
            info = original(fd)
            values = list(info)
            values[6] = 15
            return type(info)(values)
        with patch.object(review_verify.os, 'fstat', side_effect=understated):
            with self.assertRaisesRegex(ValueError, 'size limit'):
                review_verify._external_file(self.vault, str(self.draft), 15)

    def test_json_size_and_nesting_limits(self):
        self.mfile.write_text('[' * review_verify.MAX_JSON_DEPTH + '"[\\\"{"' + ']' * review_verify.MAX_JSON_DEPTH)
        review_verify._json_file(self.vault, str(self.mfile))
        self.mfile.write_text('[' * (review_verify.MAX_JSON_DEPTH + 1) + '0' + ']' * (review_verify.MAX_JSON_DEPTH + 1))
        with self.assertRaisesRegex(ValueError, 'invalid review JSON'):
            review_verify._json_file(self.vault, str(self.mfile))
        self.mfile.write_text('{}')
        with patch.object(review_verify.json, 'loads', side_effect=RecursionError):
            with self.assertRaisesRegex(ValueError, 'invalid review JSON'):
                review_verify._json_file(self.vault, str(self.mfile))
        self.mfile.write_bytes(b' ' * (review_verify.MAX_JSON_BYTES + 1))
        with self.assertRaisesRegex(ValueError, 'size limit'):
            review_verify._json_file(self.vault, str(self.mfile))

    def test_source_count_limits_on_both_paths(self):
        sources = sum((['--source', f'wiki/{i}.md'] for i in range(review_verify.MAX_SOURCES + 1)), [])
        with self.assertRaisesRegex(ValueError, 'source count'):
            review_verify.run(self.vault, ['prepare', *sources, '--draft', str(self.draft), '--author', 'Alice'])
        self.manifest['sources'] = [{'page': f'wiki/{i:03}.md', 'sha256': '0' * 64}
                                    for i in range(review_verify.MAX_SOURCES + 1)]
        with self.assertRaises(ValueError): self.check()

    def test_source_byte_budgets_and_generated_pages(self):
        args = ['prepare', '--source', 'wiki/source.md', '--draft', str(self.draft), '--author', 'Alice']
        size = self.source.stat().st_size
        with patch.object(review_verify, 'MAX_SOURCE_BYTES', size):
            review_verify.run(self.vault, args)
        with patch.object(review_verify, 'MAX_SOURCE_BYTES', size - 1):
            with self.assertRaisesRegex(ValueError, 'source size'): review_verify.run(self.vault, args)
            with self.assertRaisesRegex(ValueError, 'source size'): self.check()
        other = self.vault / 'wiki' / 'other.md'
        other.write_bytes(self.source.read_bytes())
        with patch.object(review_verify, 'MAX_TOTAL_SOURCE_BYTES', size * 2 - 1):
            with self.assertRaisesRegex(ValueError, 'source size'):
                review_verify.run(self.vault, args + ['--source', 'wiki/other.md'])
        for name in ('index.md', 'LOG.md', '_plan.md', '.hidden.md'):
            with self.subTest(name=name):
                (self.vault / 'wiki' / name).write_text('generated')
                with self.assertRaises(ValueError):
                    review_verify.run(self.vault, ['prepare', '--source', 'wiki/' + name,
                                                  '--draft', str(self.draft), '--author', 'Alice'])
                self.manifest['sources'][0]['page'] = 'wiki/' + name
                self.verdict['manifestHash'] = review_verify._manifest_hash(self.manifest)
                with self.assertRaises(ValueError): self.check()

    def test_sibling_work_limit(self):
        with patch.object(review_verify, 'MAX_SIBLING_ENTRIES', 1):
            with self.assertRaisesRegex(ValueError, 'sibling scan limit'):
                review_verify.run(self.vault, ['prepare', '--source', 'wiki/source.md',
                                              '--draft', str(self.draft), '--author', 'Alice'])

    def test_manifest_tamper_and_wrong_vault(self):
        self.manifest['author'] = 'Mallory'
        with self.assertRaises(ValueError): self.check()
        self.manifest['author'] = 'Alice'
        other = self.root / 'other'
        other.mkdir()
        self.mfile.write_text(json.dumps(self.manifest))
        self.vfile.write_text(json.dumps(self.verdict))
        with self.assertRaises(ValueError):
            review_verify.run(other, ['check', '--manifest', str(self.mfile), '--verdict', str(self.vfile)])


if __name__ == '__main__':
    unittest.main()
