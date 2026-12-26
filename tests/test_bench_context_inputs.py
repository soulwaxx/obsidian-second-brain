"""Safety and identity contracts for the isolated context-input prototype."""
import copy
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import bench_context_inputs as b


class ContextInputsTests(unittest.TestCase):
    def test_identity_separates_inputs_model_and_both_profile_prefixes(self):
        p = {'query': '', 'document': ''}
        key = b.identity('body', p, 'model', 'digest', 'context')
        self.assertEqual(key, b.identity('body', p, 'model', 'digest', 'context'))
        for args in [('edit', p, 'model', 'digest', 'context'),
                     ('body', p, 'model2', 'digest', 'context'),
                     ('body', p, 'model', 'digest2', 'context'),
                     ('body', {'query': 'q', 'document': ''}, 'model', 'digest', 'context'),
                     ('body', {'query': '', 'document': 'd'}, 'model', 'digest', 'context'),
                     ('body', p, 'model', 'digest', 'raw')]:
            self.assertNotEqual(key, b.identity(*args))

    def test_vector_cache_reuses_and_recomputes_actual_encodings(self):
        meta = b.PAGES['wiki/a.md']
        source = b.source_for(meta)
        unit = b.C.text_units(source, 128)[-1]
        text = b.enriched('wiki/a.md', source, unit, meta)
        altered = copy.deepcopy(meta)
        altered['aliases'] = ['different alias']
        changed_text = b.enriched('wiki/a.md', source, unit, altered)
        cache = b.VectorCache()
        prompt = {'query': '', 'document': ''}
        base = (text, prompt, 'model', 'digest', 'context')
        variants = [
            (text, prompt, 'other-model', 'digest', 'context'),
            (text, prompt, 'model', 'other-digest', 'context'),
            (text, {'query': '', 'document': 'document: '}, 'model', 'digest', 'context'),
            (text, {'query': 'query: ', 'document': ''}, 'model', 'digest', 'context'),
            (changed_text, prompt, 'model', 'digest', 'context'),
            (text, prompt, 'model', 'digest', 'raw'),
        ]
        with patch.object(b, 'vector', wraps=b.vector) as encoder:
            first = cache.encode(*base)
            self.assertIs(first, cache.encode(*base))
            self.assertEqual(encoder.call_count, 1)
            for i, args in enumerate(variants, 2):
                value = cache.encode(*args)
                self.assertEqual(encoder.call_count, i)
                self.assertIs(value, cache.encode(*args))
            self.assertEqual((cache.misses, cache.hits), (7, 7))
            self.assertIn('document: ' + text, [call.args[0] for call in encoder.call_args_list])

    def test_benchmark_uses_cache_for_vectors(self):
        with patch.object(b, 'vector', wraps=b.vector) as encoder:
            report = b.run()
        for variant in ('raw', 'context'):
            data = report['variants'][variant]
            self.assertEqual((data['cacheMisses'], data['cacheHits']), (10, 10))
        # 20 document misses plus two query encodings per variant.
        self.assertEqual(encoder.call_count, 24)

    def test_each_context_field_changes_input(self):
        meta = b.PAGES['wiki/a.md']
        source = b.source_for(meta)
        unit = b.C.text_units(source, 128)[-1]
        baseline = b.enriched('wiki/a.md', source, unit, meta)
        for field in ('aliases', 'intro', 'status'):
            altered = copy.deepcopy(meta)
            altered[field] = ['changed'] if field == 'aliases' else 'changed'
            self.assertNotEqual(baseline, b.enriched('wiki/a.md', source, unit, altered))
        for old, new in [('Orchid records', 'Changed title'), ('Storage', 'Changed heading')]:
            changed = source.replace(old, new)
            changed_unit = b.C.text_units(changed, 128)[-1]
            self.assertNotEqual(baseline, b.enriched('wiki/a.md', changed, changed_unit, meta))

    def test_offsets_remain_source_coordinates_even_with_unicode_and_masking(self):
        source = '# Élan\n\n## Example\n\nOld ~~retired~~ and current evidence.\n'
        projected = b.C.projection.current(source)
        units = b.C.text_units(projected, 128)
        chunks = b.C.document_chunks('wiki/a.md', source, [b.vector(u['text']) for u in units], 128, 20)
        for chunk in chunks:
            start, end = chunk['start'], chunk['end']
            self.assertEqual(chunk['sourceHash'], b.C.sha256(source[start:end]))
            self.assertEqual(len(projected[start:end]), end-start)
        self.assertNotIn('retired', projected)

    def test_judged_results_and_repeatability(self):
        report = b.run()
        self.assertEqual(report, b.run())
        for variant, answer in [('raw', 0), ('context', 1)]:
            rows = report['variants'][variant]['queries']
            self.assertEqual([row['answerHit'] for row in rows], [answer, answer])
            self.assertEqual([row['exposedLabel'] for row in rows], ['current', 'current'])

    def test_gold_and_visible_coordinates_are_independent_of_rank(self):
        meta = b.PAGES['wiki/a.md']
        source = b.source_for(meta)
        spans = b.gold_spans(source, meta['body'])
        self.assertEqual([s['text'] for s in spans if s['supportsAnswer']], [meta['body']])
        self.assertTrue(all(s['label'] == 'current' for s in spans))
        self.assertTrue(any(not s['supportsAnswer'] for s in spans))
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp).resolve()
            (vault / 'wiki').mkdir()
            (vault / 'wiki/a.md').write_text(source, encoding='utf-8')
            gold = {'intent': 'current', 'queries': {'en': 'where'}, 'targets': [
                {'path': 'wiki/a.md', 'evidence': spans}]}
            answer_start = source.index(meta['body'])
            for start, end, expected in [(0, source.index('#'), 0),
                                         (answer_start, len(source), 1)]:
                result, visible_end = b.exposed_result('wiki/a.md', source, start, end)
                self.assertEqual(result['excerptEnd'], visible_end)
                self.assertEqual(b.EVAL.evidence_metrics([result], gold, vault)['answerHit'], expected)
            result, _ = b.exposed_result('wiki/a.md', source, answer_start, answer_start + 8)
            self.assertIsNone(b.EVAL.evidence_metrics([result], gold, vault)['answerHit'])

    def test_truncated_render_keeps_window_for_ellipsis(self):
        source = 'word ' * 120
        result, visible_end = b.exposed_result('wiki/a.md', source, 0, len(source))
        self.assertTrue(result['excerpt'].endswith('…'))
        self.assertLess(visible_end, result['excerptEnd'])
        self.assertEqual(b.C.projection.render_span(source, 0, result['excerptEnd']),
                         (result['excerpt'], visible_end))


if __name__ == '__main__':
    unittest.main()
