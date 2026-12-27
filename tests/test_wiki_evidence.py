from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import evidence_ledger
import wiki_evidence


class EvidenceCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve() / 'vault'
        (self.vault / 'wiki').mkdir(parents=True)
        self.config = Path(self.temp.name) / 'config.json'
        self.config.write_text(json.dumps({'vaultPath': str(self.vault)}))
        (self.vault / 'wiki/a.md').write_text('---\ntype: Note\nx-page-id: note-0\nclaims: [claim-one]\n---\nHello.\n')

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'),
                               'evidence', *args, '--vault', str(self.vault), '--json'],
                              env={**os.environ, 'OBSIDIAN_AGENT_CONFIG': str(self.config)},
                              text=True, capture_output=True, timeout=30)

    def record(self, record):
        path = self.vault / evidence_ledger.record_path(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))
        return path

    def test_identity_and_strict_metadata(self):
        result = self.cli('identity', '--page-id', 'note-0')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)['page'], 'wiki/a.md')
        (self.vault / 'wiki/legacy.md').write_text('Old page without frontmatter')
        self.assertEqual(self.cli('identity', '--page-id', 'note-0').returncode, 0)
        for malformed in ('---\nx-page-id: x\nx-page-id: y\n---\n', '---\nx-page-id: [\n---\n', '---\nx-page-id: x\n'):
            (self.vault / 'wiki/legacy.md').write_text(malformed)
            result = self.cli('identity', '--page-id', 'note-0')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('frontmatter', result.stdout)

    def test_trace_explain_legacy_source_identity(self):
        source = evidence_ledger.make_source('https://example.test/a', b'content')
        source['id'] = 'source-000000000000000000000000'
        self.record(source)
        self.record(evidence_ledger.make_claim('claim-one', 'A claim', support=[source['id']]))
        trace = self.cli('trace', '--claim', 'claim-one')
        self.assertEqual(trace.returncode, 0, trace.stdout + trace.stderr)
        self.assertIn('source-identity-mismatch', trace.stdout)
        explanation = self.cli('explain', '--page-id', 'note-0')
        self.assertEqual(explanation.returncode, 0, explanation.stdout + explanation.stderr)
        self.assertEqual(json.loads(explanation.stdout)['page'], 'wiki/a.md')

    def test_ledger_limits_and_concurrent_change(self):
        record = evidence_ledger.make_claim('claim-one', 'A claim')
        self.record(record)
        with patch.object(wiki_evidence, 'MAX_RECORD_BYTES', 1):
            with self.assertRaises(ValueError):
                wiki_evidence._ledger(self.vault)
        first = wiki_evidence._ledger(self.vault)[1]
        self.record(evidence_ledger.make_claim('claim-two', 'Another claim'))
        self.assertNotEqual(first, wiki_evidence._ledger(self.vault)[1])
        os.symlink('claim-one.json', self.vault / 'wiki/meta/evidence/link.json')
        with self.assertRaisesRegex(ValueError, 'unsafe'):
            wiki_evidence._ledger(self.vault)

    def test_non_utf8_malformed_and_special_records_are_refused(self):
        path = self.record(evidence_ledger.make_claim('claim-one', 'A claim'))
        text = path.read_text()
        for raw in (text.encode('utf-16'), b'[]', b'{', json.dumps({**json.loads(text), 'review': 3}).encode()):
            path.write_bytes(raw)
            with self.subTest(raw=raw[:8]), self.assertRaisesRegex(ValueError, 'invalid evidence ledger record'):
                wiki_evidence._ledger(self.vault)
        path.unlink()
        os.mkfifo(path)
        with self.assertRaisesRegex(ValueError, 'unsafe'):
            wiki_evidence._ledger(self.vault)

    def test_finder_metadata_is_ignored_and_other_entries_are_named(self):
        path = self.record(evidence_ledger.make_claim('claim-one', 'A claim'))
        (path.parent / '.DS_Store').write_bytes(b'\x00')
        self.assertEqual(list(wiki_evidence._ledger(self.vault)[0]), ['claim-one'])
        (path.parent / 'notes.txt').write_text('x')
        with self.assertRaisesRegex(ValueError, r'notes\.txt'):
            wiki_evidence._ledger(self.vault)

    def test_invalid_tagged_scalars_and_oversized_output_are_reported_as_json(self):
        bad = self.vault / 'wiki/bad.md'
        for value in ('!!bool foo', '!!timestamp foo', '!!int ""'):
            bad.write_text(f'---\ntype: Note\nd: {value}\n---\n')
            result = self.cli('identity', '--page-id', 'note-0')
            with self.subTest(value=value):
                self.assertEqual(result.returncode, 1)
                self.assertIn('wiki/bad.md', json.loads(result.stdout)['error'])
        bad.write_bytes(b'\xff\xfe')
        result = self.cli('identity', '--page-id', 'note-0')
        self.assertEqual((result.returncode, json.loads(result.stdout)), (1, {'error': 'wiki/bad.md: page is not valid UTF-8'}))
        bad.unlink()
        output = io.StringIO()
        with patch.object(wiki_evidence, 'MAX_OUTPUT_BYTES', 1), contextlib.redirect_stdout(output):
            code = wiki_evidence.main(['identity', '--page-id', 'note-0', '--json'], config_path=lambda value: value,
                                      resolve_vault=lambda *_: self.vault, load_config=lambda _: ({}, None))
        self.assertEqual((code, json.loads(output.getvalue())), (1, {'error': 'evidence output limit exceeded'}))

    def test_ledger_change_during_report_is_refused(self):
        self.record(evidence_ledger.make_claim('claim-one', 'A claim'))
        real = wiki_evidence.maintenance.scan

        def scan(*args, **kwargs):
            result = real(*args, **kwargs)
            self.record(evidence_ledger.make_claim('claim-one', 'An edited claim'))
            return result

        output = io.StringIO()
        with patch.object(wiki_evidence.maintenance, 'scan', scan), contextlib.redirect_stdout(output):
            code = wiki_evidence.main(['trace', '--claim', 'claim-one', '--json'], config_path=lambda value: value,
                                      resolve_vault=lambda *_: self.vault, load_config=lambda _: ({}, None))
        self.assertEqual(code, 1)
        self.assertIn('ledger changed', output.getvalue())

    def test_impact_follows_moves_and_sources_without_writing(self):
        source = evidence_ledger.make_source('https://example.test/a', b'content')['id']
        wiki = self.vault / 'wiki'
        (wiki / 'b.md').write_text('---\ntype: Note\nx-evidence-dependencies:\n  - page: wiki/a.md\n    pageId: note-0\n---\nB\n')
        (wiki / 'c.md').write_text(f'---\ntype: Note\nx-evidence-dependencies:\n  - source: {source}\n---\nC\n')
        (wiki / 'd.md').write_text('---\ntype: Note\nx-evidence-dependencies:\n  - page: wiki/c.md\n---\nD\n')
        (wiki / 'linked.md').write_text('---\ntype: Note\n---\n[A](./moved.md)\n')
        (wiki / 'a.md').rename(wiki / 'moved.md')
        before = {p: p.read_bytes() for p in self.vault.rglob('*') if p.is_file()}

        def items(*args):
            result = self.cli('impact', *args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return [(i['page'], i['distance'], i['via'].get('resolution')) for i in json.loads(result.stdout)['items']]

        self.assertEqual(items('--page-id', 'note-0'), [('wiki/b.md', 1, 'moved')])
        self.assertEqual(items('--page', 'wiki/moved.md'), [('wiki/b.md', 1, 'moved')])
        self.assertEqual(items('--source', source), [('wiki/c.md', 1, None), ('wiki/d.md', 2, 'resolved')])
        self.assertEqual({p: p.read_bytes() for p in self.vault.rglob('*') if p.is_file()}, before)

    def test_neighbors_and_premises_are_wired_read_only(self):
        (self.vault / 'wiki/b.md').write_text(
            '---\ntype: Note\nx-evidence-dependencies:\n  - {page: wiki/a.md, pageId: note-0, hash: ' + 'a' * 64
            + '}\n---\nSee [c](./c.md).\n')
        (self.vault / 'wiki/c.md').write_text('---\ntype: Note\n---\nLeaf.\n')
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in self.vault.rglob('*.md')}

        def pages(*args):
            result = self.cli(*args)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return [item['page'] for item in json.loads(result.stdout)['items']]

        self.assertEqual(pages('neighbors', '--page-id', 'note-0'), ['wiki/b.md'])
        self.assertEqual(pages('neighbors', '--page-id', 'note-0', '--depth', '2'), ['wiki/b.md', 'wiki/c.md'])
        self.assertEqual(pages('neighbors', '--page', 'wiki/b.md', '--limit', '1'), ['wiki/a.md'])
        self.assertEqual(pages('neighbors', '--page', 'wiki/b.md', '--direction', 'in'), [])
        self.assertEqual(pages('neighbors', '--page', 'wiki/b.md', '--kind', 'link', '--kind', 'evidence'), ['wiki/c.md'])
        self.assertEqual(pages('premises'), ['wiki/b.md'])
        self.assertEqual(pages('premises', '--page', 'wiki/c.md'), ['wiki/c.md'])
        for arguments in (('neighbors', '--page', 'wiki/b.md', '--depth', '4'), ('neighbors',),
                          ('premises', '--limit', '0'), ('premises', '--page', 'wiki/none.md')):
            result = self.cli(*arguments)
            self.assertEqual(result.returncode, 1, arguments)
            self.assertIn('error', json.loads(result.stdout))
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns)
                                  for path in self.vault.rglob('*.md')})

    def test_neighbors_and_premises_refuse_a_ledger_change(self):
        for operation in (['neighbors', '--page', 'wiki/a.md'], ['premises']):
            with patch.object(wiki_evidence, '_ledger', side_effect=[({}, None), ({}, [('claim.json', 'x')])]):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = wiki_evidence.main([*operation, '--json'], config_path=lambda value: value,
                                              resolve_vault=lambda *_: self.vault, load_config=lambda _: ({}, None))
            self.assertEqual(code, 1)
            self.assertIn('ledger changed', output.getvalue())

    def test_duplicate_json_keys_and_hardlinks_are_refused(self):
        path = self.record(evidence_ledger.make_claim('claim-one', 'A claim'))
        raw = path.read_text()
        path.write_text(raw[:-1] + ', "kind": "claim"}')
        with self.assertRaisesRegex(ValueError, 'duplicate key'):
            wiki_evidence._ledger(self.vault)
        path.write_text(raw)
        link = self.vault.parent / 'linked-record.json'
        os.link(path, link)
        with self.assertRaisesRegex(ValueError, 'unsafe'):
            wiki_evidence._ledger(self.vault)

    def test_maintenance_strict_opt_in(self):
        import maintenance
        bad = self.vault / 'wiki/bad.md'
        bad.write_text('---\nx-page-id: one\nx-page-id: two\n---\n')
        self.assertEqual(maintenance.scan(self.vault, include_links=False)[0]['wiki/bad.md']['meta'], {})
        with self.assertRaisesRegex(ValueError, 'frontmatter'):
            maintenance.scan(self.vault, include_links=False, strict_metadata=True)
        bad.write_text('---\ntype: Note\ndate: 2020-99-99\n---\n')
        self.assertEqual(maintenance.scan(self.vault, include_links=False, strict_metadata=True)[0]['wiki/bad.md']['meta']['date'], '2020-99-99')

    def test_bad_arguments_are_refused(self):
        self.assertNotEqual(self.cli('identity').returncode, 0)
        self.assertNotEqual(self.cli('trace', '--claim', 'claim-one', '--limit', '101').returncode, 0)
        self.assertNotEqual(self.cli('impact', '--page', 'wiki/a.md', '--depth', '0').returncode, 0)


if __name__ == '__main__':
    unittest.main()
