import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import review_pairs
import retrieval_reads


class ReviewPairsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name)
        (self.vault / 'wiki').mkdir()

    def page(self, name, text):
        path = self.vault / 'wiki' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def test_evidence_current_hash_and_semantic_pair(self):
        self.page('a.md', '---\ntype: concept\n---\n# Polaris\nShared cobalt turbine ~~obsolete~~ current.\n')
        self.page('b.md', '---\ntype: concept\n---\n# Polaris\nShared cobalt turbine current.\n')
        self.page('index.md', 'Shared cobalt turbine')
        self.page('.hidden.md', 'Shared cobalt turbine')
        pairs = review_pairs.pairs(self.vault)
        self.assertEqual(len(pairs), 1)
        for page in pairs[0]:
            ref = page['readRef']
            result = retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'], start=ref['start'], end=ref['end'], view='current')
            self.assertEqual(result['text'], page['text'])
            self.assertNotIn('obsolete', page['text'])
            self.assertEqual(page['metadata']['type'], 'concept')

    def test_links_outside_passage_and_ambiguity(self):
        self.page('a.md', '---\ntype: concept\n---\n' + 'x' * 3100 + '\n[Other](./sub/b.md)\n[[Twin]]\n')
        self.page('sub/b.md', '---\ntype: concept\n---\nunique quinoa\n')
        self.page('one/Twin.md', '---\ntype: concept\n---\nfirst\n')
        self.page('two/Twin.md', '---\ntype: concept\n---\nsecond\n')
        pairs = review_pairs.pairs(self.vault)
        left, right = next(pair for pair in pairs if [p['page'] for p in pair] == ['wiki/a.md', 'wiki/sub/b.md'])
        self.assertEqual(left['links'], {'wiki/sub/b.md'})
        self.assertNotIn('Other', left['text'])
        self.assertEqual(right['links'], set())

    def test_passage_links_only_complete_grounded_unique_body_links(self):
        self.page('a.md', '---\ntype: concept\nlinks: "[meta](./meta.md)"\n---\n'
                  'Unicode Ω [inside](./inside.md) and [[also|label]].\r\n'
                  '`[[code]]` [[Twin]]\r\n'
                  '[multi\r\nline](./multi.md)\r\n'
                  + 'x' * 3100 + '\n[[outside]]\n')
        for name in ('inside', 'also', 'code', 'multi', 'outside', 'meta'):
            self.page(name + '.md', '---\ntype: concept\n---\nunique ' + name + '\n')
        self.page('one/Twin.md', '---\ntype: concept\n---\nfirst\n')
        self.page('two/Twin.md', '---\ntype: concept\n---\nsecond\n')
        pair_list = review_pairs.pairs(self.vault)
        source = next(page for pair in pair_list for page in pair if page['page'] == 'wiki/a.md')
        self.assertEqual(source['passageLinks'], {'wiki/inside.md', 'wiki/also.md'})
        self.assertIn('wiki/outside.md', source['links'])
        self.assertNotIn('wiki/outside.md', source['passageLinks'])
        self.assertIn('wiki/meta.md', source['links'])
        self.assertNotIn('wiki/meta.md', source['passageLinks'])
        ref = source['readRef']
        read = retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'],
                                         start=ref['start'], end=ref['end'], view=ref['view'])
        self.assertEqual(read['text'], source['text'])

    def test_truncated_line_does_not_ground_link_even_if_link_is_visible(self):
        self.page('a.md', '---\ntype: concept\n---\n[[b]] ' + 'x' * 3100 + '\n')
        self.page('b.md', '---\ntype: concept\n---\nother\n')
        a, b = review_pairs.pairs(self.vault)[0]
        self.assertEqual(a['links'], {'wiki/b.md'})
        self.assertIn('[[b]]', a['text'])
        self.assertEqual(a['passageLinks'], set())
        self.assertEqual(b['passageLinks'], set())

    def test_shared_link_context_without_lexical_overlap_or_direct_link(self):
        self.page('a.md', '---\ntype: concept\n---\nquartz\n' + ' ' * 3100 + '\n[[topic]]\n')
        self.page('b.md', '---\ntype: concept\n---\nnebula\n' + ' ' * 3100 + '\n[[topic]]\n')
        self.page('topic.md', '---\ntype: concept\n---\n')
        pairs = review_pairs.pairs(self.vault)
        self.assertEqual(len(pairs), 1)
        left, right = pairs[0]
        self.assertEqual([left['page'], right['page']], ['wiki/a.md', 'wiki/b.md'])
        self.assertEqual(left['links'], {'wiki/topic.md'})
        self.assertEqual(right['links'], {'wiki/topic.md'})
        for page in (left, right):
            ref = page['readRef']
            result = retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'],
                                               start=ref['start'], end=ref['end'], view=ref['view'])
            self.assertEqual(result['text'], page['text'])
            self.assertLess(ref['start'], ref['end'])
        with patch.object(review_pairs, 'MAX_CONTEXT_POSTING', 1):
            self.assertEqual(review_pairs.pairs(self.vault), [])

    def test_explicit_successor_disjoint_passages_and_frontmatter_read(self):
        self.page('old.md', '---\ntype: concept\nstatus: deprecated\nsuperseded_by: wiki/new.md\n---\nRetire amber.\n')
        self.page('new.md', '---\ntype: concept\n---\nConsult blue.\n')
        result = review_pairs.pairs(self.vault)
        self.assertEqual(len(result), 1)
        new, old = result[0]
        self.assertEqual((new['page'], old['page']), ('wiki/new.md', 'wiki/old.md'))
        self.assertEqual(old['links'], set())
        self.assertEqual(old['text'].strip(), 'Retire amber.')
        self.assertIsNotNone(review_pairs.review_outdated.suggest(new, old))
        for page in (new, old):
            ref = page['readRef']
            read = retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'],
                                              start=ref['start'], end=ref['end'], view='current')
            self.assertEqual(read['text'], page['text'])
        ref = old['readRef']
        metadata = retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'],
                                             section='metadata', view='current')
        self.assertIn('status: deprecated', metadata['text'])
        self.assertIn('superseded_by: wiki/new.md', metadata['text'])

    def test_unsafe_or_missing_successor_does_not_create_edge(self):
        self.page('new.md', '---\ntype: concept\n---\nConsult blue.\n')
        for target in ('../../new.md', 'wiki/new.md#fragment', 'wiki/missing.md'):
            self.page('old.md', f'---\ntype: concept\nsuperseded_by: {target}\n---\nRetire amber.\n')
            self.assertEqual(review_pairs.pairs(self.vault), [])

    def test_empty_or_masked_passages_do_not_emit_evidence(self):
        self.page('a.md', '---\ntype: concept\n---\n[[empty]] [[masked]]\n')
        self.page('empty.md', '---\ntype: concept\n---\n')
        self.page('masked.md', '---\ntype: concept\n---\n~~obsolete~~\n')
        self.assertEqual(review_pairs.pairs(self.vault), [])

    def test_limits_and_changed_source_refuse(self):
        self.page('a.md', '---\ntype: concept\n---\nalpha\n')
        self.page('b.md', '---\ntype: concept\n---\nalpha\n')
        with patch.object(review_pairs, 'MAX_PAGES', 1):
            with self.assertRaisesRegex(ValueError, 'page limit'):
                review_pairs.pairs(self.vault)
        original = retrieval_reads.read_snapshot
        calls = 0
        def changed(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                self.page('a.md', 'changed\n')
            return original(*args, **kwargs)
        with patch.object(retrieval_reads, 'read_snapshot', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'changed'):
                review_pairs.pairs(self.vault)

    def test_link_work_and_unsafe_page_limits(self):
        self.page('a.md', '---\ntype: concept\n---\n' + '[' * 100)
        with patch.object(review_pairs, 'MAX_LINK_WORK', 100):
            with self.assertRaisesRegex(ValueError, 'link scan work'):
                review_pairs.pairs(self.vault)
        (self.vault / 'wiki' / 'a.md').unlink()
        self.page('target.md', '---\ntype: concept\n---\nshared cobalt\n')
        (self.vault / 'wiki' / 'alias.md').symlink_to(self.vault / 'wiki' / 'target.md')
        self.assertEqual(review_pairs.pairs(self.vault), [])

    def test_common_posting_skipped_and_output_bounded(self):
        for n in range(5):
            self.page(f'{n}.md', '---\ntype: concept\n---\ncommon cobalt\n')
        with patch.object(review_pairs, 'MAX_POSTING', 3):
            self.assertEqual(review_pairs.pairs(self.vault), [])
        with patch.object(review_pairs, 'MAX_PAIRS', 2):
            self.assertEqual(len(review_pairs.pairs(self.vault)), 2)


if __name__ == '__main__':
    unittest.main()
