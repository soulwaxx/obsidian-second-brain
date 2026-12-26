#!/usr/bin/env python3
"""Offline synthetic storage experiment, not a production cache implementation."""
from contextlib import closing
import json
from pathlib import Path
import random
import sqlite3
import statistics
import struct
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source
E = load_source('storage_bench_evaluator', str(ROOT / 'scripts/evaluate-retrieval.py'))

DIM = 128
CANDIDATES = 40


def fixture(vault, count=500):
    rng = random.Random(145)
    (vault / 'wiki').mkdir()
    pages = {}
    for i in range(count):
        path = f'wiki/page-{i:04}.md'
        source = f'# Synthetic page {i}\n\nFixture content {i}.\n'
        (vault / path).write_text(source, encoding='utf-8')
        pages[path] = [{'text': source, 'start': 0, 'end': len(source),
                        'pageHash': E.CHUNKS.sha256(source),
                        'vector': [rng.uniform(-1, 1) for _ in range(DIM)]}]
    return pages


def publish(db, pages, generation, fail=False):
    """Prototype: all rows and marker commit together; retain prior generation on error."""
    with db:
        db.execute('CREATE TABLE IF NOT EXISTS chunks (path TEXT PRIMARY KEY, metadata TEXT NOT NULL, vector BLOB NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS marker (id INTEGER PRIMARY KEY CHECK(id=1), generation TEXT NOT NULL)')
        db.execute('DELETE FROM chunks')
        for path, chunks in pages.items():
            chunk, = chunks
            metadata = {k: v for k, v in chunk.items() if k != 'vector'}
            vector = chunk['vector']
            db.execute('INSERT INTO chunks VALUES (?, ?, ?)',
                       (path, json.dumps(metadata), struct.pack(f'<{len(vector)}d', *vector)))
        if fail:
            raise RuntimeError('injected failure')
        db.execute('INSERT OR REPLACE INTO marker VALUES (1, ?)', (generation,))


def read_sqlite(db, paths):
    # One indexed lookup per requested page: at most one row/page in this fixture.
    if len(paths) > CANDIDATES:
        raise ValueError('candidate bound exceeded')
    result = {}
    own_transaction = not db.in_transaction
    if own_transaction:
        db.execute('BEGIN')
    try:
        for path in paths:
            row = db.execute('SELECT metadata, vector FROM chunks WHERE path=?', (path,)).fetchone()
            if row:
                metadata, vector = row
                chunk = json.loads(metadata)
                if len(vector) != DIM * 8:
                    raise ValueError('invalid fixture vector')
                chunk['vector'] = list(struct.unpack(f'<{DIM}d', vector))
                result[path] = [chunk]
    finally:
        if own_transaction:
            db.rollback()  # End the read snapshot, including on decode failure.
    return result


def read_json(path, paths):
    all_pages = json.loads(path.read_text(encoding='utf-8'))
    return {p: all_pages[p] for p in paths if p in all_pages}


def scored(vault, pages, vector):
    return E.R.score_semantic_pages(pages, vector, vault)


def run(count=500, repeats=7):
    with tempfile.TemporaryDirectory(prefix='osb-storage-bench-') as tmp:
        root = Path(tmp).resolve()
        vault = root / 'vault'
        vault.mkdir()
        pages = fixture(vault, count)
        json_path = root / 'chunks.json'
        start = time.perf_counter()
        json_path.write_text(json.dumps(pages, separators=(',', ':')), encoding='utf-8')
        json_build_ms = (time.perf_counter() - start) * 1000
        db_path = root / 'chunks.sqlite'
        with closing(sqlite3.connect(db_path)) as db, db:
            start = time.perf_counter()
            publish(db, pages, 'g1')
            sqlite_build_ms = (time.perf_counter() - start) * 1000
            start = time.perf_counter()
            publish(db, pages, 'g2')
            sqlite_rebuild_ms = (time.perf_counter() - start) * 1000
            paths = list(pages)
            # Exact synthetic target vectors and deliberately limited candidate sets;
            # one of the three targets is outside the bound when count exceeds the bound.
            targets = [0, min(5, count - 1), min(CANDIDATES, count - 1)]
            bounded = paths[:min(CANDIDATES, count)]
            timings = {'json': [], 'sqlite': []}
            rows = []
            for index in targets:
                target = paths[index]
                vector = pages[target][0]['vector']
                full = scored(vault, pages, vector)
                results = {}
                for name, reader in [('json', lambda: read_json(json_path, bounded)),
                                     ('sqlite', lambda: read_sqlite(db, bounded))]:
                    for _ in range(repeats):
                        start = time.perf_counter()
                        selected = reader()
                        ranked = scored(vault, selected, vector)
                        timings[name].append((time.perf_counter() - start) * 1000)
                    results[name] = [p for p, *_ in ranked]
                full_paths = [p for p, *_ in full]
                def metrics(ranking):
                    return E.page_metrics([{'path': p} for p in ranking], [target], (1, 10), 10)
                rows.append({'target': target, 'insideBound': target in bounded,
                             'full': metrics(full_paths), 'bounded': metrics(results['sqlite']),
                             'rankingsEqual': results['json'] == results['sqlite']})
            return {'fixture': {'seed': 145, 'pages': count, 'dimensions': DIM, 'candidateBound': len(bounded),
                                'queries': len(rows), 'repeatsPerQuery': repeats},
                    'sizeBytes': {'json': json_path.stat().st_size, 'sqlite': db_path.stat().st_size},
                    'buildMs': {'json': round(json_build_ms, 3), 'sqlite': round(sqlite_build_ms, 3),
                                'sqliteRebuild': round(sqlite_rebuild_ms, 3)},
                    'medianReadAndScoreMs': {k: round(statistics.median(v), 3) for k, v in timings.items()},
                    'queries': rows,
                    'scope': 'Synthetic fixture only; no model, production cache validation, or end-to-end search.'}


if __name__ == '__main__':
    print(json.dumps(run(), indent=2, sort_keys=True))
