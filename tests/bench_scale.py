#!/usr/bin/env python3
"""Disposable, offline retrieval scale benchmark; see docs/bench-scale.md."""
import argparse
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import platform
import resource
import signal
import sys
import tempfile
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from module_loading import load_source
import auto_recall

QUERY = "quokka gateway migration"


def page(number):
    topic = ("quokka gateway migration" if number % 97 == 0 else
             ("storage retention policy", "service deployment checklist", "incident response review")[number % 3])
    return (f"---\ntype: note\nstatus: stable\n---\n# Project record {number}\n\n"
            f"This project documents {topic} and operational decisions for team {number % 41}. "
            "The owner reviews reliability, dependencies, and follow-up actions each quarter.\n\n"
            "## Details\n\nThe implementation uses an internal service and a documented rollout plan. "
            "The team checks monitoring, tests recovery procedures, and records the outcome.\n")


def rss_mb():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value / (1024 * 1024 if sys.platform == "darwin" else 1024)


def timed(fn):
    start = time.perf_counter()
    result = fn()
    return result, round(time.perf_counter() - start, 4)


def semantic_fixture(vault, count, dimensions):
    """Stream a cache-shaped synthetic vector payload; no model or network required."""
    path = vault / ".vault-meta/retrieval/chunks.json"
    vector = [round(((i * 37) % 101 - 50) / 100, 2) for i in range(dimensions)]
    vector_json = json.dumps(vector, separators=(',', ':'))
    digest = hashlib.sha256(b"synthetic model").hexdigest()
    with path.open('w', encoding='utf-8') as out:
        out.write('{"version":1,"coverage":{},"identity":{},"inputVectors":{"vectors":{')
        for n in range(count):
            if n: out.write(',')
            key = hashlib.sha256(f"input-{n}".encode()).hexdigest()
            out.write(json.dumps(key) + ':' + vector_json)
        out.write('}},"pages":{')
        for n in range(count):
            if n: out.write(',')
            name = f"wiki/group-{n % 100:03d}/record-{n:06d}.md"
            entry = {"contentHash": digest, "model": "synthetic", "modelDigest": digest,
                     "inputHashes": [hashlib.sha256(f"input-{n}".encode()).hexdigest()],
                     "chunks": [{"text": page(n), "start": 0, "end": len(page(n)),
                                 "sourceHash": digest, "vector": vector}]}
            out.write(json.dumps(name) + ':' + json.dumps(entry, separators=(',', ':')))
        out.write('}}')
    return path


def worker(stage, vault, count, dimensions):
    index = load_source("bench_index", str(SCRIPTS / "bm25-index.py"))
    if stage in ("build", "rebuild"):
        result, seconds = timed(lambda: index.build(vault))
        assert result == count, (result, count)
        return {"seconds": seconds, "pages": result, "peak_rss_mb": round(rss_mb(), 1)}
    if stage == "search":
        cli = load_source("bench_cli", str(SCRIPTS / "obsidian-second-brain.py"))
        measurements = []
        for _ in range(2):
            found, seconds = timed(lambda: cli.search(vault, QUERY, 5, hybrid=False))
            assert found['fallback'] == 'bm25' and found['results'], found
            measurements.append({"seconds": seconds, "freshness": found['freshness'],
                                 "top": found['results'][0]['path']})
        return {"first": measurements[0], "second": measurements[1], "peak_rss_mb": round(rss_mb(), 1)}
    if stage == "semantic":
        cache = semantic_fixture(vault, count, dimensions)
        data, seconds = timed(lambda: json.loads(cache.read_bytes()))
        assert len(data['pages']) == count and len(data['inputVectors']['vectors']) == count
        del data
        # Execute the production gate with a stubbed offline search: no model inference.
        class CLI:
            INDEX_MODULE = index
            class RETRIEVAL_MODULE:
                DEFAULT_CHUNKS = Path('.vault-meta/retrieval/chunks.json')
            @staticmethod
            def search(*args, **kwargs):
                return {"freshness": "current-by-stat", "retrievalPending": False, "results": []}
        recall_outcome = {}
        block, recall_seconds = timed(lambda: auto_recall.recall(vault, QUERY, 5, 800, outcome=recall_outcome))
        def gate(elapsed):
            outcome = {}
            try:
                auto_recall._hybrid_order(CLI, vault, QUERY, {}, [], time.monotonic() - elapsed,
                                          auto_recall.DEADLINE_SECONDS, outcome)
            finally:
                signal.setitimer(signal.ITIMER_REAL, 0)
            return outcome.get('hybrid', 'attempted')
        return {"cache_bytes": cache.stat().st_size, "parse_seconds": seconds,
                "peak_rss_mb": round(rss_mb(), 1), "bm25_recall_seconds": recall_seconds,
                "bm25_recall_outcome": recall_outcome, "bm25_recall_has_block": bool(block),
                "gate_full_budget": gate(0) if block else 'not applicable: no recall block',
                "gate_after_bm25_recall": gate(recall_seconds) if block else 'not applicable: no recall block'}
    raise ValueError(stage)


def stage_process(connection, stage, vault, count, dimensions, root):
    """Run one stage in an isolated spawned interpreter and send back its result."""
    os.environ.update(HOME=str(root / 'home'), XDG_CONFIG_HOME=str(root / 'config'),
                      XDG_STATE_HOME=str(root / 'state'), OBSIDIAN_AGENT_CONFIG=str(root / 'absent.json'))
    os.environ.pop('OBSIDIAN_VAULT_PATH', None)
    try:
        connection.send((True, worker(stage, vault, count, dimensions)))
    except BaseException:
        connection.send((False, traceback.format_exc()))
    finally:
        connection.close()


def run(size, dimensions):
    with tempfile.TemporaryDirectory(prefix='bench-scale-') as tmp:
        root = Path(tmp).resolve()
        vault = root / 'vault'
        wiki = vault / 'wiki'
        for group in range(min(size, 100)):
            (wiki / f'group-{group:03d}').mkdir(parents=True)
        for n in range(size):
            (wiki / f'group-{n % 100:03d}' / f'record-{n:06d}.md').write_text(page(n), encoding='utf-8')
        context = multiprocessing.get_context('spawn')
        def invoke(stage):
            receiver, sender = context.Pipe(duplex=False)
            process = context.Process(target=stage_process, args=(sender, stage, vault, size, dimensions, root))
            process.start()
            sender.close()
            try:
                ok, value = receiver.recv()
            except EOFError:
                process.join()
                raise RuntimeError(f'{stage} worker exited without a result: {process.exitcode}') from None
            finally:
                receiver.close()
            process.join()
            if not ok or process.exitcode:
                raise RuntimeError(f'{stage} worker failed: {value}')
            return value
        result = {'size': size, 'build': invoke('build'), 'search': invoke('search')}
        changed = wiki / 'group-000' / 'record-000000.md'
        changed.write_text(page(0) + '\nChanged independently after the index build.\n', encoding='utf-8')
        result['changed_search'] = invoke('search')
        assert result['changed_search']['first']['freshness'] == 'stale'
        result['rebuild'] = invoke('rebuild')
        result['after_rebuild'] = invoke('search')
        assert result['after_rebuild']['first']['freshness'] == 'current-by-stat'
        result['semantic'] = invoke('semantic')
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--sizes', default='1000,5000,10000,50000')
    parser.add_argument('--dimensions', type=int, default=128)
    args = parser.parse_args()
    if args.dimensions < 1:
        parser.error('dimensions must be positive')
    sizes = [int(value) for value in args.sizes.split(',')]
    if any(size < 1 for size in sizes):
        parser.error('sizes must be positive')
    print(json.dumps({'environment': {'platform': platform.platform(), 'python': platform.python_version(),
                                     'dimensions': args.dimensions}, 'results':
                      [run(size, args.dimensions) for size in sizes]}, indent=2))


if __name__ == '__main__':
    main()
