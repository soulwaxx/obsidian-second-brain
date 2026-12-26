"""Contracts for the offline model-reranking mechanics experiment."""
import copy
import math
import unittest
from unittest.mock import patch
import bench_model_rerank as B


class ModelRerankBenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.models = [(0, B.train_attention()), (1, B.train_logistic())]

    def test_training_and_joint_attention(self):
        self.assertTrue(set(B.TRAIN_TOPICS).isdisjoint(B.TOPICS))
        model = self.models[0][1]
        self.assertEqual(model, B.train_attention())
        self.assertNotEqual(model['embeddings'], B.attention_initial()['embeddings'])
        self.assertNotEqual(model['positions'], B.attention_initial()['positions'])
        positive = 'type note status stable cedar quota is twelve'
        negative = 'type note status stable cedar unrelated quota cedar unrelated quota'
        self.assertGreater(B.attention_forward(model, 'cedar quota', positive)[0],
                           B.attention_forward(model, 'cedar quota', negative)[0])
        # Same passage, same-length query: query embeddings change passage attention.
        first = B.attention_forward(model, 'cedar quota', positive)[1][3][3:]
        second = B.attention_forward(model, 'cedar garden', positive)[1][3][3:]
        self.assertNotEqual(first, second)
        self.assertNotEqual(B.attention_forward(model, 'cedar quota', positive)[0],
                            B.attention_forward(model, 'cedar quota', negative)[0])

    def test_attention_backprop_matches_finite_differences(self):
        model = B.attention_initial()
        updated = copy.deepcopy(model)
        query, passage = 'cedar quota', 'cedar quota is twelve'
        def loss(m):
            score = B.attention_forward(m, query, passage)[0]
            return math.log1p(math.exp(-score))
        rate, epsilon = 1e-4, 1e-5
        B.attention_step(updated, query, passage, 1, rate)
        for path in [('embeddings', 'quota', 0), ('positions', 0, 1), ('output', 2), ('bias',)]:
            def target(m):
                for key in path[:-1]:
                    m = m[key]
                return m, path[-1]
            plus, minus = copy.deepcopy(model), copy.deepcopy(model)
            holder, key = target(plus)
            holder[key] += epsilon
            holder, key = target(minus)
            holder[key] -= epsilon
            numeric = (loss(plus) - loss(minus)) / (2 * epsilon)
            before, key = target(model)
            after, _ = target(updated)
            self.assertAlmostEqual((before[key] - after[key]) / rate, numeric, places=7, msg=str(path))

    def test_ensemble_uses_production_fusion(self):
        results = [{'path': 'a', 'score': 2}, {'path': 'b', 'score': 1}]
        with patch.object(B.E.R, 'fuse_ranks', wraps=B.E.R.fuse_ranks) as fuse:
            ranked = B.rerank('cedar quota', results, {'a': 'cedar unrelated quota', 'b': 'cedar quota is twelve'}, self.models, clock=lambda: 0)
        args = fuse.call_args.args
        expected, _ = B.E.R.fuse_ranks(*args)
        self.assertEqual([x['path'] for x in ranked['ensemble-rrf']], expected)
        self.assertEqual(fuse.call_count, 1)
        self.assertIsNone(ranked['fallback'])

    def test_budget_and_missing_source_fallback(self):
        rows = [{'path': 'a', 'score': 1}]
        # Last clock expires after fusion, not during model scoring.
        for kwargs in ({'budget': 0}, {'clock': iter([0, 1]).__next__},
                       {'clock': iter([0, 0, 1]).__next__}):
            result = B.rerank('a', rows, {'a': 'a'}, self.models, **kwargs)
            self.assertEqual(result['fallback'], 'offline-bm25')
            for name in ('model-a', 'model-b', 'ensemble-rrf'):
                self.assertEqual(result[name], rows)
        with patch.object(B.E.R, 'fuse_ranks', wraps=B.E.R.fuse_ranks) as fuse:
            result = B.rerank('a', rows, {'a': 'a'}, self.models, clock=iter([0, 0, 1]).__next__)
        self.assertEqual(fuse.call_count, 1)
        self.assertEqual(result['fallback'], 'offline-bm25')
        self.assertEqual(B.rerank('a', rows, {}, self.models)['fallback'], 'offline-bm25')

    def test_candidate_bound_and_no_mutation(self):
        rows = [{'path': str(i), 'score': 20-i} for i in range(12)]
        sources = {r['path']: 'x' for r in rows[:10]}
        original = list(rows)
        with patch.object(B, 'joint_score', wraps=B.joint_score) as score:
            ranked = B.rerank('x', rows, sources, self.models, clock=lambda: 0)
        self.assertEqual(score.call_count, 20)
        self.assertEqual(ranked['model-a'][10:], rows[10:])
        self.assertEqual(rows, original)
        self.assertEqual(len(B.tokens('word ' * 100, B.MAX_PASSAGE_TOKENS)), B.MAX_PASSAGE_TOKENS)

    def test_benchmark_reproducible_quality(self):
        first, second = B.benchmark(budget_clock=lambda: 0), B.benchmark(budget_clock=lambda: 0)
        self.assertEqual((first['fallbacks'], second['fallbacks']), (0, 0))
        self.assertEqual(first['means'], second['means'])
        self.assertEqual(first['queries'], 16)
        self.assertIn('no pretrained', first['trainedModelsEvaluated'])


if __name__ == '__main__':
    unittest.main()
