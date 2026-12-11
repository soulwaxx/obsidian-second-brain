"""Defensive middleware regressions; all fixtures are disposable."""
import sys
import tempfile
import unittest
from pathlib import Path

MW = Path(__file__).resolve().parents[1] / 'skills/wiki/scripts/okf_mw'
sys.path.insert(0, str(MW))
import guard
import lint
import sync
import validate


class DefensiveMiddleware(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wiki = self.root / 'wiki'
        self.wiki.mkdir()

    def test_guard_checks_all_components_and_new_names(self):
        for path in ('wiki/s/INDEX.md/x.md', 'wiki/LOG.md/a.md',
                     'wiki/.hidden/a.md', 'wiki/.hidden.md',
                     'wiki/cafe\u0301.md', 'wiki/bad\x01.md', 'wiki/bad\x00.md'):
            with self.subTest(path=path):
                self.assertFalse(guard.check_write(str(self.root), path)[0])
        self.assertFalse(guard.check_agent_write(str(self.root), 'outside\x00.md')[0])
        self.assertTrue(guard.check_write(str(self.root), 'wiki/café.md')[0])
        old = self.wiki / 'cafe\u0301.md'
        old.write_text('old')
        self.assertTrue(guard.check_write(str(self.root), 'wiki/cafe\u0301.md')[0])

    def test_shared_parser_rejects_duplicates_and_document_end(self):
        for content in ('---\ntype: one\ntype: two\n---\n',
                        '---\ntype: one\nnested: {x: 1, x: 2}\n---\n',
                        '---\ntype: one\n...\n',
                        '---\ntype: one\n...\n---\n'):
            with self.subTest(content=content):
                page = self.wiki / 'page.md'
                page.write_text(content)
                self.assertFalse(validate.validate_file(str(page))['valid'])
                self.assertEqual(sync.parse_frontmatter(content), (None, None))
                self.assertFalse(lint._parse_frontmatter(content).fields)
        with self.assertRaises(OSError):
            sync.root_frontmatter(b'---\ntype: note\n...\n')
        valid = '\ufeff---  \r\ntype: note\r\ntitle: Fine\r\naliases: ["A, B"]\r\n---  \r\n'
        self.assertEqual(sync.parse_frontmatter(valid), ('Fine', None))
        self.assertEqual(lint._parse_frontmatter(valid).aliases, ('A, B',))
        self.assertEqual(sync.root_frontmatter(valid.encode()), valid)

    def test_links_normalize_paths_and_attachment_and_nested_fragments(self):
        (self.wiki / 'cafe\u0301.md').write_text('---\ntype: note\n---\n# Parent\n## Child: One\n')
        (self.wiki / 'file.pdf').write_bytes(b'%PDF')
        (self.wiki / 'source.md').write_text('---\ntype: note\n---\n[[café#Parent#Child: One]]\n[[file.pdf#page=2]]\n[[café#Wrong#Child: One]]\n')
        self.assertEqual(lint.BundlePaths(['cafe\u0301.md']).resolve('café.md', False, 'source.md', False)[0], 'edge')
        report = lint.lint_vault(self.root)
        dead = report['dead_links']
        self.assertEqual(len(dead), 1, dead)
        self.assertIn('Wrong', dead[0]['target'])

    def test_sync_refuses_reserved_case_alias(self):
        (self.wiki / 'Index.md').write_text('user data')
        fd = sync._open_directory_at(str(self.wiki), '')
        try:
            result = sync._sync_directory_pinned(str(self.wiki), '', False, fd)
        finally:
            import os
            os.close(fd)
        self.assertEqual(result[0], 'ERROR')
        self.assertIn('spelling collision', result[2])
        self.assertEqual((self.wiki / 'Index.md').read_text(), 'user data')

if __name__ == '__main__':
    unittest.main()
