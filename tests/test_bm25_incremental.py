"""Incremental indexing parity, integrity and publication regressions."""
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source

B = load_source('incremental_bm25', str(ROOT / 'scripts/bm25-index.py'))


class IncrementalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / 'wiki').mkdir()
        self.index = self.root / B.DEFAULT_INDEX
        self.full = self.root / '.vault-meta/retrieval/full.json'

    def compare(self):
        self.assertEqual(B.update(self.root), B.build(self.root, self.full))
        for historical in (False, True):
            a = B.load_index(self.index, historical=historical)
            b = B.load_index(self.full, historical=historical)
            for key in ('terms', 'aliasTerms'):
                a[key] = dict(a[key]); b[key] = dict(b[key])
            for key in ('history', 'contentDigest'):
                a.pop(key, None); b.pop(key, None)
            self.assertEqual(a, b)
            for query in ('apple', 'hidden', 'foo', '2025', 'banana apple'):
                self.assertEqual(B.query(a, query), B.query(b, query))

    def test_randomized_parity_and_reuse(self):
        rng = random.Random(145)
        for step in range(45):
            pages = list((self.root / 'wiki').glob('*.md'))
            action = rng.choice(('add', 'edit', 'delete', 'rename')) if pages else 'add'
            page = rng.choice(pages) if pages else None
            if action == 'add':
                page = self.root / 'wiki' / f'p{step}.md'
            if action in ('add', 'edit'):
                page.write_text(rng.choice(['# Apple\nfooBar banana', '# Hidden\n~~hidden apple~~\ncurrent', '',
                                            '## 2025-01-01\n~~old banana~~\nnew apple']), encoding='utf-8')
            elif action == 'delete':
                page.unlink()
            else:
                page.rename(self.root / 'wiki' / f'renamed{step}.md')
            self.compare()
        with mock.patch.object(B, 'split_tokens', wraps=B.split_tokens) as tokenize:
            B.update(self.root)
            tokenize.assert_not_called()

    def test_corrupt_and_legacy_fallback(self):
        (self.root / 'wiki/a.md').write_text('# Apple\nbanana')
        B.build(self.root)
        for corruption in ('legacy', 'digest', 'history'):
            with self.subTest(corruption=corruption):
                data = json.loads(self.index.read_text())
                if corruption == 'history':
                    side = self.index.with_name(B.bm25_history.sidecar_name(self.index.name, data['history']['slot']))
                    side.write_bytes(b'broken')
                else:
                    if corruption == 'legacy':
                        data.pop('contentDigest')
                    else:
                        data['lengths']['wiki/a.md'] += 1
                    self.index.write_bytes(B.bm25_history.encode_primary(data, data['history']))
                with mock.patch.object(B, 'build', wraps=B.build) as build:
                    B.update(self.root)
                    build.assert_called_once()
                self.compare()

    def test_fallback_refuses_concurrent_replacement(self):
        page = self.root / 'wiki/a.md'
        page.write_text('# Original')
        B.build(self.root)
        replacement = self.index.with_name('replacement.json')
        replacement.write_bytes(self.index.read_bytes())
        real_read = B._reusable_index
        def replace_then_fail(*args):
            os.replace(replacement, self.index)
            return real_read(*args)
        with mock.patch.object(B, '_reusable_index', side_effect=replace_then_fail):
            with self.assertRaisesRegex(ValueError, 'concurrent update'):
                B.update(self.root)
        self.assertTrue(B.query(B.load_index(self.index), 'original'))

    def test_non_object_history_falls_back(self):
        (self.root / 'wiki/a.md').write_text('# Apple')
        B.build(self.root)
        data = json.loads(self.index.read_bytes())
        side = self.index.with_name(B.bm25_history.sidecar_name(self.index.name, data['history']['slot']))
        payload = b'[]\n'
        side.write_bytes(payload)
        data['history'] = B.bm25_history.pointer(data['history']['slot'], payload)
        data['contentDigest'] = B._content_digest(data)
        self.index.write_bytes(B.bm25_history.encode_primary(data, data['history']))
        with mock.patch.object(B, 'build', wraps=B.build) as build:
            B.update(self.root)
            build.assert_called_once()
        self.compare()

    def test_interrupted_publication_keeps_both_old_views(self):
        page = self.root / 'wiki/a.md'
        page.write_text('# Apple\n~~hidden~~')
        B.build(self.root)
        old = self.index.read_bytes()
        pointer = json.loads(old)['history']
        side = self.index.with_name(B.bm25_history.sidecar_name(self.index.name, pointer['slot']))
        old_side = side.read_bytes()
        page.write_text('# Banana\n~~different~~')
        real_replace = os.replace
        def fail_primary(src, dst, *args, **kwargs):
            if dst == self.index.name:
                raise OSError('interrupted')
            return real_replace(src, dst, *args, **kwargs)
        with mock.patch.object(os, 'replace', side_effect=fail_primary):
            with self.assertRaisesRegex(OSError, 'interrupted'):
                B.update(self.root)
        self.assertEqual(self.index.read_bytes(), old)
        self.assertEqual(side.read_bytes(), old_side)
        self.assertTrue(B.query(B.load_index(self.index), 'apple'))
        self.assertTrue(B.query(B.load_index(self.index, historical=True), 'hidden'))
        self.compare()


if __name__ == '__main__':
    unittest.main()
