"""Pure outdated-pair advisory tests, using synthetic passages only."""
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import review_outdated


def page(path, *, metadata=None, links=(), text='Synthetic passage.'):
    return {'page': path, 'text': text, 'metadata': metadata or {}, 'links': set(links),
            'readRef': {'page': path, 'view': 'current'}}


class OutdatedTest(unittest.TestCase):
    def test_successor_public_api(self):
        source = page('wiki/sub/old.md')
        for declaration, expected in (
                ('../new.md', 'wiki/new.md'), ('/wiki/new.md', 'wiki/new.md'),
                ('/new.md', 'wiki/new.md'), ('wiki/new.md', 'wiki/new.md'),
                ('new.md', 'wiki/sub/new.md'), ('/future.MD', 'wiki/future.MD')):
            with self.subTest(declaration=declaration):
                source['metadata']['superseded_by'] = declaration
                self.assertEqual(review_outdated.successor(source), expected)
        for declaration in (None, '', [], '../../new.md', '//host/new.md',
                            '/.hidden/new.md', '/new.md#fragment', '/new%2emd',
                            '/new', '/index.md', '/new\\x.md', '/new\n.md'):
            with self.subTest(declaration=declaration):
                source['metadata']['superseded_by'] = declaration
                self.assertIsNone(review_outdated.successor(source))
        self.assertIsNone(review_outdated.successor(page('wiki/old.md')))

    def test_explicit_successor_is_symmetric(self):
        for declaration in ('/new.md', 'wiki/new.md', 'new.md'):
            with self.subTest(declaration=declaration):
                old = page('wiki/old.md', metadata={'superseded_by': declaration})
                new = page('wiki/new.md')
                self.assertEqual(review_outdated.suggest(old, new),
                                 'A page declares the other as its successor; review the passages.')
                self.assertEqual(review_outdated.suggest(old, new), review_outdated.suggest(new, old))

    def test_relative_target_and_mismatches(self):
        target = page('wiki/new.md')
        old = page('wiki/sub/old.md', metadata={'superseded_by': '../new.md'})
        self.assertIsNotNone(review_outdated.suggest(old, target))
        for value in ('new.md', '../../new.md', 'https://example.test/new.md', '//new.md',
                      '/new.md#section', '/new%2emd', '/.hidden/../new.md', ['../new.md'], None):
            with self.subTest(value=value):
                old['metadata']['superseded_by'] = value
                self.assertIsNone(review_outdated.suggest(old, target))

    def test_deprecated_requires_outgoing_link(self):
        old = page('wiki/old.md', metadata={'status': 'deprecated'}, links={'wiki/new.md'})
        new = page('wiki/new.md')
        reason = 'A deprecated page links to the other page; review the passages.'
        self.assertEqual(review_outdated.suggest(old, new), reason)
        self.assertEqual(review_outdated.suggest(new, old), reason)
        old['links'].clear()
        new['links'].add('wiki/old.md')
        self.assertIsNone(review_outdated.suggest(old, new))
        old['metadata']['status'] = 'stable'
        old['links'].add('wiki/new.md')
        self.assertIsNone(review_outdated.suggest(old, new))

    def test_dates_text_and_unrelated_deprecation_do_not_suggest(self):
        old = page('wiki/old.md', metadata={'status': 'deprecated', 'last_updated': '2001-01-01'},
                   text='This obsolete passage was superseded.')
        new = page('wiki/new.md', metadata={'last_updated': '2025-01-01'}, text=old['text'])
        self.assertIsNone(review_outdated.suggest(old, new))
        old['metadata']['status'] = 'stable'
        self.assertIsNone(review_outdated.suggest(old, new))

    def test_declaration_takes_precedence(self):
        old = page('wiki/old.md', metadata={'status': 'deprecated', 'superseded_by': '/new.md'},
                   links={'wiki/new.md'})
        self.assertIn('declares', review_outdated.suggest(old, page('wiki/new.md')))


if __name__ == '__main__':
    unittest.main()
