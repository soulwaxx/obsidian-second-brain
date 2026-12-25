#!/usr/bin/env python3
"""A08 isolated semantic source-validation experiment; never used by runtime."""
import argparse
import cProfile
import json
from pathlib import Path
import platform
import pstats
import statistics
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source
import retrieval_reads

retrieval = load_source('bench_verification_retrieval', str(ROOT / 'scripts/retrieval.py'))
chunks = retrieval._chunk_module()
MODEL = 'fixture-model'
DIGEST = 'fixture-digest'
ENDPOINT = 'http://127.0.0.1:11434'


def fixture(vault, count):
    """Create synthetic cache and sources, with no model or network access."""
    (vault / 'wiki').mkdir()
    profile = {'query': '', 'document': ''}
    scheme = chunks.input_scheme(profile)
    pages = {}
    for i in range(count):
        page = f'wiki/page-{i:06}.md'
        source = f'# Synthetic {i}\n' + ('alpha beta gamma delta evidence. ' * 20) + '\n'
        (vault / page).write_text(source, encoding='utf-8')
        pages[page] = {'contentHash': chunks.sha256(source), 'model': MODEL,
                       'modelDigest': DIGEST, 'inputScheme': scheme, 'inputHashes': [],
                       'settings': {'algorithm': chunks.ALGORITHM, 'maxChars': 1800, 'targetChars': 900},
                       'chunks': chunks.document_chunks(page, source, [[1.0, 0.5]] * len(chunks.text_units(chunks.projection.current(source), 1800)), 1800, 900)}
    cache = {'version': chunks.CACHE_VERSION, 'pages': pages,
             'identity': {'model': MODEL, 'scheme': scheme, 'promptProfile': profile},
             'inputVectors': {'version': 1, 'vectors': {}}}
    output = vault / '.vault-meta/retrieval/chunks.json'
    output.parent.mkdir(parents=True)
    output.write_text(json.dumps(cache), encoding='utf-8')


def validated(vault):
    # Only external model identity is stubbed; actual cache, eligibility, page and span validation run.
    with patch.object(retrieval, '_chunk_module', return_value=chunks), patch.object(chunks, 'model_digest', return_value=DIGEST):
        return retrieval._valid_semantic_pages(vault, MODEL, ENDPOINT, 60)[1]


def prototype(vault, pages, vector):
    """Reuse validated bytes only after a fresh guarded content-hash recheck per page.

    This is not a runtime replacement. Recheck is deliberately not a stat-only shortcut.
    """
    candidates = []
    for page, items in pages.items():
        try:
            _, digest = retrieval_reads.read_snapshot(vault, page)
        except (OSError, ValueError):
            continue
        if digest != items[0]['pageHash']:
            continue
        for index, chunk in enumerate(items):
            score = retrieval._cosine(vector, chunk['vector'])
            if score is not None:
                candidates.append((page, score, index, chunk))
    candidates.sort(key=lambda item: (-item[1], item[0], item[2]))
    seen, result = set(), []
    for item in candidates:
        if item[0] not in seen:
            seen.add(item[0])
            result.append(item)
            if len(result) >= retrieval.MAX_SEMANTIC_CANDIDATES:
                break
    return result


def run(count, repeats):
    with tempfile.TemporaryDirectory() as directory:
        vault = Path(directory).resolve()
        fixture(vault, count)
        times = {'validation_ms': [], 'baseline_recheck_ms': [], 'prototype_recheck_ms': []}
        profile = cProfile.Profile()
        read_counts = {'validation': 0, 'recheck': 0}
        original = retrieval.projection.read_source
        phase = ['validation']
        def counted(path):
            read_counts[phase[0]] += 1
            return original(path)
        for iteration in range(repeats):
            phase[0] = 'validation'
            with patch.object(retrieval.projection, 'read_source', side_effect=counted):
                start = time.perf_counter()
                if iteration == 0:
                    profile.enable()
                pages = validated(vault)
                if iteration == 0:
                    profile.disable()
                times['validation_ms'].append((time.perf_counter() - start) * 1000)
                phase[0] = 'recheck'
                start = time.perf_counter()
                baseline = retrieval.score_semantic_pages(pages, [1.0, 0.5], vault)
                times['baseline_recheck_ms'].append((time.perf_counter() - start) * 1000)
            start = time.perf_counter()
            candidate = prototype(vault, pages, [1.0, 0.5])
            times['prototype_recheck_ms'].append((time.perf_counter() - start) * 1000)
            if baseline != candidate or len(pages) != count:
                raise AssertionError('fixture validation or rank parity failed')
        stats = pstats.Stats(profile)
        top = sorted(((value[3], f'{Path(key[0]).name}:{key[2]}', value[1])
                      for key, value in stats.stats.items()), reverse=True)[:12]
        return {'pages': count, 'repeats': repeats, 'source_bytes_per_page': len((vault / 'wiki/page-000000.md').read_bytes()),
                'median_ms': {key: round(statistics.median(value), 3) for key, value in times.items()},
                'actual_source_reads': read_counts, 'profile_validation_top_cumulative': [
                    {'function': name, 'calls': calls, 'cumulative_ms': round(seconds * 1000, 3)}
                    for seconds, name, calls in top],
                'platform': platform.platform(), 'python': platform.python_version(),
                'model': 'deterministic fixture; no service', 'ranking_parity': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pages', type=int, default=1000)
    parser.add_argument('--repeats', type=int, default=5)
    args = parser.parse_args()
    if args.pages < 1 or args.repeats < 1:
        parser.error('pages and repeats must be positive')
    print(json.dumps(run(args.pages, args.repeats), indent=2))


if __name__ == '__main__':
    main()
