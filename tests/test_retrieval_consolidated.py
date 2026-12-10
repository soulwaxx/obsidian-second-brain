"""Retrieval regressions for dated sections in canonical wiki pages."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def search(vault, query, *options):
    result = subprocess.run([sys.executable, str(ROOT / 'scripts/obsidian-second-brain.py'),
                             'search', query, '--vault', str(vault), '--json', *options],
                            capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


class ConsolidatedRetrievalTests(unittest.TestCase):
    def test_canonical_page_wins_topic_and_dated_query_with_hybrid_date_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            (vault / 'wiki/sources').mkdir(parents=True)
            (vault / 'wiki/cashflow-manager.md').write_text(
                '# Cashflow Manager\n' + 'Architecture, finance, and transactions.\n' * 100
                + '## 2026-04-25 — auth and forecast follow-up\nCashflow Manager review.\n', encoding='utf-8')
            (vault / 'wiki/sources/cashflow-manager-repo.md').write_text(
                '# Cashflow Manager Repo\n' + 'Cashflow Manager 2026-04-25 status.\n' * 3,
                encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)

            ordinary = search(vault, 'cashflow manager')
            self.assertEqual(ordinary['results'][0]['path'], 'wiki/cashflow-manager.md')
            dated = search(vault, 'cashflow manager 2026-04-25', '--hybrid',
                           '--ollama-url', 'http://127.0.0.1:1')
            self.assertEqual(dated['results'][0]['path'], 'wiki/cashflow-manager.md')
            self.assertEqual(dated['fallbackReason'], 'date-query')

    def test_qualifiers_keep_exact_dated_note_first_and_rank_relevant_section(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            wiki = vault / 'wiki'
            wiki.mkdir()
            (wiki / 'cashflow-manager.md').write_text(
                '# Cashflow Manager\n'
                '## 2026-04-25 — auth and forecast follow-up\n'
                'Auth forecast discussion for the dated review.\n'
                '## 2026-04-25 — billing migration\n'
                'Billing migration discussion for the dated review.\n', encoding='utf-8')
            (wiki / 'cashflow-manager-2026-04-25.md').write_text(
                '# Cashflow Manager 2026-04-25\nAuth forecast session notes.\n', encoding='utf-8')
            (wiki / 'auth-forecast.md').write_text(
                '# Auth Forecast\nCashflow manager auth forecast reference.\n', encoding='utf-8')
            (wiki / 'archive.md').write_text(
                '# Cashflow Manager\n' + 'billing migration ' * 40
                + '\n## 2026-04-25 — auth follow-up\nAuth review only.\n', encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)

            def retrieve(query):
                return search(vault, query)['results']

            exact = retrieve('cashflow manager 2026-04-25 auth forecast')
            self.assertEqual(exact[0]['path'], 'wiki/cashflow-manager-2026-04-25.md', exact)
            self.assertEqual(exact[0]['match'], 'exact-date')
            date_first = retrieve('2026-04-25 cashflow manager auth forecast')
            self.assertEqual(date_first[0]['path'], 'wiki/cashflow-manager-2026-04-25.md', date_first)
            self.assertEqual(date_first[0]['match'], 'exact-date')
            date_first_without_qualifiers = retrieve('2026-04-25 cashflow manager')
            self.assertEqual(date_first_without_qualifiers[0]['path'], 'wiki/cashflow-manager-2026-04-25.md', date_first_without_qualifiers)

            (wiki / 'cashflow-manager-2026-04-25.md').unlink()
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)
            section = retrieve('cashflow manager 2026-04-25 billing migration')
            self.assertEqual(section[0]['path'], 'wiki/cashflow-manager.md', section)
            self.assertEqual(section[0]['match'], 'canonical-date-section')
            date_first_section = retrieve('2026-04-25 cashflow manager billing migration')
            self.assertEqual(date_first_section[0]['path'], 'wiki/cashflow-manager.md', date_first_section)
            self.assertEqual(date_first_section[0]['match'], 'canonical-date-section')

    def test_standalone_dated_filename_matches_without_canonical_title(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            wiki = vault / 'wiki'
            wiki.mkdir()
            (wiki / 'cashflow-manager-2026-04-25.md').write_text(
                '# Cashflow Manager 2026-04-25\nAuth forecast session notes.\n', encoding='utf-8')
            (wiki / 'billing-manager-2026-04-25.md').write_text(
                '# Billing Manager 2026-04-25\n' + 'cashflow manager auth forecast billing ' * 50,
                encoding='utf-8')
            (wiki / 'manager-2026-04-25.md').write_text(
                '# Manager 2026-04-25\n' + 'cashflow manager auth forecast ' * 50,
                encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)

            def retrieve(query):
                return search(vault, query)['results']

            for query in (
                'cashflow manager 2026-04-25',
                '2026-04-25 cashflow manager',
                'cashflow manager 2026-04-25 auth forecast billing',
                '2026-04-25 cashflow manager auth forecast billing',
            ):
                with self.subTest(query=query):
                    output = retrieve(query)
                    self.assertEqual(output[0]['path'], 'wiki/cashflow-manager-2026-04-25.md', output)
                    self.assertEqual(output[0]['match'], 'exact-date')

    def test_standalone_exact_date_keeps_priority_over_longer_canonical_title(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            wiki = vault / 'wiki'
            wiki.mkdir()
            (wiki / 'cashflow-manager-2026-04-25.md').write_text(
                '# Cashflow Manager 2026-04-25\n'
                + 'Cashflow Manager 2026-04-25 auth forecast notes.\n' * 30,
                encoding='utf-8')
            (wiki / 'auth-forecast.md').write_text(
                '# Cashflow Manager Auth Forecast\n'
                '## 2026-04-25 — auth forecast follow-up\n'
                'Auth forecast discussion.\n', encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)

            for query in (
                'cashflow manager 2026-04-25 auth forecast',
                '2026-04-25 cashflow manager auth forecast',
            ):
                with self.subTest(query=query):
                    result = search(vault, query)['results']
                    self.assertEqual(result[0]['path'], 'wiki/cashflow-manager-2026-04-25.md', result)
                    self.assertEqual(result[0]['match'], 'exact-date')
                    scores = {item['path']: item['score'] for item in result}
                    self.assertGreater(
                        scores['wiki/cashflow-manager-2026-04-25.md'],
                        scores['wiki/auth-forecast.md'], result)

    def test_most_specific_matching_dated_filename_outranks_shorter_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            wiki = vault / 'wiki'
            wiki.mkdir()
            (wiki / 'cashflow-manager-2026-04-25.md').write_text(
                '# Cashflow Manager\n2026-04-25 session notes.\n', encoding='utf-8')
            (wiki / 'cashflow-2026-04-25.md').write_text(
                '# Cashflow\n' + 'cashflow manager 2026-04-25 review ' * 40,
                encoding='utf-8')
            (wiki / 'cashflow-manager.md').write_text(
                '# Cashflow Manager\n'
                '## 2026-04-25 — review\n'
                'Cashflow manager review notes.\n', encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)

            for query in (
                'cashflow manager 2026-04-25',
                '2026-04-25 cashflow manager',
                'cashflow manager 2026-04-25 review',
                '2026-04-25 cashflow manager review',
            ):
                with self.subTest(query=query):
                    result = search(vault, query)['results']
                    self.assertEqual(result[0]['path'], 'wiki/cashflow-manager-2026-04-25.md', result)
                    self.assertEqual(result[0]['match'], 'exact-date')

    def test_relevant_canonical_section_survives_longer_undated_title(self):
        queries = (
            'cashflow manager 2026-04-25 auth forecast',
            '2026-04-25 cashflow manager auth forecast',
        )

        def retrieve_for_competitor(title, include_exact_note):
            with tempfile.TemporaryDirectory() as directory:
                vault = Path(directory)
                wiki = vault / 'wiki'
                wiki.mkdir()
                (wiki / 'cashflow-manager.md').write_text(
                    '# Cashflow Manager\n' + 'unrelated architecture finance\n' * 100
                    + '## 2026-04-25 — auth forecast\nAuth forecast discussion.\n',
                    encoding='utf-8')
                (wiki / 'longer.md').write_text(
                    f'# {title}\n' + 'cashflow manager auth forecast\n' * 30,
                    encoding='utf-8')
                for index in range(8):
                    (wiki / f'agenda-{index}.md').write_text(
                        f'# Agenda {index}\n## 2026-04-25\nAgenda item.\n',
                        encoding='utf-8')
                if include_exact_note:
                    (wiki / 'cashflow-manager-2026-04-25.md').write_text(
                        '# Cashflow Manager 2026-04-25\nAuth forecast session notes.\n',
                        encoding='utf-8')
                subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)
                outputs = []
                for query in queries:
                    outputs.append(search(vault, query)['results'])
                return outputs

        scenarios = (
            ('longer competitor without exact note',
             'Cashflow Manager Auth Forecast', False, False),
            ('longer competitor with exact note',
             'Cashflow Manager Auth Forecast', True, False),
            ('changed-H1 control', 'Auth Forecast Reference', False, True),
        )
        for label, title, has_exact_note, control in scenarios:
            for query, output in zip(queries, retrieve_for_competitor(title, has_exact_note)):
                with self.subTest(scenario=label, query=query):
                    pages = [item['path'] for item in output]
                    canonical_rank = pages.index('wiki/cashflow-manager.md')
                    if has_exact_note:
                        self.assertEqual(pages[0], 'wiki/cashflow-manager-2026-04-25.md', output)
                        self.assertEqual(canonical_rank, 1, output)
                    else:
                        self.assertEqual(canonical_rank, 0, output)
                    self.assertEqual(output[canonical_rank]['match'], 'canonical-date-section')
                    if not control:
                        self.assertLess(output[canonical_rank]['score'],
                                        next(item['score'] for item in output if item['path'] == 'wiki/longer.md'),
                                        output)

    def test_qualifiers_do_not_promote_partial_dated_filename_topics(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            wiki = vault / 'wiki'
            wiki.mkdir()
            (wiki / 'cashflow-manager.md').write_text(
                '# Cashflow Manager\n## 2026-04-25 — billing migration\nBilling migration details.\n',
                encoding='utf-8')
            (wiki / 'billing-2026-04-25.md').write_text(
                '# Billing\nBilling migration details.\n', encoding='utf-8')
            (wiki / 'manager-2026-04-25.md').write_text(
                '# Manager\nManager billing migration details.\n', encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)
            result = search(vault, 'cashflow manager 2026-04-25 billing migration')['results']
            self.assertEqual(result[0]['path'], 'wiki/cashflow-manager.md', result)

    def test_mixed_case_markdown_suffix_is_indexed_and_retrievable(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            wiki = vault / 'wiki'
            wiki.mkdir()
            (wiki / 'Upper.MD').write_text('# Case Needle\nDistinctive retrieval token.\n', encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)
            result = search(vault, 'distinctive')['results']
            self.assertEqual(result[0]['path'], 'wiki/Upper.MD', result)

    def test_exact_dated_filename_takes_precedence_over_canonical_section(self):
        with tempfile.TemporaryDirectory() as directory:
            vault = Path(directory)
            wiki = vault / 'wiki'
            wiki.mkdir()
            (wiki / 'cashflow-manager.md').write_text(
                '# Cashflow Manager\n## 2026-04-25 — follow-up\n' + 'cashflow manager\n' * 40,
                encoding='utf-8')
            (wiki / 'cashflow-manager-2026-04-25.md').write_text(
                '# Session 2026-04-25\nCashflow Manager follow-up.\n', encoding='utf-8')
            subprocess.run([sys.executable, str(ROOT / 'scripts/bm25-index.py'), 'build', '--vault', str(vault)], check=True, capture_output=True)
            result = search(vault, 'cashflow manager 2026-04-25')['results']
            self.assertEqual(result[0]['path'], 'wiki/cashflow-manager-2026-04-25.md')
            self.assertEqual(result[0]['match'], 'exact-date')


if __name__ == '__main__':
    unittest.main()
