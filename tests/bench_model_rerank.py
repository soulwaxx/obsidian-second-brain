#!/usr/bin/env python3
"""Offline synthetic experiment with tiny locally trained rerankers."""
import json
import math
import os
from pathlib import Path
import platform
import random
import re
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source

E = load_source('model_rerank_evaluator', str(ROOT / 'scripts/evaluate-retrieval.py'))
CANDIDATES = 10
BUDGET_SECONDS = 0.050
TOPICS = ('zinnia', 'cobalt', 'lupin', 'orchid', 'quartz', 'willow', 'indigo', 'maple')


# Training topics never occur in the evaluation corpus.
TRAIN_TOPICS = ("cedar", "birch", "hazel", "spruce", "ash", "elm", "pine", "yew")


# The attention model learns token/position embeddings and a classifier. Unknown
# words share one embedding; this intentionally tiny vocabulary is not semantic.
VOCAB = ('<unk>', '<sep>', 'quota', 'unrelated', 'garden', 'is', 'twelve',
         'twenty', 'type', 'note', 'status', 'stable')
DIM = 4
MAX_QUERY_TOKENS = 8
MAX_PASSAGE_TOKENS = 32
MAX_SEQUENCE = MAX_QUERY_TOKENS + 1 + MAX_PASSAGE_TOKENS


def tokens(text, limit):
    return [word if word in VOCAB else '<unk>' for word in re.findall(r'[a-z]+', text.lower())[:limit]]


def attention_initial():
    rng = random.Random(145)
    vector = lambda: [rng.uniform(-0.2, 0.2) for _ in range(DIM)]
    return {'embeddings': {token: vector() for token in VOCAB},
            'positions': [vector() for _ in range(MAX_SEQUENCE)],
            'output': vector(), 'bias': 0.0}


def attention_forward(model, query, passage):
    """One query-conditioned attention layer over query + separator + passage."""
    q = tokens(query, MAX_QUERY_TOKENS) or ['<unk>']
    seq = q + ['<sep>'] + tokens(passage, MAX_PASSAGE_TOKENS)
    vectors = [[model['embeddings'][word][j] + model['positions'][i][j]
                for j in range(DIM)] for i, word in enumerate(seq)]
    context = [sum(v[j] for v in vectors[:len(q)]) / len(q) for j in range(DIM)]
    logits = [sum(a*b for a, b in zip(context, v)) for v in vectors]
    exp = [math.exp(value - max(logits)) for value in logits]
    total = sum(exp)
    attention = [value / total for value in exp]
    pooled = [sum(a*v[j] for a, v in zip(attention, vectors)) for j in range(DIM)]
    score = model['bias'] + sum(a*b for a, b in zip(model['output'], pooled))
    return score, (seq, vectors, context, attention, pooled, len(q))


def attention_step(model, query, passage, label, rate=0.15):
    """Backpropagate binary cross-entropy through attention and embeddings."""
    score, (seq, vectors, context, attention, pooled, qlen) = attention_forward(model, query, passage)
    error = 1 / (1 + math.exp(-score)) - label
    output = model['output'][:]
    dlogits = [a * sum(w * (v - p) for w, v, p in zip(output, vector, pooled))
               for a, vector in zip(attention, vectors)]
    dcontext = [sum(d * vector[j] for d, vector in zip(dlogits, vectors)) for j in range(DIM)]
    dembed = {word: [0.0] * DIM for word in VOCAB}
    for i, (word, a, d) in enumerate(zip(seq, attention, dlogits)):
        grad = [error * (a * output[j] + d * context[j] + (dcontext[j] / qlen if i < qlen else 0))
                for j in range(DIM)]
        for j in range(DIM):
            dembed[word][j] += grad[j]
            model['positions'][i][j] -= rate * grad[j]
    for word in VOCAB:
        for j in range(DIM):
            model['embeddings'][word][j] -= rate * dembed[word][j]
    for j in range(DIM):
        model['output'][j] -= rate * error * pooled[j]
    model['bias'] -= rate * error


def train_attention():
    model = attention_initial()
    prefix = 'type note status stable '
    for _ in range(100):
        for topic in TRAIN_TOPICS:
            query = f'{topic} quota'
            for passage, label in ((f'{topic} quota is twelve', 1),
                                   (f'{topic} unrelated quota {topic} unrelated quota', 0),
                                   (f'{topic} garden', 0)):
                attention_step(model, query, prefix + passage, label)
    return model


def pair_features(query, text):
    """Encode query and passage together, using joint token interactions."""
    q = re.findall(r'[a-z]+', query.lower())
    d = re.findall(r'[a-z]+', text.lower())
    overlap = sum(word in d for word in q) / max(len(q), 1)
    # Independent feature view: penalize intervening tokens between query terms.
    distances = [j - i for i, word in enumerate(d) for j in range(i + 1, len(d))
                 if word == q[0] and len(q) == 2 and d[j] == q[1]] if q else []
    proximity = 1 / min(distances) if distances else 0.0
    return (1.0, overlap, proximity)


def train_logistic():
    """Deterministic logistic regression on a separate synthetic corpus."""
    samples = []
    for topic in TRAIN_TOPICS:
        query = f'{topic} quota'
        samples.extend([(pair_features(query, f'{topic} quota is twelve'), 1),
                        (pair_features(query, f'{topic} unrelated quota {topic} unrelated quota'), 0),
                        (pair_features(query, f'{topic} garden'), 0)])
    weights = [0.0, 0.0, 0.0]
    for _ in range(120):
        for features, label in samples:
            z = sum(w * x for w, x in zip(weights, features))
            error = label - 1 / (1 + math.exp(-z))
            weights = [w + 0.1 * error * x for w, x in zip(weights, features)]
    return tuple(weights)


def joint_score(query, text, model):
    variant, weights = model
    if variant == 0:
        return attention_forward(weights, query, text)[0]
    return sum(w * x for w, x in zip(weights, pair_features(query, text)))


def rerank(query, results, sources, models, *, budget=BUDGET_SECONDS, clock=time.perf_counter):
    """Bound input and fail closed to the unchanged offline ordering on overrun."""
    start = clock()
    try:
        if budget <= 0:
            raise TimeoutError('budget')
        selected = results[:CANDIDATES]
        orders = []
        for model in models:
            scores = [(r, joint_score(query, sources[r['path']], model)) for r in selected]
            orders.append(sorted(scores, key=lambda x: (-x[1], x[0]['path'])))
        if clock() - start > budget:
            raise TimeoutError('budget')
        lexical = [(r['path'], score) for r, score in orders[0]]
        semantic = [(r['path'], score, 0, {}) for r, score in orders[1]]
        fused, _ = E.R.fuse_ranks(lexical, semantic)
        lookup = {r['path']: r for r in selected}
        if clock() - start > budget:
            raise TimeoutError('budget')
        return {'model-a': [r for r, _ in orders[0]] + results[CANDIDATES:],
                'model-b': [r for r, _ in orders[1]] + results[CANDIDATES:],
                'ensemble-rrf': [lookup[p] for p in fused] + results[CANDIDATES:], 'fallback': None}
    except (TimeoutError, KeyError):
        return {name: results[:] for name in ('model-a', 'model-b', 'ensemble-rrf')} | {'fallback': 'offline-bm25'}


def fixture(vault):
    wiki = vault / 'wiki'
    wiki.mkdir(parents=True)
    sources, cases = {}, []
    for topic in TOPICS:
        for variant in ('target', 'decoy'):
            path = f'wiki/{topic}-{variant}.md'
            body = (f'{topic} quota is twenty.\n' if variant == 'target' else
                    f'{topic} unrelated quota {topic} unrelated quota {topic} unrelated quota.\n')
            source = '---\ntype: note\nstatus: stable\n---\n\n' + body
            (vault / path).write_text(source, encoding='utf-8')
            sources[path] = source
        path = f'wiki/{topic}-target.md'
        source = sources[path]
        start = source.index(f'{topic} quota')
        text = source[start:]
        target = {'path': path, 'hash': E.digest(source.encode()), 'evidence': [
            {'start': start, 'end': len(source), 'text': text, 'label': 'current', 'supportsAnswer': True}]}
        cases.append({'id': topic, 'category': 'adjacency', 'intent': 'current', 'split': 'development',
                      'queries': {'en': f'{topic} quota', 'it': f'{topic} quota'}, 'targets': [target]})
    return sources, {'version': 1, 'revision': 'synthetic-adjacency-v1', 'intents': cases}


def benchmark(*, budget_clock=time.perf_counter):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with patch.dict(os.environ, {'HOME': str(root), 'XDG_STATE_HOME': str(root / 'state'),
                                     'OBSIDIAN_AGENT_CONFIG': str(root / 'missing.json')}):
            vault = root / 'vault'
            sources, gold = fixture(vault)
            E.CLI.INDEX_MODULE.build(vault)
            before = {p.relative_to(vault): p.read_bytes() for p in vault.rglob('*') if p.is_file()}
            report = E.evaluate(vault, gold, ks=(1, 3, 10), cutoff=10)
            cases = {case['id']: case for case in gold['intents']}
            models = [(0, train_attention()), (1, train_logistic())]
            metrics = {m: [] for m in ('bm25', 'model-a', 'model-b', 'ensemble-rrf')}
            latencies, fallbacks = [], 0
            for row in report['queries']:
                baseline = row['methods']['bm25']['results']
                start = time.perf_counter()
                ranked = rerank(row['query'], baseline, sources, models, clock=budget_clock)
                latencies.append(time.perf_counter() - start)
                fallbacks += ranked['fallback'] is not None
                for method in metrics:
                    results = baseline if method == 'bm25' else ranked[method]
                    case = cases[row['id']]
                    metrics[method].append(E.page_metrics(results, [case['targets'][0]['path']], (1, 3, 10), 10))
            assert before == {p.relative_to(vault): p.read_bytes() for p in vault.rglob('*') if p.is_file()}
            return {'fixture': gold['revision'], 'intents': len(gold['intents']), 'queries': len(report['queries']),
                    'candidateCap': CANDIDATES, 'privacy': 'synthetic in-process only; no network',
                    'budgetMs': BUDGET_SECONDS * 1000, 'fallbacks': fallbacks,
                    'latencySeconds': E.latency_distribution(latencies),
                    'latencyScope': 'tiny attention encoder, logistic model and fusion only; excludes BM25, training, loading and production inference',
                    'means': {method: {key: sum(v[key] for v in rows) / len(rows) for key in rows[0]}
                              for method, rows in metrics.items()},
                    'host': {'system': platform.system(), 'machine': platform.machine(), 'python': platform.python_version()},
                    'trainedModelsEvaluated': 'synthetic attention cross-encoder and logistic model; no pretrained model'}


if __name__ == '__main__':
    print(json.dumps(benchmark(), indent=2, sort_keys=True))
