"""Contracts for the isolated lexical passage experiment."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import bench_lexical_passages as B


class PassageBenchmarkTests(unittest.TestCase):
    def test_synthetic_evidence_and_rankings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with patch.dict(os.environ, {'HOME': str(root), 'XDG_STATE_HOME': str(root / 'state'),
                                         'OBSIDIAN_AGENT_CONFIG': str(root / 'missing.json')}):
                report = B.run(root / 'vault')
            self.assertEqual(report['cases'], 12)
            self.assertGreater(report['chunks'], report['cases'])
            for method in ('existing', 'first', 'page-first'):
                self.assertEqual(report['summary'][method]['hit@1'], 12)
            for method in ('first', 'page-first'):
                self.assertEqual(report['rankingParity'][method], 12)
            self.assertEqual(report['summary']['full-chunk']['hit@1'], 11)
            self.assertEqual(report['rankingParity']['full-chunk'], 11)
            self.assertEqual(report['summary']['page-first']['answerHit'], 12)
            self.assertEqual(report['summary']['existing']['answerHit'], 0)
            self.assertEqual(report['summary']['existing']['answerUnjudgeable'], 12)
            self.assertEqual(report['summary']['page-first']['fullSpanAnswerHit'], 12)
            for row in report['rows']:
                self.assertEqual(row['methods']['existing']['pages'], row['methods']['page-first']['pages'])

    def test_gold_is_hash_bound_and_fixtures_are_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            gold1 = B.fixture(root / 'a')
            gold2 = B.fixture(root / 'b')
            self.assertEqual(gold1, gold2)
            B.E.validate_gold(gold1, root / 'a')
            target = root / 'a' / gold1['intents'][0]['targets'][0]['path']
            target.write_text(target.read_text() + 'changed\n')
            with self.assertRaisesRegex(ValueError, 'gold drift'):
                B.E.validate_gold(gold1, root / 'a')

    def test_page_first_never_uses_global_index_or_noncandidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp).resolve() / 'vault'
            gold = B.fixture(vault)
            query = gold['intents'][1]['queries']['en']
            candidates = [{'path': 'wiki/record-01.md', 'excerpt': 'fallback'},
                          {'path': 'wiki/record-02.md', 'excerpt': 'fallback'}]
            original_read = B.R.projection.read_source
            opened = []
            def tracked_read(path):
                opened.append(path.relative_to(vault).as_posix())
                return original_read(path)

            original_query = B.I.query
            scored = []
            def tracked_query(index, text):
                scored.extend(index['lengths'])
                return original_query(index, text)

            with patch.object(B, 'global_chunk_index', side_effect=AssertionError('global index accessed')):
                with patch.object(B.R.projection, 'read_source', tracked_read), patch.object(B.I, 'query', tracked_query):
                    selected, chunks = B.select_candidates(vault, candidates, query)
                self.assertEqual(opened, sorted(item['path'] for item in candidates))
                self.assertEqual(set(scored), set(chunks))
                self.assertEqual({chunk[0] for chunk in chunks.values()}, {item['path'] for item in candidates})
                self.assertEqual([result['path'] for result in selected], [item['path'] for item in candidates])
                (vault / 'wiki/distractor.md').write_text('quartz01 allocation ' * 1000)
                again, _ = B.select_candidates(vault, candidates, query)
                self.assertEqual(selected, again)
                fallback, _ = B.select_candidates(vault, candidates, 'nomatchingterms')
                self.assertEqual(fallback, candidates)
                empty, chunks = B.select_candidates(vault, [], query)
                self.assertEqual((empty, chunks), ([], {}))

    def check_literal_source(self, source, answer, query):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp).resolve() / 'vault'
            (vault / 'wiki').mkdir(parents=True)
            path = 'wiki/literal.md'
            (vault / path).write_bytes(source.encode('utf-8'))
            answer_start = source.index(answer)
            answer_end = answer_start + len(answer)
            spans = [{'start': a, 'end': b, 'text': source[a:b], 'label': label,
                      'supportsAnswer': label == 'current'}
                     for a, b, label in ((0, answer_start, 'neither'),
                                         (answer_start, answer_end, 'current'),
                                         (answer_end, len(source), 'neither')) if a < b]
            case = {'id': 'literal', 'intent': 'current', 'split': 'held-out', 'category': 'literal',
                    'queries': {'en': query, 'it': query},
                    'targets': [{'path': path, 'hash': B.E.digest(source.encode()), 'evidence': spans}]}
            B.E.validate_gold({'version': 1, 'revision': 'literal-test', 'intents': [case]}, vault)
            selected, chunks = B.select_candidates(vault, [{'path': path, 'excerpt': 'fallback'}], query)
            result = selected[0]
            matching_chunk = next(c for c in chunks.values()
                                  if c[3] == result['charStart'] and c[4] == result['charEnd'])
            self.assertEqual(matching_chunk[1], source)
            self.assertLessEqual(result['charStart'], answer_start)
            self.assertGreaterEqual(result['charEnd'], answer_end)
            self.assertLessEqual(result['excerptStart'], answer_start)
            self.assertGreaterEqual(result['excerptEnd'], answer_end)
            self.assertEqual(source[answer_start:answer_end], answer)
            view = B.R.projection.current(source)
            rendered, _ = B.R.projection.render_span(view, result['excerptStart'], result['excerptEnd'])
            self.assertEqual(result['excerpt'], rendered)
            self.assertIn(answer.strip(), result['excerpt'])
            self.assertEqual(B.E.evidence_metrics(selected, case, vault)['answerHit'], 1)
            return result

    def test_crlf_coordinates_bind_to_original_source(self):
        answer = 'meridian allocation is twelve.\r\n'
        source = '# CRLF record\r\n\r\n' + 'Routine background.\r\n' * 110 + answer + 'End.\r\n'
        self.check_literal_source(source, answer, 'meridian allocation')

    def test_oversized_fence_keeps_literal_strikethrough(self):
        answer = 'meridian allocation ~~twelve~~.\n'
        source = '# Record\n\n```text\n' + 'fenced filler line.\n' * 120 + answer + '```\n'
        result = self.check_literal_source(source, answer, 'meridian allocation')
        self.assertGreater(result['charStart'], source.index('```text') + len('```text'))
        self.assertIn('~~twelve~~', result['excerpt'])

    def test_ranker_uses_production_query_and_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp).resolve() / 'vault'
            gold = B.fixture(vault)
            chunks, index = B.global_chunk_index(vault)
            case = gold['intents'][1]
            query = case['queries']['en']
            key, _ = B.I.query(index, query)[0]
            result = B.render(chunks[key], query)
            self.assertEqual(result['path'], case['targets'][0]['path'])
            metrics = B.E.evidence_metrics([result], case, vault)
            self.assertEqual(metrics['answerHit'], 1)
            result['excerpt'] = 'incorrect rendering'
            self.assertIsNone(B.E.evidence_metrics([result], case, vault)['answerHit'])


if __name__ == '__main__':
    unittest.main()
