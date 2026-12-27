"""Dependency impact traversal over synthetic maintenance snapshots."""
import sys
from pathlib import Path
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import evidence_impact

A = 'a' * 64
B = 'b' * 64
SOURCE = 'source-' + '1' * 24


def page(identity=None, deps=()):
    meta = {'test_dependencies': list(deps)}
    if identity is not None:
        meta['x-page-id'] = identity
    return {'meta': meta}


def dep(path, identity=None, digest=None):
    result = {'page': 'wiki/' + path + '.md'}
    if identity is not None:
        result['pageId'] = identity
    if digest is not None:
        result['hash'] = digest
    return result


class ImpactTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(evidence_impact.evidence_dependencies, 'dependencies',
                                    side_effect=lambda meta: meta['test_dependencies'])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.pages = {
            'wiki/new.md': page('original'),
            'wiki/old.md': page('replacement'),
            'wiki/first.md': page('first', [dep('old', 'original', A)]),
            'wiki/second.md': page('second', [dep('first', 'first', B)]),
            'wiki/third.md': page(deps=[dep('second'), {'source': SOURCE}]),
        }
        self.hashes = {path: A for path in self.pages}

    def run_impact(self, **kwargs):
        return evidence_impact.impact(self.pages, self.hashes, **kwargs)

    def test_move_path_reuse_transitive_and_hashes(self):
        result = self.run_impact(page='wiki/new.md')
        self.assertEqual([(x['page'], x['distance']) for x in result['items']],
                         [('wiki/first.md', 1), ('wiki/second.md', 2), ('wiki/third.md', 3)])
        first, second, third = [x['via'] for x in result['items']]
        self.assertEqual((first['resolution'], first['resolvedPage'], first['hashStatus']),
                         ('moved', 'wiki/new.md', 'matches'))
        self.assertEqual(second['hashStatus'], 'changed')
        self.assertEqual(third['hashStatus'], 'not-recorded')
        self.assertEqual(self.run_impact(page='wiki/old.md')['items'], [])

    def test_missing_and_source_seeds(self):
        self.pages['wiki/first.md']['meta']['test_dependencies'] = [dep('gone', 'lost', A), dep('missing')]
        by_id = self.run_impact(page_id='lost')
        self.assertEqual(by_id['seed']['status'], 'missing')
        self.assertEqual(by_id['items'][0]['via']['hashStatus'], 'unavailable')
        self.assertEqual(self.run_impact(page='wiki/missing.md')['items'][0]['page'], 'wiki/first.md')
        self.assertEqual(self.run_impact(source=SOURCE)['items'][0]['page'], 'wiki/third.md')
        gone = self.run_impact(page='wiki/gone.md')
        self.assertEqual(gone['seed']['status'], 'missing')
        self.assertEqual([x['page'] for x in gone['items']], ['wiki/first.md', 'wiki/second.md', 'wiki/third.md'])
        self.assertEqual(gone['items'][0]['via']['resolution'], 'missing')

    def test_removed_ids_keep_declared_paths_reachable(self):
        # Rolling back x-page-id on the seed and on an intermediate page.
        self.pages['wiki/old.md'] = page()
        del self.pages['wiki/new.md']
        self.pages['wiki/first.md']['meta'].pop('x-page-id')
        items = self.run_impact(page='wiki/old.md')['items']
        self.assertEqual([(x['page'], x['distance']) for x in items],
                         [('wiki/first.md', 1), ('wiki/second.md', 2), ('wiki/third.md', 3)])
        # A differently identified page at the old path is not the declared one.
        self.pages['wiki/old.md'] = page('replacement')
        self.assertEqual(self.run_impact(page='wiki/old.md')['items'], [])

    def test_refusals_name_the_declaring_page_and_irrelevant_duplicates_do_not_refuse(self):
        self.pages['wiki/d1.md'] = page('dup', [{'source': SOURCE}])
        self.pages['wiki/d2.md'] = page('dup')
        self.hashes.update({'wiki/d1.md': A, 'wiki/d2.md': A})
        self.assertEqual([x['page'] for x in self.run_impact(source=SOURCE)['items']], ['wiki/d1.md', 'wiki/third.md'])
        self.pages['wiki/third.md']['meta']['test_dependencies'] = [dep('d1')]
        with self.assertRaisesRegex(ValueError, r'wiki/third\.md: dependency wiki/d1\.md: ambiguous page ID'):
            self.run_impact(page='wiki/new.md')

    def test_cycles_limits_determinism(self):
        self.pages['wiki/new.md']['meta']['test_dependencies'] = [dep('third')]
        result = self.run_impact(page='wiki/new.md', depth=2, limit=1)
        self.assertEqual(len(result['items']), 1)
        self.assertTrue(result['limitTruncated'])
        self.assertTrue(result['depthTruncated'])
        all_items = self.run_impact(page='wiki/new.md')['items']
        self.assertNotIn('wiki/new.md', [item['page'] for item in all_items])
        self.pages = dict(reversed(list(self.pages.items())))
        self.assertEqual(all_items, self.run_impact(page='wiki/new.md')['items'])

    def test_invalid_inputs_and_ambiguous_ids(self):
        for args in ({}, {'page': 'wiki/new.md', 'source': SOURCE}, {'source': 'bad'},
                     {'page': '../bad'}, {'page': 'wiki/new.md', 'limit': True},
                     {'page': 'wiki/new.md', 'depth': 11}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.run_impact(**args)
        self.pages['wiki/old.md']['meta']['x-page-id'] = 'original'
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            self.run_impact(page_id='original')
        self.hashes['wiki/new.md'] = 'bad'
        with self.assertRaises(ValueError):
            self.run_impact(source=SOURCE)

    def test_bounds(self):
        with mock.patch.object(evidence_impact, 'MAX_PAGES', 1), self.assertRaisesRegex(ValueError, 'page limit'):
            self.run_impact(source=SOURCE)
        with mock.patch.object(evidence_impact, 'MAX_EDGES', 1), self.assertRaisesRegex(ValueError, 'dependency limit'):
            self.run_impact(source=SOURCE)


class ParserIntegrationTest(unittest.TestCase):
    def test_real_dependency_metadata_and_invalid_declaration(self):
        pages = {
            'wiki/a.md': {'meta': {'x-page-id': 'a'}},
            'wiki/b.md': {'meta': {'x-evidence-dependencies': [
                {'page': 'wiki/old.md', 'pageId': 'a', 'hash': A}]}},
            'wiki/c.md': {'meta': {'x-evidence-dependencies': [{'page': 'wiki/b.md'}]}},
        }
        hashes = {path: A for path in pages}
        output = evidence_impact.impact(pages, hashes, page_id='a')
        self.assertEqual([item['page'] for item in output['items']], ['wiki/b.md', 'wiki/c.md'])
        self.assertEqual(output['items'][0]['via']['resolution'], 'moved')
        pages['wiki/c.md']['meta']['x-evidence-dependencies'] = [{'page': '../bad'}]
        with self.assertRaisesRegex(ValueError, r'wiki/c\.md: invalid evidence dependencies'):
            evidence_impact.impact(pages, hashes, page_id='a')


if __name__ == '__main__':
    unittest.main()
