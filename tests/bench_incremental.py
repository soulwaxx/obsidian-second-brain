#!/usr/bin/env python3
"""Offline A07-corpus one-change build/update comparison; see docs/bench-incremental.md."""
import argparse
import json
import multiprocessing
import os
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time
import traceback

from bench_scale import page

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source


def worker(connection, root, method):
    root = Path(root)
    os.environ.update(HOME=str(root / 'home'), XDG_CONFIG_HOME=str(root / 'config'),
                      XDG_STATE_HOME=str(root / 'state'), OBSIDIAN_AGENT_CONFIG=str(root / 'absent.json'))
    os.environ.pop('OBSIDIAN_VAULT_PATH', None)
    try:
        index = load_source('incremental_bench', str(ROOT / 'scripts/bm25-index.py'))
        output = root / 'vault/.vault-meta/retrieval' / (method + '.json')
        start = time.perf_counter()
        count = getattr(index, method)(root / 'vault', output)
        seconds = time.perf_counter() - start
        connection.send((True, {'seconds': seconds, 'documents': count}))
    except BaseException:
        connection.send((False, traceback.format_exc()))
    finally:
        connection.close()


def invoke(root, method):
    context = multiprocessing.get_context('spawn')
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=worker, args=(sender, root, method))
    process.start()
    sender.close()
    try:
        ok, value = receiver.recv()
    except EOFError:
        process.join()
        raise RuntimeError(f'{method} worker exited: {process.exitcode}') from None
    finally:
        receiver.close()
    process.join()
    if not ok or process.exitcode:
        raise RuntimeError(f'{method} worker failed: {value}')
    return value


def run(size, repeats):
    with tempfile.TemporaryDirectory(prefix='bench-incremental-') as tmp:
        root = Path(tmp).resolve()
        wiki = root / 'vault/wiki'
        for group in range(min(size, 100)):
            (wiki / f'group-{group:03d}').mkdir(parents=True)
        for n in range(size):
            (wiki / f'group-{n % 100:03d}' / f'record-{n:06d}.md').write_text(page(n), encoding='utf-8')
        # Seed the update cache, then compare independent outputs on the same changed source.
        invoke(root, 'update')
        results = {'build': [], 'update': []}
        changed = wiki / 'group-000/record-000000.md'
        for iteration in range(repeats):
            changed.write_text(page(0) + f'\nChanged independently after the index build {iteration}.\n', encoding='utf-8')
            order = ('build', 'update') if iteration % 2 == 0 else ('update', 'build')
            for method in order:
                sample = invoke(root, method)
                if sample['documents'] != size:
                    raise AssertionError(sample)
                results[method].append(sample['seconds'])
        return {'pages': size, 'samples_seconds': results,
                'median_seconds': {method: statistics.median(values) for method, values in results.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--sizes', default='1000,5000,10000')
    parser.add_argument('--repeats', type=int, default=3)
    args = parser.parse_args()
    sizes = [int(value) for value in args.sizes.split(',')]
    if args.repeats < 1 or any(size < 1 for size in sizes):
        parser.error('sizes and repeats must be positive')
    print(json.dumps({'environment': {'platform': platform.platform(), 'python': platform.python_version()},
                      'repeats': args.repeats, 'results': [run(size, args.repeats) for size in sizes]}, indent=2))


if __name__ == '__main__':
    main()
