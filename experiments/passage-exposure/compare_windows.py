"""Replay the public #26 comparison against the current checkout. No Ollama required."""
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[2] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source

E = load_source('window_evaluator', str(SCRIPTS / 'evaluate-retrieval.py'))
FIXTURES = {
    'holdout.json': 'c10fec91b307524f45643eb1ee9b90d3c5dc853964145bcd5a12ac5a1a974510',
    'holdout-v2.json': '09093c4747583f95aab67cf0ca2f8c66fccbafa35ca3aec421e10f6f99799e3a',
}


class Fixture(BaseHTTPRequestHandler):
    def respond(self, obj):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(obj).encode())

    def do_GET(self):
        self.respond({'models': [{'name': 'fixture', 'digest': 'synthetic-identity'}]})

    def do_POST(self):
        texts = json.loads(self.rfile.read(int(self.headers['content-length'])))['input']
        # Shared site names deliberately make page selection easy, even in translation.
        self.respond({'embeddings': [[float(name in text.casefold()) for name in self.server.names] + [0.01]
                                     for text in texts]})

    def log_message(self, *args):
        pass


def prepare(vault, cases, revision):
    (vault / 'wiki').mkdir()
    gold = {'version': 1, 'revision': revision, 'intents': []}
    for case in cases:
        path = 'wiki/' + case['id'] + '.md'
        source, answer = case['source'], case['answer']
        (vault / path).write_bytes(source.encode())
        assert source.count(answer) == 1
        start = source.index(answer)
        end = start + len(answer)
        regions = [(0, start, 'neither'), (start, end, 'current'), (end, len(source), 'neither')]
        evidence = [{'start': a, 'end': b, 'text': source[a:b], 'label': label,
                     'supportsAnswer': label == 'current'} for a, b, label in regions if source[a:b].strip()]
        gold['intents'].append({
            'id': case['id'], 'category': case['kind'], 'intent': 'current', 'split': 'held-out',
            'queries': {key: case[key] for key in ('en', 'it')},
            'targets': [{'path': path, 'hash': E.digest(source.encode()), 'evidence': evidence}],
        })
    return gold


def compare(vault, cases, url, revision):
    config = vault / 'config.json'
    config.write_text(json.dumps({'vaultPath': str(vault)}))
    os.environ['OBSIDIAN_AGENT_CONFIG'] = str(config)
    os.environ.pop('OBSIDIAN_VAULT_PATH', None)
    gold = prepare(vault, cases, revision)
    E.CLI.INDEX_MODULE.build(vault)
    report = E.CHUNKS.build(vault, url, 'fixture')
    assert report['indexed'] == len(cases), report
    runs = [E.evaluate(vault, gold, live=True, model='fixture', endpoint=url, answer_window=mode,
                       candidate_sizes=(3,), cutoff=3)['queries'] for mode in (False, True)]
    samples = [[], []]
    for idx, pair in enumerate(zip(*runs, strict=True)):
        left, right = pair
        assert left['query'] == right['query']
        case = next(c for c in gold['intents'] if c['id'] == left['id'])
        target = case['targets'][0]['path']
        baseline = None
        for mode in (idx % 2, 1 - idx % 2):
            cmd = ['node', str(SCRIPTS / 'obsidian-second-brain.mjs'), 'search', left['query'], '--vault',
                   str(vault), '--json', '--hybrid', '--ollama-model', 'fixture', '--ollama-url', url, '--limit', '3']
            start = time.perf_counter()
            data = subprocess.check_output(cmd + (['--answer-window'] if mode else []))
            elapsed = 1000 * (time.perf_counter() - start)
            result = json.loads(data)
            assert not result.get('fallbackReason'), result
            items = result['results']
            expected = pair[mode]['methods']['rrf']['results'][:3]
            assert [(x['path'], x['excerpt']) for x in items] == [(x['path'], x['excerpt']) for x in expected]
            assert all(len(x['excerpt']) <= 360 for x in items)
            fixed = [{k: v for k, v in x.items() if not k.startswith('excerpt')} for x in items]
            assert baseline is None or fixed == baseline
            baseline = fixed
            scores = []
            for k in (1, 3):
                matches = [x for x in items[:k] if x['path'] == target]
                metrics = E.evidence_metrics(matches, case, vault) if matches else {}
                scores.append(metrics.get('answerHit', 0))
            scores.append(metrics.get('fullSpanAnswerHit', 0))
            print(left['id'], left['language'], mode, scores, matches[0]['excerpt'] if matches else '')
            samples[mode].append((left['language'], scores, elapsed, sum(len(x['excerpt']) for x in items), len(data)))
    for lang in ('en', 'it'):
        for method in ('bm25', 'semantic-only', 'rrf'):
            rows = [r['methods'][method]['metrics'] for r in runs[0] if r['language'] == lang]
            print(lang, method, 'page hits@1/3', *[sum(r[f'hit@{k}'] for r in rows) for k in (1, 3)])
        for mode, rows in enumerate(samples):
            columns = zip(*(r[1] for r in rows if r[0] == lang))
            print(lang, mode, '@1,@3,full3 (hit/miss/unknown)',
                  *[tuple(col.count(v) for v in (1, 0, None)) for col in columns])
    for mode, rows in enumerate(samples):
        times = sorted(r[2] for r in rows)
        print(mode, 'median/p95 ms, chars, bytes', statistics.median(times), times[math.ceil(.95 * len(times)) - 1],
              sum(r[3] for r in rows), sum(r[4] for r in rows))


if __name__ == '__main__':
    fixture = sys.argv[1] if len(sys.argv) > 1 else 'holdout.json'
    revision = FIXTURES[fixture]
    raw = Path(__file__).with_name(fixture).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == revision
    cases = json.loads(raw)
    with tempfile.TemporaryDirectory() as temp, HTTPServer(('127.0.0.1', 0), Fixture) as server:
        server.names = [case['id'].casefold() for case in cases]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            compare(Path(temp).resolve(), cases, f'http://127.0.0.1:{server.server_port}', revision)
        finally:
            server.shutdown()
