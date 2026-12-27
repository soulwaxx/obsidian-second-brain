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
import retrieval_reads
import review_compare
import review_pairs

# One rewritten duplicate, one conflict spread over several sentences, two unrelated pages.
MIXED = {
    'crane-service': 'The harbour crane needs its hydraulic oil replaced every spring. Technicians drain the '
                     'reservoir, swap the filter and record the pressure in the logbook.',
    'crane-upkeep': 'Each spring, replace the hydraulic oil of the crane. Drain the reservoir and fit a new '
                    'filter; pressure readings go into the harbour logbook.',
    'refunds-desk': 'Museum tickets can be refunded within fourteen days. Visitors ask for the money at the '
                    'front desk. Group bookings follow the same window.',
    'refunds-mail': 'A refund for museum tickets is limited to three days. Requests go by email only. Group '
                    'bookings are never refunded.',
    'bread': 'Sourdough starter thrives on rye flour and lukewarm water.',
    'stars': 'Telescope mirrors require careful alignment before observing nebulae.',
}
EXPECTED = {('crane-service', 'crane-upkeep'), ('refunds-desk', 'refunds-mail')}


class CompareTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / 'vault'
        (self.vault / 'wiki').mkdir(parents=True)

    def page(self, name, body, metadata=''):
        path = self.vault / 'wiki' / (name + '.md')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('---\ntype: note\n' + metadata + '---\n' + body + '\n', encoding='utf-8')

    def pages(self, bodies):
        for name, body in bodies.items():
            self.page(name, body)

    def names(self):
        return {tuple(page['page'][5:-3] for page in pair) for pair in review_compare.pairs(self.vault)}


class NearestPageTests(CompareTestCase):
    def test_rewritten_and_conflicting_pairs_appear_and_unrelated_pages_abstain(self):
        self.pages(MIXED)
        self.assertEqual(self.names(), EXPECTED)

    def test_each_page_chooses_two_and_ties_break_by_path(self):
        for number in range(8):
            self.page(f'p{number}', 'Cobalt turbine maintenance schedule.')
        # p0 chooses p1 and p2; every other page chooses the two lowest other paths.
        expected = {('p1', 'p2')} | {(low, f'p{n}') for low in ('p0', 'p1') for n in range(1, 8) if low < f'p{n}'}
        self.assertEqual(self.names(), expected)

    def test_one_shared_word_or_shared_dates_are_not_overlap(self):
        self.pages({'a': 'Orchard review on 2026-03-04, 12 items.', 'b': 'Turbine review on 2026-03-04, 12 items.'})
        self.assertEqual(self.names(), set())
        self.page('a', 'Orchard grafting.')
        self.page('b', 'Orchard turbine.')
        self.assertEqual(self.names(), set())
        self.page('b', 'Orchards grafted.')
        self.assertEqual(self.names(), {('a', 'b')})

    def test_code_comments_struck_text_frontmatter_and_function_words_do_not_count(self):
        hidden = ('```\ncobalt turbine maintenance\n```\n<!-- cobalt turbine maintenance -->\n'
                  '`cobalt turbine maintenance`\n~~cobalt turbine maintenance~~\nThis is what we have and they will.\n')
        for name, word in (('a', 'Orchids.'), ('b', 'Railways.')):
            self.page(name, word + '\n' + hidden, 'title: cobalt turbine maintenance\n')
        self.assertEqual(self.names(), set())
        self.page('a', 'Cobalt turbine.\n' + hidden)
        self.page('b', 'Cobalt turbine.\n' + hidden)
        self.assertEqual(self.names(), {('a', 'b')})

    def test_text_past_the_passage_window_counts_and_is_inside_the_reference(self):
        for name, filler in (('a', 'alpha '), ('b', 'omega ')):
            self.page(name, filler * 600 + '\n\nCobalt turbine bearings.')
        (pair,) = review_compare.pairs(self.vault)
        for page in pair:
            ref = page['readRef']
            self.assertGreater(ref['end'] - ref['start'], review_pairs.MAX_PASSAGE)
            read = retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'],
                                             start=ref['start'], end=ref['end'], view=ref['view'])
            self.assertEqual(read['text'], page['text'])
            self.assertIn('Cobalt turbine bearings.', read['text'])

    def test_bounds_cap_the_work_and_refuse_large_vaults(self):
        self.pages({name: 'Cobalt turbine maintenance.' for name in ('a', 'b', 'c')})
        self.assertEqual(len(self.names()), 3)
        for name, value in (('MAX_POSTING', 2), ('MAX_TERMS', 1)):
            with self.subTest(name=name), patch.object(review_compare, name, value):
                self.assertEqual(self.names(), set())
        with patch.object(review_pairs, 'MAX_PAGES', 2):
            with self.assertRaisesRegex(ValueError, 'page limit'):
                review_compare.pairs(self.vault)

    def test_change_during_scan_is_refused(self):
        original = retrieval_reads.read_snapshot
        for target, message in (('a', 'changed during review scan'), ('new', 'changed')):
            with self.subTest(target=target):
                self.pages({'a': 'Cobalt turbine.', 'b': 'Cobalt turbine.'})
                calls = 0

                def changing(*args, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 3:  # the first verification read
                        self.page(target, 'Edited meanwhile.')
                    return original(*args, **kwargs)

                with patch.object(retrieval_reads, 'read_snapshot', side_effect=changing):
                    with self.assertRaisesRegex(ValueError, message):
                        review_compare.pairs(self.vault)


class CompareCliTests(CompareTestCase):
    def setUp(self):
        super().setUp()
        self.pages(MIXED)
        self.page('old/crane', 'Harbour crane oil was once checked in winter.')
        self.env = dict(os.environ, HOME=self.temp.name, PYTHONDONTWRITEBYTECODE='1',
                        OBSIDIAN_AGENT_CONFIG=str(Path(self.temp.name) / 'missing.json'))
        self.env.pop('OBSIDIAN_VAULT_PATH', None)

    def cli(self, *args, **env):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'review', *args,
                               '--vault', str(self.vault), '--json'], env=dict(self.env, **env), text=True,
                              capture_output=True)

    def ok(self, *args):
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout)

    @staticmethod
    def listed(output):
        return [tuple(ref['page'][5:-3] for ref in c['evidence']) for c in output['candidates']]

    def test_listed_only_on_request_with_the_usual_candidate_shape(self):
        for args in ((), ('--limit', '100'), ('--page', 'wiki/crane-service.md')):
            with self.subTest(args=args):
                self.assertNotIn('compare', {c['kind'] for c in self.ok('scan', *args)['candidates']})
        default = self.cli('scan').stdout
        output = self.ok('scan', '--kind', 'compare')
        self.assertEqual({c['kind'] for c in output['candidates']}, {'compare'})
        self.assertLessEqual(EXPECTED, set(self.listed(output)))
        self.assertEqual((output['total'], output['truncated'], output['pairLimitReached']),
                         (len(output['candidates']), False, False))
        for candidate in output['candidates']:
            self.assertEqual(set(candidate), {'kind', 'reason', 'evidence', 'id', 'evidenceHash'})
            self.assertEqual(candidate['reason'],
                             'These pages are close in wording; compare them for repeated or conflicting content.')
            for ref in candidate['evidence']:
                retrieval_reads.read_page(self.vault, ref['page'], ref['expectedHash'],
                                          start=ref['start'], end=ref['end'], view=ref['view'])
        self.assertEqual(self.cli('scan').stdout, default)
        self.assertEqual(self.cli('scan', '--kind', 'compare', PYTHONHASHSEED='1').stdout,
                         self.cli('scan', '--kind', 'compare', PYTHONHASHSEED='2').stdout)
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_limit_page_and_prefix_rank_by_similarity(self):
        full = self.ok('scan', '--kind', 'compare')
        similarity = {}
        review_compare.pairs(self.vault, stats=similarity)
        scores = [similarity['usefulness'][tuple(f'wiki/{n}.md' for n in row)] for row in self.listed(full)]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertGreater(len(set(scores)), 1)
        cut = self.ok('scan', '--kind', 'compare', '--limit', '2')
        self.assertEqual(cut['candidates'], full['candidates'][:2])
        self.assertEqual((cut['total'], cut['truncated']), (len(scores), True))
        for option, value, keep in (('--page', 'wiki/refunds-mail.md', lambda row: 'refunds-mail' in row),
                                    ('--prefix', 'wiki/old', lambda row: 'old/crane' in row)):
            with self.subTest(option=option):
                expected = [row for row in self.listed(full) if keep(row)]
                self.assertTrue(expected)
                output = self.ok('scan', '--kind', 'compare', option, value)
                self.assertEqual(self.listed(output), expected)
                self.assertEqual((output['total'], output['truncated']), (len(expected), False))

    def test_classifications_bind_to_current_compare_evidence(self):
        candidate = self.ok('scan', '--kind', 'compare', '--limit', '1')['candidates'][0]
        labels = Path(self.temp.name) / 'labels.json'
        labels.write_text(json.dumps([{'id': candidate['id'], 'evidenceHash': candidate['evidenceHash'],
                                       'label': 'relevant'}]), encoding='utf-8')
        args = ('scan', '--kind', 'compare', '--limit', '1', '--classifications', str(labels))
        self.assertEqual(self.ok(*args)['candidates'][0]['classification'], 'relevant')
        name = candidate['evidence'][0]['page'][5:-3]
        self.page(name, MIXED[name] + ' Revised.')
        result = self.cli(*args)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('stale', result.stdout)

    def test_inbox_refuses_compare_and_never_stores_it(self):
        for args in ((), ('--limit', '1')):
            with self.subTest(args=args):
                result = self.cli('inbox', 'scan', '--kind', 'compare', *args)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn('not supported by the review inbox', json.loads(result.stdout)['error'])
        self.assertFalse((self.vault / '.vault-meta').exists())
        self.ok('inbox', 'scan')
        self.assertNotIn('compare', {item['candidate']['kind'] for item in self.ok('inbox', 'list')['items']})


if __name__ == '__main__':
    unittest.main()
