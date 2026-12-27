"""Unit tests for conservative duplicate passage suggestions."""
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import review_duplicate


def passage(text, page='wiki/a.md'):
    return {'page': page, 'text': text, 'readRef': {'page': page, 'view': 'current'},
            'metadata': {}, 'links': set()}


class DuplicateTest(unittest.TestCase):
    text = 'The archival team reviews project records and updates the evidence catalog every Friday before publication.'

    def compare(self, a, b):
        return review_duplicate.suggest(passage(a), passage(b, 'wiki/b.md'))

    def test_exact_and_article_variations_are_symmetric(self):
        other = self.text.replace('The archival', 'Archival').replace('the evidence', 'an evidence')
        reason = self.compare(self.text, other)
        self.assertIsInstance(reason, str)
        self.assertEqual(reason, self.compare(other, self.text))
        self.assertEqual(reason, self.compare(self.text, self.text))

    def test_abstains_on_conflict_and_qualifiers(self):
        for a, b in [
            (self.text + ' Version 12.', self.text + ' Version 13.'),
            (self.text + ' Version -12.', self.text + ' Version 12.'),
            (self.text, self.text.replace('reviews', 'does not review')),
            (self.text + " It isn't ready.", self.text + " It is ready."),
            (self.text, self.text.replace('every Friday', 'only Friday')),
            (self.text, self.text.replace('Friday', 'Monday')),
        ]:
            with self.subTest(a=a, b=b):
                self.assertIsNone(self.compare(a, b))

    def test_abstains_on_boilerplate_short_irrelevant_and_examples(self):
        for text in ('All rights reserved. This privacy policy describes terms and conditions for every visitor to the website.',
                     'lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor incididunt',
                     'short repeated words',
                     ' '.join(['repeated'] * 20),
                     self.text + ' `example`', self.text + ' <!-- example -->',
                     self.text + ' = 4', 'x' * 4001):
            with self.subTest(text=text):
                self.assertIsNone(self.compare(text, text))
        self.assertIsNone(self.compare(self.text, 'Gardens need sunlight and water throughout summer while gardeners maintain the soil carefully.'))
        self.assertIsNone(review_duplicate.suggest(passage(self.text), passage(self.text)))

    def test_no_mutation(self):
        left, right = passage(self.text), passage(self.text, 'wiki/b.md')
        before = (repr(left), repr(right))
        review_duplicate.suggest(left, right)
        self.assertEqual(before, (repr(left), repr(right)))


if __name__ == '__main__':
    unittest.main()
