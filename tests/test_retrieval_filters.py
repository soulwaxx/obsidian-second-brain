import sys
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source
import retrieval_filters as filters
import retrieval

CLI = load_source('filter_test_cli', str(ROOT / 'scripts/obsidian-second-brain.py'))


class FiltersTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name).resolve()
        (self.vault / 'wiki/team').mkdir(parents=True)
        self.page('wiki/no.md', 'type: note\nstatus: draft\nproject: other\nlast_updated: 2026-01-01', 'needle ' * 20)
        self.page('wiki/team/yes.md', 'type: note\nstatus: stable\nproject: [alpha, beta]\nlast_updated: 2026-03-01', 'needle ~~oldword~~')
        CLI.INDEX_MODULE.build(self.vault)

    def page(self, name, metadata, body):
        (self.vault / name).write_text(f'---\n{metadata}\n---\n# Title\n{body}\n', encoding='utf-8')

    def search(self, query='needle', **kw):
        return CLI.search(self.vault, query, 1, hybrid=False, **kw)

    def test_contract(self):
        spec = filters.validate({'type': 'note', 'path': 'wiki/team', 'status': 'stable', 'project': 'alpha', 'date_from': '2026-03-01', 'date_to': '2026-03-01'})
        self.assertTrue(filters.matches(spec, 'wiki/team/yes.md', (self.vault / 'wiki/team/yes.md').read_text()))
        self.assertFalse(filters.matches(spec, 'wiki/teammate/yes.md', (self.vault / 'wiki/team/yes.md').read_text()))
        result = self.search(filters={'type': 'note', 'path': 'wiki/team', 'status': 'stable', 'project': 'alpha', 'date_from': '2026-03-01', 'date_to': '2026-03-01'})
        self.assertEqual([x['path'] for x in result['results']], ['wiki/team/yes.md'])
        self.assertEqual(self.search()['results'][0]['path'], 'wiki/no.md')
        self.assertEqual(self.search(filters={}), self.search())

    def test_historical_and_stale(self):
        self.assertEqual(self.search('oldword', filters={'status': 'stable'})['results'], [])
        historical = self.search('oldword 2026-03-01', filters={'status': 'stable'})
        self.assertEqual(historical['view'], 'historical')
        self.assertEqual(historical['results'][0]['path'], 'wiki/team/yes.md')
        self.page('wiki/no.md', 'type: note\nstatus: stable', 'needle')
        result = self.search(filters={'status': 'stable'})
        self.assertEqual(result['results'], [])
        self.assertIn('differs from index', result['reason'])

    def test_invalid(self):
        for value in ([], {'wat': 'x'}, {'status': 'unknown'}, {'path': 'wiki/../secret'}, {'path': '/wiki'}, {'project': ''}, {'type': 'x' * 257}, {'date_from': '2026-02-30'}, {'date_from': '2026-05-01', 'date_to': '2026-01-01'}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.search(filters=value)

    def test_hybrid_filter_before_fusion(self):
        def semantic(*args, page_filter, **kwargs):
            pages = ['wiki/no.md', 'wiki/team/yes.md']
            self.assertEqual([p for p in pages if page_filter(p)], ['wiki/team/yes.md'])
            page = pages[1]
            source = (self.vault / page).read_text()
            return [(page, 0.9, 0, {'source': source, 'start': 0, 'end': len(source)})]
        with patch.object(CLI.RETRIEVAL_MODULE, 'semantic_candidates', side_effect=semantic):
            result = CLI.search(self.vault, 'needle', 1, hybrid=True, filters={'status': 'stable'})
        self.assertEqual(result['fallback'], 'hybrid')
        self.assertEqual(result['results'][0]['path'], 'wiki/team/yes.md')

    def test_snapshot_change_fails_closed(self):
        original = CLI.read_reference
        def changed(*args, **kwargs):
            result = original(*args, **kwargs)
            result['sourceHash'] = 'different'
            return result
        with patch.object(CLI, 'read_reference', side_effect=changed):
            result = self.search(filters={'path': 'wiki/team'})
        self.assertEqual(result['results'], [])
        self.assertIn('changed during search', result['reason'])

    def test_budgets_and_unsafe_source(self):
        predicate = filters.VerifiedPredicate(self.vault, filters.validate({'type': 'note'}))
        with patch.object(filters, 'MAX_CANDIDATES', 0), self.assertRaises(filters.FilterError):
            predicate('wiki/no.md')
        (self.vault / 'wiki/link.md').symlink_to(self.vault / 'wiki/no.md')
        with self.assertRaises(filters.FilterError):
            predicate('wiki/link.md')

    def test_canonical_paths_and_prefix_budget(self):
        for path in ('wiki/LOG.md', 'wiki/_PLAN.MD/a', 'wiki/.hidden', 'wiki/a//b',
                     'wiki/a\\b', 'wiki/a\x7fb', 'wiki/a\ud800b', 'wiki/./a'):
            with self.subTest(path=path), self.assertRaises(ValueError):
                filters.validate({'path': path})
        predicate = filters.VerifiedPredicate(self.vault, filters.validate({'path': 'wiki/team', 'type': 'note'}))
        with patch.object(filters.reads, 'read_snapshot', wraps=filters.reads.read_snapshot) as read:
            for i in range(filters.MAX_CANDIDATES + 1):
                self.assertFalse(predicate(f'wiki/unrelated/{i}.md'))
            self.assertFalse(predicate('wiki/teammate/a.md'))
            self.assertFalse(predicate('wiki/team/LOG.md'))
            read.assert_not_called()
            self.assertTrue(predicate('wiki/team/yes.md'))
            read.assert_called_once()
        predicate = filters.VerifiedPredicate(self.vault, filters.validate({'path': 'wiki/team'}), hashes={})
        with self.assertRaisesRegex(filters.FilterError, 'differs from index'):
            predicate('wiki/team/yes.md')

    def test_filter_os_errors_are_sanitized(self):
        predicate = filters.VerifiedPredicate(self.vault, filters.validate({'type': 'note'}))
        with patch.object(filters.reads, 'read_snapshot', side_effect=PermissionError('private/os/path')):
            with self.assertRaises(filters.FilterError) as caught:
                predicate('wiki/no.md')
        self.assertNotIn('private/os/path', str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_cli_and_bridge_filters_and_errors(self):
        config = self.vault / 'config.json'
        config.write_text(json.dumps({'vaultPath': str(self.vault)}))
        env = {**os.environ, 'HOME': str(self.vault), 'OBSIDIAN_AGENT_CONFIG': str(config), 'OBSIDIAN_VAULT_PATH': '', 'PYTHONDONTWRITEBYTECODE': '1'}
        cli = [sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'search', 'needle', '--vault', str(self.vault), '--no-hybrid', '--limit', '1', '--json']
        options = ['--filter-type', 'note', '--filter-path', 'wiki/team', '--filter-status', 'stable', '--filter-project', 'alpha', '--filter-date-from', '2026-03-01', '--filter-date-to', '2026-03-01']
        result = subprocess.run(cli + options, env=env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['results'][0]['path'], 'wiki/team/yes.md')
        for extra in (['--filter-status', 'bad'], ['--filter-path', 'wiki/../secret'], ['--filter-date-from', '2026-02-30'], ['--filter-project', 'x', '--filter-project', 'y']):
            with self.subTest(extra=extra):
                result = subprocess.run(cli + extra, env=env, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(json.loads(result.stdout)['code'], 'invalid-filter')
        historical_cli = cli.copy()
        historical_cli[3] = 'oldword 2026-03-01'
        historical = subprocess.run(historical_cli + ['--filter-status', 'stable'], env=env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(historical.stdout)['view'], 'historical')
        self.assertEqual(json.loads(historical.stdout)['results'][0]['path'], 'wiki/team/yes.md')
        nonsearch = subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'doctor', '--filter-type', 'note'], env=env, text=True, capture_output=True)
        self.assertNotEqual(nonsearch.returncode, 0)
        self.assertIn('require search', nonsearch.stderr)
        bridge = [sys.executable, str(ROOT / 'scripts/pi_wiki_tools.py'), 'search']
        params = {'query': 'needle', 'vault': str(self.vault), 'limit': 1, 'hybrid': False, 'filters': {'type': 'note', 'path': 'wiki/team', 'status': 'stable', 'project': 'alpha', 'date_from': '2026-03-01', 'date_to': '2026-03-01'}}
        result = subprocess.run(bridge + [json.dumps(params)], env=env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)['payload']['results'][0]['path'], 'wiki/team/yes.md')
        historical = subprocess.run(bridge + [json.dumps({**params, 'query': 'oldword 2026-03-01'})], env=env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(historical.stdout)['payload']['view'], 'historical')
        self.assertEqual(json.loads(historical.stdout)['payload']['results'][0]['path'], 'wiki/team/yes.md')
        for invalid in (None, [], {'type': 1}, {'unknown': 'x'}, {'date_to': '2026-02-30'}, {'status': 'bad'}):
            with self.subTest(invalid=invalid):
                result = subprocess.run(bridge + [json.dumps({**params, 'filters': invalid})], env=env, text=True, capture_output=True, check=True)
                self.assertFalse(json.loads(result.stdout)['ok'])
                self.assertEqual(json.loads(result.stdout)['code'], 'invalid-request')
        self.page('wiki/team/yes.md', 'type: note\nstatus: stable', 'needle')
        result = subprocess.run(cli + options, env=env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)['results'], [])
        self.assertIn('filterError', json.loads(result.stdout))
        result = subprocess.run(bridge + [json.dumps(params)], env=env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)['code'], 'filter-unavailable')
        self.assertEqual(json.loads(result.stdout)['payload']['results'], [])
        (self.vault / '.vault-meta/retrieval/bm25.json').unlink()
        result = subprocess.run(bridge + [json.dumps(params)], env=env, text=True, capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)['code'], 'filter-unavailable')
        self.assertEqual(json.loads(result.stdout)['payload']['results'], [])

    def test_hybrid_missing_cache_preserves_bounded_bm25(self):
        for i in range(35):
            self.page(f'wiki/team/large-{i:02}.md', 'type: note\nstatus: stable', 'fallbackneedle ' + 'padding ' * 7550)
        sizes = [(self.vault / f'wiki/team/large-{i:02}.md').stat().st_size for i in range(35)]
        self.assertGreater(sum(sizes), filters.search_lifecycle.MAX_METADATA_BYTES)
        self.assertTrue(all(size < filters.search_lifecycle.MAX_FILE_BYTES for size in sizes))
        CLI.INDEX_MODULE.build(self.vault)
        result = CLI.search(self.vault, 'fallbackneedle', 1, hybrid=True, filters={'status': 'stable'})
        self.assertEqual(result['fallback'], 'bm25')
        self.assertEqual(result['fallbackReason'], 'cache-missing')
        self.assertEqual(len(result['results']), 1)
        self.assertNotIn('filterError', result)

    def test_last_updated_timestamp_written_day(self):
        (self.vault / 'wiki/team/stamps').mkdir()
        values = ['2026-03-01T23:59:00-11:00', '"2026-03-01T23:59:00-11:00"',
                  '2026-03-01T00:01:00+14:00', '"2026-03-01T12:30:45"', '2026-03-01']
        for i, value in enumerate(values):
            self.page(f'wiki/team/stamps/stamp-{i}.md', f'type: note\nlast_updated: {value}', 'timestampneedle ~~oldstamp~~')
        CLI.INDEX_MODULE.build(self.vault)
        spec = {'path': 'wiki/team/stamps', 'date_from': '2026-03-01', 'date_to': '2026-03-01'}
        for query in ('timestampneedle', 'oldstamp 2026-03-01'):
            with self.subTest(query=query):
                result = CLI.search(self.vault, query, 10, hybrid=False, filters=spec)
                self.assertEqual({x['path'] for x in result['results']}, {f'wiki/team/stamps/stamp-{i}.md' for i in range(len(values))})
        self.assertFalse(filters.matches(filters.validate(spec), 'wiki/team/stamps/a.md', '---\nlast_updated: "2026-03-01T99:00:00Z"\n---\n'))

    def test_deep_yaml_structured_errors_cli_and_bridge(self):
        nested = '[' * 1200 + 'x' + ']' * 1200
        self.page('wiki/team/nested.md', f'type: note\nother: {nested}', 'nestedneedle')
        CLI.INDEX_MODULE.build(self.vault)
        env = {**os.environ, 'HOME': str(self.vault), 'OBSIDIAN_AGENT_CONFIG': str(self.vault / 'absent.json'), 'OBSIDIAN_VAULT_PATH': '', 'PYTHONDONTWRITEBYTECODE': '1'}
        cli = subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'), 'search', 'nestedneedle', '--vault', str(self.vault), '--no-hybrid', '--filter-type', 'note', '--json'], env=env, text=True, capture_output=True)
        self.assertNotEqual(cli.returncode, 0)
        self.assertEqual(json.loads(cli.stdout)['results'], [])
        self.assertIn('nesting limit', json.loads(cli.stdout)['filterError'])
        self.assertNotIn('Traceback', cli.stderr)
        params = {'vault': str(self.vault), 'query': 'nestedneedle', 'hybrid': False, 'filters': {'type': 'note'}}
        bridge = subprocess.run([sys.executable, str(ROOT / 'scripts/pi_wiki_tools.py'), 'search', json.dumps(params)], env=env, text=True, capture_output=True, check=True)
        result = json.loads(bridge.stdout)
        self.assertEqual(result['code'], 'filter-unavailable')
        self.assertIn('nesting limit', result['message'])
        self.assertEqual(result['payload']['results'], [])

    def test_directory_entry_budget_reports_exhaustion(self):
        directory = self.vault / 'wiki/team'
        for i in range(1000):
            (directory / f'attachment-{i:04}.txt').write_text('x')
        for i in range(10):
            self.page(f'wiki/team/budget-{i:02}.md', 'type: note', 'directoryneedle')
        CLI.INDEX_MODULE.build(self.vault)
        result = CLI.search(self.vault, 'directoryneedle', 10, hybrid=False, filters={'path': 'wiki/team', 'type': 'note'})
        self.assertEqual(result['results'], [])
        self.assertIn('directory entry budget exhausted', result['filterError'])
        self.assertNotIn('source unavailable', result['filterError'])
        env = {**os.environ, 'HOME': str(self.vault), 'OBSIDIAN_AGENT_CONFIG': str(self.vault / 'absent.json'), 'OBSIDIAN_VAULT_PATH': '', 'PYTHONDONTWRITEBYTECODE': '1'}
        params = {'vault': str(self.vault), 'query': 'directoryneedle', 'limit': 10, 'hybrid': False, 'filters': {'path': 'wiki/team', 'type': 'note'}}
        bridge = subprocess.run([sys.executable, str(ROOT / 'scripts/pi_wiki_tools.py'), 'search', json.dumps(params)], env=env, text=True, capture_output=True, check=True)
        envelope = json.loads(bridge.stdout)
        self.assertEqual(envelope['code'], 'filter-unavailable')
        self.assertIn('directory entry budget exhausted', envelope['message'])
        self.assertEqual(envelope['payload']['results'], [])

    def test_bad_frontmatter_and_missing_date(self):
        for source in ('---\nstatus: [\n---\n', '---\ntype: note\n---\n'):
            self.assertFalse(filters.matches(filters.validate({'date_from': '2026-01-01'}), 'wiki/a.md', source))

    def test_semantic_filters_before_cap(self):
        pages = {f'wiki/{i:03}.md': [{'vector': [1.0], 'pageHash': 'hash'}] for i in range(102)}
        with patch.object(retrieval._index_module, 'eligible', return_value=True), patch.object(retrieval._index_module.projection, 'read_source', return_value='x'), patch.object(retrieval.hashlib, 'sha256') as sha:
            sha.return_value.hexdigest.return_value = 'hash'
            result = retrieval.score_semantic_pages(pages, [1.0], self.vault, page_filter=lambda p: p.endswith('101.md'))
        self.assertEqual([r[0] for r in result], ['wiki/101.md'])


if __name__ == '__main__':
    unittest.main()
