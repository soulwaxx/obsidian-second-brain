from pathlib import Path
import hashlib
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import evidence_ledger as ledger
import evidence_trace
import maintenance
import retrieval_reads


class EvidenceTraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name)
        (self.vault / 'wiki').mkdir()
        self.page = self.vault / 'wiki/page.md'
        self.page.write_text('---\ntype: Note\nclaims: [claim-one]\n---\n# Context\nRecorded context.\n')
        self.asset = ledger.make_asset('asset-one', 'notes', 'a.md')
        self.source = ledger.make_source('local:notes/a.md', b'source')
        self.observation = ledger.make_observation(self.asset, self.source, '2026-01-01T00:00:00Z')
        self.claim = ledger.make_claim('claim-one', 'A statement', support=[self.source['id']],
                                       contradictions=['source-' + '0' * 24])
        entry = {'observationId': self.observation['id'], 'sourceId': self.source['id'],
                 'contentHash': self.source['contentHash'], 'pageHash': 'sha256:' + hashlib.sha256(self.page.read_bytes()).hexdigest(),
                 'pageBatchId': 'batch-one', 'reconciledAt': '2026-01-02T00:00:00Z', 'outcome': 'updated'}
        self.baseline = ledger.make_baseline('wiki/page.md', self.asset['id'], [entry])
        self.records = {r['id']: r for r in (self.asset, self.source, self.observation, self.claim, self.baseline)}

    def trace(self, **kwargs):
        pages, hashes = maintenance.scan(self.vault, include_links=False)
        return evidence_trace.trace(self.vault, self.records, pages=pages, hashes=dict(hashes), **kwargs)

    def test_trace_and_mismatch(self):
        result = self.trace(claim='claim-one')
        self.assertEqual(result['evidence'][1]['issues'], ['missing-source-record'])
        self.assertEqual(result['observations'][0]['observedAt'], '2026-01-01T00:00:00Z')
        self.assertEqual(result['reconciliations'][0]['issues'], [])
        self.assertIn('Recorded context', result['passages'][0]['text'])
        self.assertEqual(result['passages'][0]['selection'], 'first-body-context')
        self.assertTrue(result['claim']['recordHash'].startswith('sha256:'))
        json.dumps(result)
        self.page.write_text(self.page.read_text() + 'edited')
        result = self.trace(claim='claim-one')
        self.assertIn('page-hash-mismatch', result['reconciliations'][0]['issues'])

    def test_literal_occurrence_bom_crlf_and_empty_body(self):
        content = '\ufeff---\r\ntype: Note\r\nclaims: [claim-one]\r\n---\r\n' + ('intro ' * 500) + 'A statement' + ' ending\r\n'
        self.page.write_bytes(content.encode('utf-8'))
        result = self.trace(claim='claim-one')
        passage = result['passages'][0]
        self.assertEqual(passage['selection'], 'literal-claim-occurrence')
        self.assertIn('A statement', passage['text'])
        ref = passage['readRef']
        read = retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'],
                                                        start=ref['start'], end=ref['end'], view=ref['view'], max_chars=2000)
        self.assertEqual(read['text'], passage['text'])
        self.page.write_bytes('\ufeff---\r\ntype: Note\r\nclaims: [claim-one]\r\n---\r\n'.encode('utf-8'))
        self.assertEqual(self.trace(claim='claim-one')['passages'], [])

    def test_reuses_scan_and_rejects_mismatched_hash(self):
        pages, hashes = maintenance.scan(self.vault, include_links=False)
        hashes = dict(hashes)
        with patch.object(maintenance, 'scan', side_effect=AssertionError('unexpected scan')):
            evidence_trace.trace(self.vault, self.records, claim='claim-one', pages=pages, hashes=hashes)
        hashes['wiki/page.md'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'snapshot text and hash mismatch'):
            evidence_trace.trace(self.vault, self.records, claim='claim-one', pages=pages, hashes=hashes)

    def test_support_and_contradictions_are_bounded(self):
        supports = [self.source['id'], 'source-' + '1' * 24]
        self.records['claim-one'] = ledger.make_claim('claim-one', 'A statement', support=supports,
                                                      contradictions=['source-' + '0' * 24])
        result = self.trace(claim='claim-one', limit=1)
        self.assertEqual([x['relation'] for x in result['evidence']], ['support', 'contradictions'])
        self.assertTrue(result['truncated']['evidence'])
        self.assertFalse(self.trace(claim='claim-one', limit=2)['truncated']['evidence'])
        self.assertNotIn('support', result['claim'])
        self.assertNotIn('contradictions', result['claim'])
        self.assertEqual(result['relationCounts'], {'support': 2, 'contradictions': 1})

    def test_source_and_observation_hash_mismatches(self):
        other = 'sha256:' + '0' * 64
        self.records[self.source['id']] = {**self.source, 'contentHash': other}
        result = self.trace(claim='claim-one')
        self.assertIn('source-hash-mismatch', result['observations'][0]['issues'])
        self.assertIn('source-identity-mismatch', result['evidence'][0]['issues'])
        self.assertEqual(result['reconciliations'][0]['issues'], [])
        self.records[self.source['id']] = self.source
        entry = {**self.baseline['history'][0], 'contentHash': other}
        self.records[self.baseline['id']] = {**self.baseline, 'history': [entry]}
        result = self.trace(claim='claim-one')
        self.assertEqual(result['observations'][0]['issues'], [])
        self.assertEqual(result['reconciliations'][0]['issues'], ['observation-mismatch'])

    def test_legacy_identity_and_missing_asset(self):
        self.source['locator'] = 'local:notes/other.md'
        del self.records[self.asset['id']]
        result = self.trace(claim='claim-one')
        self.assertIn('source-identity-mismatch', result['evidence'][0]['issues'])
        self.assertIn('source-locator-mismatch', result['observations'][0]['issues'])
        self.assertIn('missing-asset-record', result['observations'][0]['issues'])

    def test_bounds_and_invalid(self):
        for kw in ({'claim': 'bad'}, {'claim': 'claim-one', 'limit': True}, {'claim': 'claim-one', 'limit': 101}, {'claim': 'claim-missing'}):
            with self.assertRaises(ValueError):
                self.trace(**kw)
        self.assertEqual(self.trace(claim='claim-one', limit=1)['truncated'],
                         {k: False for k in ('evidence', 'observations', 'reconciliations', 'passages')})
        self.claim['statement'] = 'x' * 2 * 1024 * 1024
        with self.assertRaises(ValueError):
            self.trace(claim='claim-one')

    def test_concurrent_edit_refused(self):
        original = retrieval_reads.read_snapshot
        calls = 0
        def changed(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.page.write_text('changed')
            return original(*args, **kwargs)
        with patch.object(retrieval_reads, 'read_snapshot', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'changed'):
                self.trace(claim='claim-one')

    def test_symlink_page_refused(self):
        self.page.unlink()
        self.page.symlink_to('/etc/passwd')
        result = self.trace(claim='claim-one')
        self.assertEqual(result['passages'], [])
        self.assertIn('page-missing-or-unavailable', result['reconciliations'][0]['issues'])


if __name__ == '__main__':
    unittest.main()
