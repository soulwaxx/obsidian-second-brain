import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import wiki_review


class ReviewIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name)
        self.pages = [dict(page=f'wiki/{name}.md', text=name, readRef=dict(page=f'wiki/{name}.md'), metadata={}, links=set()) for name in ('a', 'b')]
        self.modules = {
            'review_pairs': types.SimpleNamespace(pairs=lambda vault: [(self.pages[1], self.pages[0])]),
            'review_inbox': types.SimpleNamespace(identify=lambda c: {**c, 'id': c['kind'], 'evidenceHash': 'hash'}, run=lambda vault, args, candidates, *, check_layout: {'candidates': candidates()} if check_layout() else None),
            'review_classify': types.SimpleNamespace(MAX_BYTES=256, classify=lambda candidates, labels: [{**c, 'classification': labels} for c in candidates]),
            'review_duplicate': types.SimpleNamespace(suggest=lambda a, b: 'Possible overlap'),
            'review_contradiction': types.SimpleNamespace(suggest=lambda a, b: None),
            'review_outdated': types.SimpleNamespace(suggest=lambda a, b: None),
            'review_relationship': types.SimpleNamespace(suggest=lambda a, b: None),
            'review_verify': types.SimpleNamespace(run=lambda vault, args: {'operation': 'verify', 'args': args}),
        }
        self.patcher = patch.dict(sys.modules, self.modules)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def call(self, argv, agreement=None):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = wiki_review.main(argv, config_path=lambda _: None, load_config=lambda _: ({}, None),
                                    resolve_vault=lambda *_: self.vault,
                                    state_agreement=lambda *_: agreement)
        return code, output.getvalue()

    def test_scan_orders_evidence_and_passes_json_text(self):
        labels = self.vault / 'labels.json'
        labels.write_text('null', encoding='utf-8')
        code, result = self.call(['scan', '--classifications', str(labels), '--json'])
        self.assertEqual(code, 0)
        candidate = json.loads(result)['candidates'][0]
        self.assertEqual([x['page'] for x in candidate['evidence']], ['wiki/a.md', 'wiki/b.md'])
        self.assertEqual(candidate['classification'], 'null')

    def test_inbox_requires_state_agreement_before_scanning(self):
        self.modules['review_pairs'].pairs = lambda _: self.fail('scan must not run')
        code, result = self.call(['inbox', 'list', '--json'], 'state-layout-missing: mismatch')
        self.assertEqual(code, 1)
        self.assertIn('state-layout-missing', result)

    def test_inbox_receives_fresh_identified_candidates(self):
        code, result = self.call(['inbox', 'list', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(result)['candidates'][0]['evidenceHash'], 'hash')

    def test_verify_dispatch_and_scan_rejects_unknown(self):
        code, result = self.call(['verify', 'prepare', '--source', 'wiki/a.md', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(result)['args'], ['prepare', '--source', 'wiki/a.md'])
        code, _ = self.call(['scan', '--unknown', '--json'])
        self.assertEqual(code, 1)

    def test_bounds_and_duplicate_identities(self):
        self.modules['review_pairs'].pairs = lambda _: [(self.pages[0], self.pages[1])] * 2
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            wiki_review.scan(self.vault)
        labels = self.vault / 'labels.json'
        labels.write_bytes(b' ' * 257)
        code, result = self.call(['scan', '--classifications', str(labels), '--json'])
        self.assertEqual(code, 1)
        self.assertIn('too large', result)


class RealCliTests(unittest.TestCase):
    def test_marker_loss_during_inbox_scan_refuses_fallback(self):
        import config_contract
        import review_pairs
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as root:
            vault = Path(root) / 'vault'
            (vault / 'wiki').mkdir(parents=True)
            (vault / 'wiki/a.md').write_text('---\ntype: note\n---\nSynthetic passage.\n')
            config_file = Path(root) / 'config.json'
            config_file.write_text(json.dumps({'vaultPath': str(vault), 'sync': {'owner': 'external'}}))
            with patch.dict(os.environ, {'HOME': root, 'XDG_STATE_HOME': str(Path(root) / 'state')}, clear=False):
                layout = config_contract.load_state_layout().create_external(vault, 'external')
                original = review_pairs.pairs
                def lose_marker(selected):
                    result = original(selected)
                    layout.marker.unlink()
                    return result
                with patch.object(review_pairs, 'pairs', side_effect=lose_marker), contextlib.redirect_stdout(io.StringIO()) as out:
                    code = wiki_review.main(['inbox', 'scan', '--json'], config_path=lambda _: config_file,
                                            resolve_vault=lambda *_: vault, load_config=config_contract.load_config,
                                            state_agreement=config_contract.state_agreement)
                self.assertEqual(code, 1, out.getvalue())
                self.assertIn('state-layout-missing', out.getvalue())
                self.assertFalse((vault / '.vault-meta').exists())
                self.assertFalse((layout.lifecycle / 'review' / 'inbox.json').exists())

    def test_classification_refuses_changed_graph_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            vault = Path(root) / 'vault'
            (vault / 'wiki').mkdir(parents=True)
            text = 'Orchard grafting methods support healthy trees.\n\n[[first]] [[second]]\n'
            for name in ('a', 'b'):
                (vault / 'wiki' / (name + '.md')).write_text('---\ntype: note\n---\n' + text)
            def relationship():
                return next(c for c in wiki_review.scan(vault) if c['kind'] == 'relationship'
                            and [ref['page'] for ref in c['evidence']] == ['wiki/a.md', 'wiki/b.md'])
            before = relationship()
            self.assertEqual(before['support'], [])
            for name in ('first', 'second'):
                (vault / 'wiki' / (name + '.md')).write_text('---\ntype: note\n---\nTarget.\n')
            after = relationship()
            self.assertEqual(before['id'], after['id'])
            self.assertEqual(before['evidence'], after['evidence'])
            self.assertEqual(after['support'], ['wiki/first.md', 'wiki/second.md'])
            self.assertNotEqual(before['evidenceHash'], after['evidenceHash'])
            labels = json.dumps([{'id': before['id'], 'evidenceHash': before['evidenceHash'], 'label': 'relevant'}])
            with self.assertRaisesRegex(ValueError, 'stale'):
                wiki_review.scan(vault, labels)

    def test_scan_classification_and_verify_on_disposable_vault(self):
        with tempfile.TemporaryDirectory() as root:
            vault = Path(root) / 'vault'
            (vault / 'wiki').mkdir(parents=True)
            text = 'Orchard gardeners preserve heritage apple varieties using careful grafting methods across seasons.'
            for name in ('a', 'b'):
                (vault / 'wiki' / (name + '.md')).write_text('---\ntype: note\n---\n' + text + '\n', encoding='utf-8')
            env = dict(os.environ, HOME=root, OBSIDIAN_AGENT_CONFIG=str(Path(root) / 'missing.json'), PYTHONDONTWRITEBYTECODE='1')
            env.pop('OBSIDIAN_VAULT_PATH', None)
            cli = [sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'review']
            def run(*args):
                return subprocess.run(cli + list(args) + ['--vault', str(vault), '--json'], env=env, text=True, capture_output=True)
            before = sorted(str(p.relative_to(vault)) for p in vault.rglob('*'))
            result = run('scan')
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            candidates = json.loads(result.stdout)['candidates']
            duplicate = next(c for c in candidates if c['kind'] == 'duplicate')
            labels = Path(root) / 'labels.json'
            labels.write_text(json.dumps([{'id': duplicate['id'], 'evidenceHash': duplicate['evidenceHash'], 'label': 'relevant'}]))
            result = run('scan', '--classifications', str(labels))
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertIn('relevant', result.stdout)
            labels.write_text('null')
            result = run('scan', '--classifications', str(labels))
            self.assertNotEqual(result.returncode, 0)
            fifo = Path(root) / 'fifo'
            os.mkfifo(fifo)
            result = subprocess.run(cli + ['scan', '--classifications', str(fifo), '--vault', str(vault), '--json'],
                                    env=env, text=True, capture_output=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('regular file', result.stdout)
            link = Path(root) / 'labels-link.json'
            link.symlink_to(labels)
            self.assertNotEqual(run('scan', '--classifications', str(link)).returncode, 0)
            self.assertEqual(before, sorted(str(p.relative_to(vault)) for p in vault.rglob('*')))
            result = run('inbox', 'list')
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual(json.loads(result.stdout)['items'], [])
            self.assertEqual(before, sorted(str(p.relative_to(vault)) for p in vault.rglob('*')))
            draft = Path(root) / 'draft.md'
            draft.write_text('draft')
            result = run('verify', 'prepare', '--source', 'wiki/a.md', '--draft', str(draft), '--author', 'Alice')
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            prepared = json.loads(result.stdout)
            self.assertIn('manifestHash', prepared)
            manifest = Path(root) / 'manifest.json'
            manifest.write_text(json.dumps(prepared['manifest']))
            verdict = Path(root) / 'verdict.json'
            verdict.write_text(json.dumps({'manifestHash': prepared['manifestHash'], 'reviewer': 'Bob', 'verdict': 'accept',
                                           'checks': {key: 'pass' for key in prepared['checks']}}))
            result = run('verify', 'check', '--manifest', str(manifest), '--verdict', str(verdict))
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual(json.loads(result.stdout)['status'], 'reviewed')
            result = run('inbox', 'scan')
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            result = run('inbox', 'accept', '--id', duplicate['id'], '--evidence-hash', duplicate['evidenceHash'])
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            result = run('inbox', 'list')
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertTrue(any(item['candidate']['id'] == duplicate['id'] and item['decision'] == 'accept'
                                for item in json.loads(result.stdout)['items']))


class BoundedScanCliTests(unittest.TestCase):
    PAGES = {
        'a': ('type: note\n', 'Orchard grafting methods preserve heritage apple varieties.'),
        'b': ('type: note\n', 'Orchard grafting techniques improve young apple trees.'),
        'old/c': ('type: note\nstatus: deprecated\nsuperseded_by: ../a.md\n', 'Orchard grafting once used wax varieties.'),
    }

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / 'vault'
        for name, (metadata, body) in self.PAGES.items():
            self.write(name, metadata, body)
        self.env = dict(os.environ, HOME=self.temp.name, PYTHONDONTWRITEBYTECODE='1',
                        OBSIDIAN_AGENT_CONFIG=str(Path(self.temp.name) / 'missing.json'))
        self.env.pop('OBSIDIAN_VAULT_PATH', None)

    def write(self, name, metadata, body):
        path = self.vault / 'wiki' / (name + '.md')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('---\n' + metadata + '---\n' + body + '\n', encoding='utf-8')

    def cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'review', *args,
                               '--vault', str(self.vault), '--json'], env=self.env, text=True, capture_output=True)

    def ok(self, *args):
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return json.loads(result.stdout)

    @staticmethod
    def listed(output):
        return [(c['kind'], *[r['page'][5:-3] for r in c['evidence']]) for c in output['candidates']]

    def test_default_output_is_unchanged(self):
        # Bytes, order and identities recorded from 1b4584d, before bounded scans existed.
        result = self.cli('scan')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        output = json.loads(result.stdout)
        self.assertEqual(set(output), {'operation', 'advisory', 'candidates'})
        self.assertEqual([(*row, c['id'][:12], c['evidenceHash'][:12])
                          for row, c in zip(self.listed(output), output['candidates'])],
                         [('outdated', 'a', 'old/c', '640514f31646', '252b89345afb'),
                          ('relationship', 'b', 'old/c', '7509287e8462', '51fb2f9b6484'),
                          ('relationship', 'a', 'b', 'a658067e1a6d', 'f7a01ef2ac5f'),
                          ('relationship', 'a', 'old/c', 'eb65382b438a', '45ca58cbd3c5')])
        self.assertEqual(hashlib.sha256(result.stdout.encode()).hexdigest(),
                         '392b0577f8c6373ac7db46323575c834de9563a86b82d4896f674def11edb545')

    def test_limit_ranks_and_reports_total_and_cut(self):
        default = self.ok('scan')
        full = self.ok('scan', '--limit', '10')
        self.assertEqual(self.listed(full), [('outdated', 'a', 'old/c'), ('relationship', 'a', 'b'),
                                             ('relationship', 'a', 'old/c'), ('relationship', 'b', 'old/c')])
        self.assertEqual((full['total'], full['truncated'], full['pairLimitReached']), (4, False, False))
        self.assertEqual(sorted(full['candidates'], key=lambda c: (c['kind'], c['id'])), default['candidates'])
        cut = self.ok('scan', '--limit', '2')
        self.assertEqual(cut['candidates'], full['candidates'][:2])
        self.assertEqual((cut['total'], cut['truncated']), (4, True))
        self.assertEqual(self.cli('scan', '--limit', '2').stdout, self.cli('scan', '--limit', '2').stdout)

    def test_kind_page_and_prefix_filters_combine(self):
        cases = [
            (('--kind', 'outdated'), [('outdated', 'a', 'old/c')]),
            (('--page', 'wiki/b.md'), [('relationship', 'a', 'b'), ('relationship', 'b', 'old/c')]),
            (('--prefix', 'wiki/old'), [('outdated', 'a', 'old/c'), ('relationship', 'a', 'old/c'),
                                        ('relationship', 'b', 'old/c')]),
            (('--prefix', 'wiki/old', '--page', 'wiki/b.md', '--kind', 'relationship'), [('relationship', 'b', 'old/c')]),
            (('--prefix', 'wiki/ol'), []),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                output = self.ok('scan', *args)
                self.assertEqual(self.listed(output), expected)
                self.assertEqual((output['total'], output['truncated']), (len(expected), False))
        output = self.ok('scan', '--kind', 'relationship', '--limit', '1')
        self.assertEqual((self.listed(output), output['total'], output['truncated']),
                         ([('relationship', 'a', 'b')], 3, True))

    def test_classification_outside_the_bound_is_still_accepted(self):
        candidates = self.ok('scan')['candidates']
        labels = Path(self.temp.name) / 'labels.json'
        labels.write_text(json.dumps([{'id': c['id'], 'evidenceHash': c['evidenceHash'], 'label': 'relevant'}
                                      for c in candidates]))
        output = self.ok('scan', '--classifications', str(labels), '--limit', '1')
        self.assertEqual([c['classification'] for c in output['candidates']], ['relevant'])

    def test_invalid_bounds_are_refused(self):
        invalid = [('--limit', '0'), ('--limit', '-1'), ('--limit', '10001'), ('--limit', 'ten'), ('--kind', 'other'),
                   ('--page', 'a.md'), ('--page', 'wiki/../a.md'), ('--page', 'wiki/index.md'),
                   ('--page', 'wiki/.hidden/a.md'), ('--prefix', 'old'), ('--prefix', 'wiki/old/'),
                   ('--prefix', 'wiki/..'), ('--prefix', '')]
        for command in (('scan',), ('inbox', 'scan')):
            for args in invalid:
                with self.subTest(command=command, args=args):
                    result = self.cli(*command, *args)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn('error', json.loads(result.stdout))
        for command in (('inbox', 'list'), ('verify', 'prepare')):
            with self.subTest(command=command):
                result = self.cli(*command, '--limit', '1')
                self.assertIn('only valid for scan', result.stdout)
        self.assertFalse((self.vault / '.vault-meta').exists())

    def test_bounded_inbox_scan_keeps_items_outside_the_bound(self):
        def items():
            return {(i['candidate']['kind'], *[r['page'][5:-3] for r in i['candidate']['evidence']]): i
                    for i in self.ok('inbox', 'list')['items']}

        bounded = self.ok('inbox', 'scan', '--limit', '1')
        self.assertEqual((bounded['items'], bounded['total'], bounded['truncated']), (1, 4, True))
        self.assertEqual(list(items()), [('outdated', 'a', 'old/c')])
        self.assertEqual(set(self.ok('inbox', 'scan')), {'operation', 'advisory', 'items', 'status'})
        outside = ('relationship', 'b', 'old/c')
        stored = items()[outside]['candidate']
        self.ok('inbox', 'dismiss', '--id', stored['id'], '--evidence-hash', stored['evidenceHash'])
        before = items()
        for args in (('--limit', '1'), ('--kind', 'outdated'), ('--page', 'wiki/a.md'), ('--prefix', 'wiki/none')):
            with self.subTest(args=args):
                self.assertEqual(self.ok('inbox', 'scan', *args)['items'], 4)
                self.assertEqual(items(), before)

        # Changed evidence outside the bound is refreshed, so the earlier decision no longer applies.
        self.write('b', 'type: note\n', 'Orchard grafting techniques improve older apple trees.')
        self.assertTrue(items()[outside]['stale'])
        self.ok('inbox', 'scan', '--kind', 'outdated')
        refreshed = items()[outside]
        self.assertEqual((refreshed['active'], refreshed['stale'], refreshed['decision']), (True, False, None))
        self.assertEqual(refreshed['history'], before[outside]['history'])
        self.assertNotEqual(refreshed['candidate']['evidenceHash'], stored['evidenceHash'])

        # A candidate that no longer exists is inactive, exactly as after an unbounded scan.
        self.write('b', 'type: note\n', 'Unrelated text.')
        self.ok('inbox', 'scan', '--kind', 'outdated')
        self.assertEqual({key: item['active'] for key, item in items().items()},
                         {key: 'b' not in key[1:] for key in before})


class EndToEndLabeledEvaluation(unittest.TestCase):
    def test_synthetic_development_corpus(self):
        # Labels cover every kind for every pair, including ambiguous outputs.
        # These author-made labels are not independent quality judgments.
        cases = [
            ('duplicate', 'Orchard gardeners preserve heritage apple varieties using careful grafting methods across seasons.',
             'Orchard gardeners preserve heritage apple varieties using careful grafting methods across seasons.', '', {'duplicate': 'relevant'}),
            ('contradiction', 'Pump is active.', 'Pump is not active.', '', {'contradiction': 'relevant'}),
            ('outdated', 'Legacy instructions.', 'Replacement instructions.', 'superseded_by: b.md\n', {'outdated': 'relevant'}),
            ('relationship', 'Orchard grafting methods preserve healthy stock.', 'Orchard grafting techniques improve young trees.', '', {'relationship': 'relevant'}),
            ('missed-duplicate', 'Feline companions rest beside warm hearths.', 'Cats sleep near fireplaces.', '', {'duplicate': 'relevant'}),
            ('ambiguous', 'Mercury battery disposal requires caution.', 'Mercury battery production requires caution.', '', {'relationship': 'ambiguous'}),
            ('ambiguous-time', 'Pump is active during daytime.', 'Pump is not active during nighttime.', '', {'contradiction': 'ambiguous', 'relationship': 'ambiguous'}),
        ]
        counts = {kind: {'tp': 0, 'fp': 0, 'ambiguous': 0, 'missed': 0} for kind in wiki_review.KINDS}
        with tempfile.TemporaryDirectory() as root:
            for name, a, b, metadata, labels in cases:
                vault = Path(root) / name
                (vault / 'wiki').mkdir(parents=True)
                (vault / 'wiki/a.md').write_text('---\ntype: note\n' + metadata + '---\n' + a + '\n')
                (vault / 'wiki/b.md').write_text('---\ntype: note\n---\n' + b + '\n')
                emitted = wiki_review.scan(vault)
                self.assertEqual(len(emitted), len({(c['kind'], tuple(r['page'] for r in c['evidence'])) for c in emitted}))
                for kind in wiki_review.KINDS:
                    found = sum(c['kind'] == kind for c in emitted)
                    label = labels.get(kind, 'irrelevant')
                    if found:
                        counts[kind][{'relevant': 'tp', 'irrelevant': 'fp', 'ambiguous': 'ambiguous'}[label]] += found
                    elif label == 'relevant':
                        counts[kind]['missed'] += 1
        print('end-to-end synthetic labels:', json.dumps(counts, sort_keys=True), file=sys.stderr)
        self.assertEqual(sum(row['tp'] + row['missed'] for row in counts.values()), 5)


class ManualLabeledEvaluation(unittest.TestCase):
    def test_synthetic_development_labels(self):
        # Agent-authored labels are development evidence, not independent review.
        import review_duplicate, review_contradiction, review_outdated, review_relationship
        def page(name, text, metadata=None, links=()):
            return {'page': 'wiki/' + name + '.md', 'text': text,
                    'metadata': metadata or {}, 'links': set(links)}
        duplicate = 'Orchard gardeners preserve heritage apple varieties using careful grafting methods across seasons.'
        cases = [
            ('duplicate', review_duplicate, page('a', duplicate), page('b', duplicate), True),
            ('duplicate', review_duplicate, page('a', duplicate), page('b', duplicate.replace('apple', 'pear')), False),
            ('contradiction', review_contradiction, page('a', 'Pump is active.'), page('b', 'Pump is not active.'), True),
            ('contradiction', review_contradiction, page('a', 'Pump is active.'), page('b', 'Valve is not active.'), False),
            ('outdated', review_outdated, page('a', 'Old', {'superseded_by': 'b.md'}), page('b', 'New'), True),
            ('outdated', review_outdated, page('a', 'Old', {'status': 'draft'}), page('b', 'New'), False),
            ('relationship', review_relationship, page('a', 'orchard grafting methods'), page('b', 'orchard grafting techniques'), True),
            ('relationship', review_relationship, page('a', 'orchard grafting methods'), page('b', 'orchard grafting techniques', links=['wiki/a.md']), False),
        ]
        for kind, module, left, right, expected in cases:
            with self.subTest(kind=kind, expected=expected):
                self.assertEqual(module.suggest(left, right) is not None, expected)


if __name__ == '__main__':
    unittest.main()
