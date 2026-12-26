"""Standalone tests for the pure consolidation candidate heuristics."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from maintenance_consolidation import findings, mask_examples


def page(body):
    return {'text': '---\ntype: note\n---\n' + body, 'body': body,
            'meta': {'type': 'note'}, 'links': [], 'missing': 0}


class ConsolidationTests(unittest.TestCase):
    def test_normal_reference_and_false_positives(self):
        body = '# Reference\n## Overview\nCurrent text.\n## History\nOne prior fact.\n## Examples\n2025-01-01 was a date.\n'
        self.assertEqual(list(findings({'wiki/reference.md': page(body)})), [])
        body = '## Update 2025-01-01\na\n## Update 2025-01-01\nb\n## Update 2025-99-99\nc\n'
        self.assertEqual(list(findings({'wiki/dates.md': page(body)})), [])
        body = '## 2025-01-01 release\na\n## 2025-02-01 release\nb\n## 2025-03-01 release\nc\n'
        self.assertEqual(list(findings({'wiki/releases.md': page(body)})), [])

    def test_heading_closing_hashes_and_long_whitespace(self):
        def codes(body):
            return [item['code'] for item in findings({'wiki/a.md': page(body)})]

        self.assertNotIn('repeated-headings', codes('## C\n## C#\n## C\n'))
        self.assertIn('repeated-headings', codes('## C\n## C ###\n## C\n'))
        self.assertIn('repeated-headings', codes('## C\n## C' + ' ' * 100000 + '###\n## C\n'))
        self.assertNotIn('repeated-headings', codes('## C\n## C#' + ' ' * 100000 + '\n## C\n'))

    def test_code_does_not_count(self):
        body = ('```md\n' + ('## Update 2025-01-01\n' * 10000) + '```\n'
                + '    ## Update 2025-02-01\n    ## Update 2025-03-01\n')
        self.assertEqual(list(findings({'wiki/code.md': page(body)})), [])
        self.assertEqual(list(findings({'wiki/unclosed.md': page('~~~\n' + body)})), [])

    def test_nested_fences_and_surrounding_prose(self):
        example = '> x' + 'x' * 35000 + '\n'
        body = '# Reference\n> [!example]\n> ```md\n' + example + '> ```\nEnd.\n'
        self.assertEqual(list(findings({'wiki/callout.md': page(body)})), [])
        nested = ('> > ~~~~md\n> > ' + 'x' * 35000 + '\n> > ~~~~\n'
                  '- item\n  - ```md\n    ' + 'x' * 35000 + '\n    ```\n')
        self.assertEqual(list(findings({'wiki/nested.md': page(nested)})), [])
        # An unclosed fence in a blockquote ends with its container, not the page.
        body = '> ```\n> example\n\n' + 'prose ' * 6000 + '\n'
        self.assertIn('long-page', [r['code'] for r in findings({'wiki/a.md': page(body)})])

    def test_mask_comments_and_nested_code_preserves_coordinates(self):
        comment = '<!--\r\n## Update 2025-01-01\r\n## Update 2025-02-01\r\n## Update 2025-03-01\r\n' + 'x' * 35000 + '\r\n-->'
        body = ('# Ref\r\n' + comment + '\r\n> > ~~~~md\r\n> > [[wiki/example]] <!--\r\n'
                '> > ~~~~\r\nAfter [[wiki/real]]\r\n')
        masked = mask_examples(body)
        self.assertEqual(len(masked), len(body))
        self.assertEqual([i for i, c in enumerate(masked) if c in '\r\n'],
                         [i for i, c in enumerate(body) if c in '\r\n'])
        self.assertNotIn('[[wiki/example]]', masked)
        self.assertEqual(masked.index('After [[wiki/real]]'), body.index('After [[wiki/real]]'))
        self.assertEqual(list(findings({'wiki/ref.md': page(body)})), [])
        indented = '    [[wiki/example]]\n\nAfter [[wiki/real]]\n'
        self.assertNotIn('[[wiki/example]]', mask_examples(indented))
        self.assertIn('[[wiki/real]]', mask_examples(indented))

    def test_mask_inline_and_unclosed_comments(self):
        body = 'Before <!-- ' + 'x' * 35000 + ' --> after\n'
        self.assertEqual(list(findings({'wiki/ref.md': page(body)})), [])
        self.assertTrue(mask_examples(body).endswith(' after\n'))
        self.assertEqual(mask_examples('before <!-- hidden\n## Update 2025-01-01'),
                         'before            \n                    ')
        body = '<!-- ignored -->\n' + 'visible ' * 4000
        self.assertIn('long-page', [r['code'] for r in findings({'wiki/ref.md': page(body)})])

    def test_inline_examples_do_not_swallow_live_content(self):
        updates = ''.join('## Update 2025-0%d-01\nCurrent.\n' % n for n in range(1, 4))
        body = ('Use `<!--` and `` `<!-- [[wiki/fake]]` ``.\n\n'
                + updates + 'See [[wiki/real]].\n')
        masked = mask_examples(body)
        self.assertEqual(len(masked), len(body))
        self.assertNotIn('<!--', masked)
        self.assertNotIn('[[wiki/fake]]', masked)
        self.assertEqual(masked.index('[[wiki/real]]'), body.index('[[wiki/real]]'))
        self.assertIn('dated-updates', [r['code'] for r in findings({'wiki/a.md': page(body)})])

    def test_inline_code_comments_escapes_and_unclosed_delimiters(self):
        examples = [
            ('Use ``a ` <!-- b`` then [[wiki/real]].', '[[wiki/real]]'),
            ('Use `one\nstill <!-- [[wiki/fake]]\ntwo` then [[wiki/real]].', '[[wiki/real]]'),
            ('<!-- comment with ` ticks `` --> [[wiki/real]]', '[[wiki/real]]'),
            ('Unmatched ` tick, <!-- hidden --> [[wiki/real]]', '[[wiki/real]]'),
            (r'Escaped \<!-- literal [[wiki/real]]', '[[wiki/real]]'),
        ]
        for body, live in examples:
            with self.subTest(body=body):
                masked = mask_examples(body)
                self.assertEqual(len(masked), len(body))
                self.assertEqual(masked.index(live), body.index(live))
                self.assertNotIn('<!--', masked)
        self.assertNotIn('[[wiki/hidden]]', mask_examples('a <!-- unclosed ` [[wiki/hidden]]'))
        self.assertIn('[[wiki/real]]', mask_examples('unmatched ` here\n\n[[wiki/real]]'))
        self.assertNotIn('[[wiki/hidden]]', mask_examples(r'\\<!-- [[wiki/hidden]]'))
        self.assertNotIn('[[wiki/fake]]', mask_examples(r'\` literal `[[wiki/fake]]`'))

    def test_escaped_first_tick_in_opening_run(self):
        updates = ''.join('## Update 2025-0%d-01\nCurrent.\n' % n for n in range(1, 4))
        examples = [
            r'\``<!-- [[wiki/fake]]`',
            r'\\\``<!-- [[wiki/fake]]`',
            r'\```<!-- [[wiki/fake]]``',
            r'\\``<!-- [[wiki/fake]]``',
            r'\``<!-- [[wiki/fake]]\`',
        ]
        for example in examples:
            body = example + '\n\n' + updates + '[[wiki/real]]\n'
            with self.subTest(example=example):
                masked = mask_examples(body)
                self.assertEqual(len(masked), len(body))
                self.assertNotIn('<!--', masked)
                self.assertNotIn('[[wiki/fake]]', masked)
                self.assertEqual(masked.index('[[wiki/real]]'), body.index('[[wiki/real]]'))
                self.assertIn('dated-updates', [r['code'] for r in findings({'wiki/a.md': page(body)})])
        # Unmatched opening runs must not turn a suffix into a code span unless
        # the first tick was escaped; the following comment is therefore real.
        for prefix, ticks in ((r'\``', '```'), (r'\\``', '`')):
            body = prefix + '<!-- hidden' + ticks + ' [[wiki/hidden]]'
            self.assertNotIn('[[wiki/hidden]]', mask_examples(body))
        body = r'\``unmatched' + '\n\n[[wiki/real]]'
        self.assertIn('[[wiki/real]]', mask_examples(body))

    def test_long_page_exact_threshold_and_normalized_line_endings(self):
        def is_long(body):
            return 'long-page' in [item['code'] for item in findings({'wiki/a.md': page(body)})]

        self.assertFalse(is_long('x' * 29999))
        self.assertTrue(is_long('x' * 30000))
        for ending in ('\n', '\r\n', '\r'):
            with self.subTest(ending=repr(ending)):
                self.assertFalse(is_long('x' * 29998 + ending))
                self.assertTrue(is_long('x' * 29998 + ending * 2))
                self.assertTrue(is_long('x' * 29999 + ending))
                self.assertFalse(is_long('<!-- hidden -->' + ending + 'x' * 29999))
                self.assertFalse(is_long('```' + ending + 'code' + ending + '```' + ending + 'x' * 29999))
                self.assertTrue(is_long('<!-- hidden -->' + ending + ending + 'x' * 29999))

    def test_signals_and_contract_are_deterministic_and_pure(self):
        updates = ''.join('## Update 2025-0%d-01\n%s\n' % (n, 'past\n' * 4) for n in range(1, 4))
        pages = {'wiki/z.md': page(updates), 'wiki/a.md': page(('long prose ' * 3000) + '\n' + '## Same\nx\n' * 3)}
        original = copy.deepcopy(pages)
        result = list(findings(pages))
        self.assertEqual(pages, original)
        self.assertEqual([(r['page'], r['code']) for r in result], [
            ('wiki/a.md', 'long-page'), ('wiki/a.md', 'repeated-headings'),
            ('wiki/z.md', 'dated-updates'), ('wiki/z.md', 'historical-density')])
        for finding in result:
            self.assertEqual(set(finding), {'page', 'type', 'severity', 'code', 'message'})
            self.assertEqual(finding['type'], 'consolidation')
            self.assertIn(finding['severity'], {'info', 'warning'})
            self.assertLess(len(finding['message']), 200)
            self.assertNotIn('past', finding['message'])
        self.assertEqual(result, list(findings(pages)))

    def test_historical_scope_ends_at_peer_heading(self):
        body = ('## History\nold\n## Prior\nold\n## Archive\nold\n'
                '## Current\n' + 'current\n' * 20)
        self.assertNotIn('historical-density', [r['code'] for r in findings({'wiki/a.md': page(body)})])


if __name__ == '__main__':
    unittest.main()
