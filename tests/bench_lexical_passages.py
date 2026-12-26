#!/usr/bin/env python3
"""Synthetic, offline passage-selection experiment; no runtime changes."""
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source

E = load_source('passage_evaluator', str(ROOT / 'scripts/evaluate-retrieval.py'))
I, C, R = E.CLI.INDEX_MODULE, E.CHUNKS, E.R


def fixture(vault):
    """Hand-constructed current answers, with misleading early partial matches."""
    (vault / 'wiki').mkdir(parents=True)
    cases = []
    for i in range(12):
        subject = f'quartz{i:02}'
        answer = f'{subject} allocation is {100 + i} units.\n'
        filler = 'Routine background context without the requested measurement.\n'
        source = (f'---\ntype: concept\nstatus: stable\n---\n# Record {i}\n\n'
                  + f'{subject} appears in an introductory note.\n' + filler * 50
                  + answer + filler * 5)
        path = f'wiki/record-{i:02}.md'
        (vault / path).write_text(source, encoding='utf-8')
        start = source.index(answer)
        spans = []
        for a, b, label, supports in ((0, start, 'neither', False),
                                       (start, start + len(answer), 'current', True),
                                       (start + len(answer), len(source), 'neither', False)):
            spans.append({'start': a, 'end': b, 'text': source[a:b], 'label': label, 'supportsAnswer': supports})
        cases.append({'id': subject, 'intent': 'current', 'split': 'held-out', 'category': 'late-answer',
                      'queries': {'en': f'{subject} allocation', 'it': f'{subject} allocation'},
                      'targets': [{'path': path, 'hash': E.digest(source.encode()), 'evidence': spans}]})
    # Concentrated non-answer terms compete with the first target; page length
    # and chunk length normalization need not order the two identically.
    distractor = ('# Distractor\n\n' + 'Unrelated background material.\n' * 100
                  + '\n## Keywords\nquartz00 allocation.\n')
    (vault / 'wiki/distractor.md').write_text(distractor, encoding='utf-8')
    return {'version': 1, 'revision': 'synthetic-lexical-passages-v1', 'intents': cases}


def chunk_index(vault, paths):
    """Build an in-memory BM25 index over exactly the supplied pages."""
    chunks, words, aliases = {}, {}, {}
    for path in sorted(set(paths)):
        file = vault / path
        source = R.projection.read_source(file)
        view = R.projection.current(source)
        for n, chunk in enumerate(C.heading_chunks(path, view)):
            key = f'{path}:{n:04}'
            chunks[key] = (path, source, view, chunk['start'], chunk['end'])
            words[key], aliases[key] = I.split_tokens(view[chunk['start']:chunk['end']])
    lengths, terms = I.document_postings(words)
    _, alias_terms = I.document_postings(aliases)
    return chunks, {'lengths': lengths, 'terms': terms, 'aliasTerms': alias_terms}


def global_chunk_index(vault):
    """Full-corpus comparator only; never used by candidate selection."""
    paths = [file.relative_to(vault).as_posix() for file in (vault / 'wiki').glob('*.md')]
    return chunk_index(vault, paths)


def render(chunk, query):
    path, source, view, start, end = chunk
    # The slice is already projected in whole-page context; do not project it
    # again without the enclosing Markdown fences.
    excerpt, first, last = R.projection.excerpt(view[start:end], I.tokens(query), historical=True)
    lines = E.CLI.READS_MODULE._lines(view[start:end])
    left, right = start + lines[first - 1][0], start + lines[last - 1][1]
    return {'path': path, 'charStart': start, 'charEnd': end,
            'excerptStart': left, 'excerptEnd': right, 'excerpt': excerpt}


def select_candidates(vault, results, query):
    """Score only chunks of retrieved pages, preserving their order exactly."""
    chunks, index = chunk_index(vault, [result['path'] for result in results])
    best = {}
    for key, _ in I.query(index, query):
        best.setdefault(chunks[key][0], key)
    selected = [render(chunks[best[r['path']]], query) if r['path'] in best else r for r in results]
    return selected, chunks


def full_chunk_results(chunks, index, query, limit=10):
    results, seen = [], set()
    for key, _ in I.query(index, query):
        path = chunks[key][0]
        if path not in seen:
            seen.add(path)
            results.append(render(chunks[key], query))
        if len(results) == limit:
            break
    return results


def run(vault):
    vault = vault.resolve()
    gold = fixture(vault)
    I.build(vault)
    E.validate_gold(gold, vault)
    t = time.perf_counter()
    global_chunks, global_index = global_chunk_index(vault)
    global_build_ms = (time.perf_counter() - t) * 1000
    rows = []
    for case in gold['intents']:
        query = case['queries']['en']
        t = time.perf_counter()
        existing = E.CLI.search(vault, query, 10, hybrid=False)['results']
        baseline_ms = (time.perf_counter() - t) * 1000
        t = time.perf_counter()
        page_first, candidate_chunks = select_candidates(vault, existing, query)
        selection_ms = (time.perf_counter() - t) * 1000
        # Same page ranking, but the first chunk, to separate ranking from selection.
        first_keys = {}
        for key, chunk in candidate_chunks.items():
            first_keys.setdefault(chunk[0], key)
        first = [render(candidate_chunks[first_keys[r['path']]], query)
                 if r['path'] in first_keys else r for r in existing]
        t = time.perf_counter()
        full = full_chunk_results(global_chunks, global_index, query)
        full_query_ms = (time.perf_counter() - t) * 1000
        methods = {}
        for name, results in [('existing', existing), ('first', first), ('page-first', page_first), ('full-chunk', full)]:
            methods[name] = {'pages': [r['path'] for r in results],
                             'page': E.page_metrics(results, [case['targets'][0]['path']], (1, 3, 10), 10),
                             'evidence': E.evidence_metrics(results, case, vault)}
        rows.append({'id': case['id'], 'methods': methods, 'baseline_ms': baseline_ms,
                     'selection_ms': selection_ms, 'full_query_ms': full_query_ms,
                     'candidate_pages': len(existing), 'candidate_chunks': len(candidate_chunks)})
    summary = {}
    for name in ('existing', 'first', 'page-first', 'full-chunk'):
        ms = [r['methods'][name] for r in rows]
        summary[name] = {'hit@1': sum(m['page']['hit@1'] for m in ms),
                         'hit@10': sum(m['page']['hit@10'] for m in ms),
                         'answerHit': sum(m['evidence']['answerHit'] == 1 for m in ms),
                         'answerUnjudgeable': sum(m['evidence']['answerHit'] is None for m in ms),
                         'fullSpanAnswerHit': sum(m['evidence']['fullSpanAnswerHit'] == 1 for m in ms)}
    return {'cases': len(rows), 'chunks': len(global_chunks), 'summary': summary,
            'rankingParity': {name: sum(r['methods'][name]['pages'] == r['methods']['existing']['pages'] for r in rows)
                              for name in ('first', 'page-first', 'full-chunk')},
            'medianBaselineMs': statistics.median(r['baseline_ms'] for r in rows),
            'medianSelectionMs': statistics.median(r['selection_ms'] for r in rows),
            'candidatePagesRange': [min(r['candidate_pages'] for r in rows), max(r['candidate_pages'] for r in rows)],
            'candidateChunksRange': [min(r['candidate_chunks'] for r in rows), max(r['candidate_chunks'] for r in rows)],
            'globalBuildMs': global_build_ms,
            'medianFullChunkQueryMs': statistics.median(r['full_query_ms'] for r in rows), 'rows': rows}


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with patch.dict(os.environ, {'HOME': str(root), 'XDG_STATE_HOME': str(root / 'state'),
                                     'OBSIDIAN_AGENT_CONFIG': str(root / 'missing.json')}, clear=False):
            report = run(root / 'vault')
        del report['rows']
        print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
