"""Premise review list over real scans and ledger snapshots of temporary vaults."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import evidence_impact
import evidence_ledger
import evidence_premises
import maintenance
import wiki_evidence


def digest(data):
    return hashlib.sha256(data).hexdigest()


class PremisesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.vault = Path(temp.name).resolve()
        (self.vault / 'wiki').mkdir()

    def write(self, name, *premises, body='Body.', **meta):
        meta = {'type': 'Note', **meta}
        if 'identity' in meta:
            meta['x-page-id'] = meta.pop('identity')
        if premises:
            meta['x-evidence-dependencies'] = list(premises)
        path = self.vault / 'wiki' / (name + '.md')
        # JSON is a YAML subset, so this is ordinary frontmatter.
        path.write_text('---\n' + ''.join(f'{k}: {json.dumps(v)}\n' for k, v in meta.items()) + '---\n' + body + '\n')
        return digest(path.read_bytes())

    def premise(self, name, identity=None, recorded=None):
        result = {'page': f'wiki/{name}.md'}
        if identity is not None:
            result['pageId'] = identity
        if recorded is not None:
            result['hash'] = recorded
        return result

    def record(self, record):
        path = self.vault / evidence_ledger.record_path(record)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record))

    def snapshot(self):
        records = wiki_evidence._ledger(self.vault)[0]
        pages, pairs = maintenance.scan(self.vault, include_links=False, strict_metadata=True)
        return records, pages, dict(pairs)

    def run_report(self, **kwargs):
        return evidence_premises.premises(*self.snapshot(), **kwargs)

    def listed(self, **kwargs):
        return {item['page'][5:-3]: [row['states'] for row in item['reasons']]
                for item in self.run_report(**kwargs)['items']}

    def states(self, **kwargs):
        return {key: value for key, value in self.run_report(**kwargs)['totals']['states'].items() if value}

    def test_match_change_and_rerecorded_hash(self):
        recorded = self.write('source')
        self.write('synthesis', self.premise('source', recorded=recorded))
        self.write('linker', body='[source](./source.md)', sources=['./source.md'])
        result = self.run_report()
        self.assertEqual(result['items'], [])
        self.assertEqual(result['totals']['pages'], 1)
        self.assertEqual(self.states(), {'matches': 1})

        current = self.write('source', body='Edited.')
        item, = self.run_report()['items']
        self.assertEqual(item['page'], 'wiki/synthesis.md')
        self.assertEqual(item['contentHash'], digest((self.vault / item['page']).read_bytes()))
        row, = item['reasons']
        self.assertEqual((row['states'], row['recordedHash'], row['currentHash']), (['changed'], recorded, current))

        self.write('synthesis', self.premise('source', recorded=current))
        self.assertEqual(self.listed(), {})

    def test_move_missing_reused_path_and_removed_id(self):
        recorded = self.write('old', identity='original')
        self.write('synthesis', self.premise('old', 'original', recorded), status='draft')
        (self.vault / 'wiki/old.md').rename(self.vault / 'wiki/new.md')
        self.assertEqual(self.listed(), {})
        self.assertEqual(self.states(), {'matches': 1, 'moved': 1})

        self.write('old', identity='replacement')  # the old path is reused
        self.assertEqual(self.listed(), {})

        self.write('new', identity='original', body='Edited.')
        self.assertEqual(self.listed(), {'synthesis': [['moved', 'changed']]})
        self.assertEqual(self.run_report()['items'][0]['status'], 'draft')
        self.assertEqual(self.run_report()['items'][0]['reasons'][0]['resolvedPage'], 'wiki/new.md')

        self.write('new')  # ID removed; the declared path holds a different ID
        self.assertEqual(self.listed(), {'synthesis': [['missing']]})
        (self.vault / 'wiki/old.md').unlink()
        self.write('old')  # an unidentified page at the declared path is not silently adopted
        row, = self.run_report()['items'][0]['reasons']
        self.assertEqual((row['resolution'], row['currentHash'], row['hashStatus']), ('missing', None, 'unavailable'))

    def test_path_only_missing_and_not_recorded(self):
        self.write('source')
        self.write('synthesis', self.premise('source'))
        self.write('gone', self.premise('absent'))
        self.assertEqual(self.listed(), {'gone': [['missing', 'not-recorded']]})
        item, = self.run_report(page='wiki/synthesis.md')['items']
        self.assertEqual((item['reviewNeeded'], item['notRecorded'], item['reasons']), (False, 1, []))
        self.assertEqual(item['otherPremises'][0]['states'], ['not-recorded'])
        self.write('source', body='Edited.')
        self.assertNotIn('synthesis', self.listed())

    def test_retired_premise(self):
        deprecated = self.write('deprecated', status='deprecated')
        superseded = self.write('superseded', superseded_by='./deprecated.md')
        self.write('a', self.premise('deprecated', recorded=deprecated))
        self.write('b', self.premise('superseded', recorded=superseded))
        self.write('c', self.premise('deprecated'))
        self.assertEqual(self.listed(), {'a': [['matches', 'deprecated']], 'b': [['matches', 'superseded']],
                                         'c': [['not-recorded', 'deprecated']]})

    def test_ledger_sources(self):
        made = {freshness: evidence_ledger.make_source(f'https://example.test/{freshness}', b'x', freshness=freshness)
                for freshness in ('current', 'stale', 'unknown')}
        altered = evidence_ledger.make_source('https://example.test/altered', b'x', freshness='current')
        altered['locator'] = 'https://example.test/elsewhere'
        for record in [*made.values(), altered]:
            self.record(record)
        absent = 'source-' + '0' * 24
        for name, identity in [*((key, value['id']) for key, value in made.items()),
                               ('altered', altered['id']), ('absent', absent)]:
            self.write(name, {'source': identity})
        self.assertEqual(self.listed(), {'absent': [['missing-source-record']],
                                         'altered': [['invalid-source-identity']],
                                         'stale': [['ledger-source-stale']]})
        self.assertEqual(self.states(), {'ledger-source-current': 1, 'ledger-source-stale': 1,
                                         'ledger-source-currentness-unknown': 1, 'missing-source-record': 1,
                                         'invalid-source-identity': 1})
        row, = self.run_report(page='wiki/unknown.md')['items'][0]['otherPremises']
        self.assertEqual(row['freshness'], 'unknown')

    def test_cycle_self_and_premise_on_review_list(self):
        stale = 'a' * 64
        self.write('a', self.premise('b', recorded=stale), self.premise('a', recorded=stale))
        self.write('b', self.premise('a', recorded=stale))
        self.write('c', self.premise('a'))
        items = {item['page']: item for item in self.run_report()['items']}
        self.assertEqual(sorted(items), ['wiki/a.md', 'wiki/b.md'])
        self.assertEqual(items['wiki/a.md']['premisesOnReviewList'], ['wiki/b.md'])
        self.assertEqual(items['wiki/b.md']['premisesOnReviewList'], ['wiki/a.md'])
        item, = self.run_report(page='wiki/c.md')['items']
        self.assertEqual((item['reviewNeeded'], item['reasons'], item['premisesOnReviewList']),
                         (False, [], ['wiki/a.md']))

    def test_parity_with_impact_edges(self):
        recorded = self.write('old', identity='original')
        self.write('a', self.premise('old', 'original', recorded))
        self.write('b', self.premise('old', 'original', 'a' * 64))
        self.write('c', self.premise('old', 'original'))
        for name in ('old', 'new', None):
            if name == 'new':
                (self.vault / 'wiki/old.md').rename(self.vault / 'wiki/new.md')
            elif name is None:
                (self.vault / 'wiki/new.md').unlink()
            records, pages, hashes = self.snapshot()
            edges = {item['page']: item['via']
                     for item in evidence_impact.impact(pages, hashes, page_id='original')['items']}
            for path, via in edges.items():
                item, = evidence_premises.premises(records, pages, hashes, page=path)['items']
                row, = item['reasons'] + item['otherPremises']
                del row['states']
                self.assertEqual(row, via)
            self.assertEqual(len(edges), 3)

    def test_refusals(self):
        self.write('bad', {'page': '../bad'})
        with self.assertRaisesRegex(ValueError, r'^wiki/bad\.md: invalid evidence dependencies$'):
            self.run_report()
        (self.vault / 'wiki/bad.md').unlink()
        self.write('one', identity='dup')
        self.write('two', identity='dup')
        self.write('synthesis', self.premise('one', 'dup'))
        with self.assertRaisesRegex(ValueError, r'wiki/synthesis\.md: dependency wiki/one\.md \(pageId dup\): ambiguous'):
            self.run_report()
        self.write('synthesis', self.premise('one'))
        with self.assertRaisesRegex(ValueError, r'wiki/synthesis\.md: dependency wiki/one\.md: ambiguous'):
            self.run_report()
        self.write('synthesis')
        self.assertEqual(self.run_report()['items'], [])  # unused duplicates do not refuse
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.run_report(page_id='dup')
        for kwargs, message in (({'page': 'wiki/absent.md'}, 'page not found'), ({'page_id': 'absent'}, 'page not found'),
                                ({'page': '../bad'}, 'canonical|invalid'), ({'page_id': '!'}, 'invalid page ID'),
                                ({'page': 'wiki/one.md', 'page_id': 'dup'}, 'at most one'),
                                ({'limit': 0}, 'limit'), ({'limit': 101}, 'limit'), ({'limit': True}, 'limit')):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, message):
                self.run_report(**kwargs)

    def test_bounds(self):
        self.write('a', self.premise('b'), self.premise('c'))
        self.write('b')
        for name, message in (('MAX_PAGES', 'page limit'), ('MAX_EDGES', 'dependency limit')):
            with mock.patch.object(evidence_impact, name, 1), self.assertRaisesRegex(ValueError, message):
                self.run_report()

    def test_selection_limit_determinism_and_no_mutation(self):
        for name in ('c', 'a', 'b'):
            self.write(name, self.premise('absent'), identity='id-' + name)
        self.write('plain')
        files = {path: path.read_bytes() for path in self.vault.rglob('*') if path.is_file()}

        records, pages, hashes = self.snapshot()
        inputs = copy.deepcopy((records, pages, hashes))
        result = evidence_premises.premises(records, pages, hashes, limit=2)
        self.assertEqual((records, pages, hashes), inputs)
        self.assertEqual([item['page'] for item in result['items']], ['wiki/a.md', 'wiki/b.md'])
        self.assertEqual((result['truncated'], result['limit'], result['totals']['reviewPages']), (True, 2, 3))
        self.assertFalse(self.run_report(limit=3)['truncated'])
        reordered = evidence_premises.premises(records, dict(reversed(pages.items())), hashes, limit=2)
        self.assertEqual(json.dumps(reordered), json.dumps(result))

        chosen = self.run_report(page_id='id-c', limit=1)
        self.assertEqual((chosen['selected'], [item['page'] for item in chosen['items']], chosen['truncated']),
                         ('wiki/c.md', ['wiki/c.md'], False))
        self.assertEqual(chosen['totals'], result['totals'])
        item, = self.run_report(page='wiki/plain.md')['items']
        self.assertEqual((item['premiseCount'], item['reviewNeeded'], item['reasons']), (0, False, []))
        self.assertEqual({path: path.read_bytes() for path in self.vault.rglob('*') if path.is_file()}, files)


if __name__ == '__main__':
    unittest.main()
