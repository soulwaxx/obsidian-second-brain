#!/usr/bin/env python3
"""Synthetic, disposable comparison of lifecycle snapshot representations.

This is an experiment, not an implementation of a replacement lifecycle protocol.
"""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source

INDEX = load_source('bench_snapshot_index', str(ROOT / 'scripts/bm25-index.py'))
SOURCES = INDEX.bm25_sources


def snapshot(vault, method, baseline=None):
    """Return comparable page values; hybrid reuses hashes when fingerprints match.

    Like the production manifest, content and hybrid validate reads and rescan.
    Fingerprints alone cannot prove content equality.
    """
    if method == 'hash':
        return INDEX.source_manifest(vault)
    scanned = SOURCES.scan(vault, INDEX.RESERVED)
    if method == 'fingerprint':
        return scanned
    if method not in ('content', 'hybrid'):
        raise ValueError(method)
    result = {}
    for page, fingerprint in scanned.items():
        if method == 'hybrid' and baseline and page in baseline and baseline[page][0] == fingerprint:
            result[page] = baseline[page]
            continue
        raw, actual = SOURCES.read_source(vault, page, INDEX.RESERVED)
        if actual != fingerprint:
            raise ValueError('index source changed while reading')
        result[page] = raw if method == 'content' else (fingerprint, hashlib.sha256(raw).hexdigest())
    if SOURCES.scan(vault, INDEX.RESERVED) != scanned:
        raise ValueError('index sources changed while reading')
    return result


def changed(before, after, method):
    def value(entry):
        return entry[1] if method == 'hybrid' else entry
    return {p for p in before.keys() | after.keys()
            if p not in before or p not in after or value(before[p]) != value(after[p])}


def encoded_size(data, method):
    # JSON-compatible hypothetical persistent representations, not production schema overhead.
    if method == 'content':
        import base64
        data = {k: base64.b64encode(v).decode('ascii') for k, v in data.items()}
    return len(json.dumps(data, sort_keys=True, separators=(',', ':')).encode())


def benchmark(pages, size, repeats):
    if pages < 2 or size < 1 or repeats < 1:
        raise ValueError('pages >= 2, size >= 1 and repeats >= 1 required')
    with tempfile.TemporaryDirectory(prefix='snapshot-bench-') as tmp:
        vault = Path(tmp).resolve()
        (vault / 'wiki').mkdir()
        for n in range(pages):
            (vault / 'wiki' / f'page-{n:06}.md').write_bytes(b'x' * size + b'\n')
        rows = {}
        for method in ('hash', 'fingerprint', 'content', 'hybrid'):
            start_times, end_times, changed_times = [], [], []
            for _ in range(repeats):
                t = time.perf_counter()
                before = snapshot(vault, method)
                start_times.append(time.perf_counter() - t)
                t = time.perf_counter()
                after = snapshot(vault, method, before)
                end_times.append(time.perf_counter() - t)
                assert not changed(before, after, method)
                target = vault / 'wiki/page-000000.md'
                target.write_bytes(b'y' * size + b'\n')
                t = time.perf_counter()
                after = snapshot(vault, method, before)
                changed_times.append(time.perf_counter() - t)
                assert changed(before, after, method) == {'wiki/page-000000.md'}
                target.write_bytes(b'x' * size + b'\n')
            rows[method] = {'startMedianMs': round(statistics.median(start_times) * 1000, 3),
                            'unchangedEndMedianMs': round(statistics.median(end_times) * 1000, 3),
                            'oneChangedEndMedianMs': round(statistics.median(changed_times) * 1000, 3),
                            'representationBytes': encoded_size(before, method)}
        return {'pages': pages, 'bytesPerPage': size + 1, 'repeats': repeats,
                'python': platform.python_version(), 'system': platform.system(),
                'machine': platform.machine(), 'results': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pages', type=int, default=1000)
    parser.add_argument('--size', type=int, default=4096)
    parser.add_argument('--repeats', type=int, default=5)
    args = parser.parse_args()
    print(json.dumps(benchmark(args.pages, args.size, args.repeats), indent=2))


if __name__ == '__main__':
    main()
