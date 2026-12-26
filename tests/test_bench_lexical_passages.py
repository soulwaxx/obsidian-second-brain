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
            original_read = Path.read_text
            opened = []
            def tracked_read(path, *args, **kwargs):
                opened.append(path.relative_to(vault).as_posix())
                return original_read(path, *args, **kwargs)

            original_query = B.I.query
            scored = []
            def tracked_query(index, text):
                scored.extend(index['lengths'])
                return original_query(index, text)

            with patch.object(B, 'global_chunk_index', side_effect=AssertionError('global index accessed')):
                with patch.object(Path, 'read_text', tracked_read), patch.object(B.I, 'query', tracked_query):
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
