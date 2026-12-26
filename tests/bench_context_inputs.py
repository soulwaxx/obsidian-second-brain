#!/usr/bin/env python3
"""Offline synthetic contextual-input experiment; never changes runtime caches."""
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from module_loading import load_source

EVAL = load_source('context_experiment_eval', str(ROOT / 'scripts/evaluate-retrieval.py'))
C = EVAL.CHUNKS
R = EVAL.R

# Explicit, non-sensitive synthetic metadata avoids pretending this experiment
# implements a production Markdown/frontmatter parser.
PAGES = {
    'wiki/a.md': {'title': 'Orchid records', 'aliases': ['violet archive'], 'intro': 'Orchid materials are stored here.', 'status': 'stable', 'heading': 'Storage', 'body': 'The box is kept in room seven.'},
    'wiki/b.md': {'title': 'Harbor notes', 'aliases': ['blue harbor'], 'intro': 'Harbor materials are stored here.', 'status': 'draft', 'heading': 'Transport', 'body': 'The crate is kept in room nine.'},
}


def source_for(meta):
    return (f"---\nstatus: {meta['status']}\naliases: [{', '.join(meta['aliases'])}]\n---\n"
            f"# {meta['title']}\n\n{meta['intro']}\n\n## {meta['heading']}\n\n{meta['body']}\n")


def gold_spans(source, answer):
    """Fixed fixture judgments, defined independently of returned chunks."""
    if source.count(answer) != 1:
        raise ValueError('fixture answer must occur exactly once')
    answer_start = source.index(answer)
    answer_end = answer_start + len(answer)
    spans = []
    offset = 0
    for line in source.splitlines(keepends=True):
        end = offset + len(line)
        for start, stop, supports in ((offset, min(end, answer_start), False),
                                      (max(offset, answer_start), min(end, answer_end), True),
                                      (max(offset, answer_end), end, False)):
            if start < stop and source[start:stop].strip():
                spans.append({'start': start, 'end': stop, 'text': source[start:stop],
                              'label': 'current', 'supportsAnswer': supports})
        offset = end
    return spans


def exposed_result(page, source, start, end):
    view = C.projection.current(source)
    excerpt, visible_end = C.projection.render_span(view, start, end)
    # The evaluator expects the window used to render an ellipsis. For an
    # untruncated render use the actual visible bound (not trailing whitespace).
    window_end = visible_end if C.projection.render_span(view, start, visible_end)[0] == excerpt else end
    return ({'path': page, 'charStart': start, 'charEnd': end, 'excerptStart': start,
             'excerptEnd': window_end, 'excerpt': excerpt}, visible_end)


def enriched(rel, source, unit, meta):
    title, headings = C._context(source, rel, unit['start'], unit['end'])
    # Prototype only: all contextual text is model input, not evidence.
    return (f"Title: {title}\nHeading: {' > '.join(headings)}\n"
            f"Aliases: {', '.join(meta['aliases'])}\nIntro: {meta['intro']}\n"
            f"Status: {meta['status']}\nText: {unit['text']}")


def identity(text, prompt, model, model_digest, variant):
    # Pool identity mirrors production's separate model, digest, scheme/options
    # and exact-input hash. Candidate namespace must not collide with runtime.
    scheme = C.input_scheme(prompt) + ('+context-experiment-v1' if variant == 'context' else '')
    return (model, model_digest, scheme, json.dumps(C._prompt_options(prompt), sort_keys=True), C.sha256(text))


def vector(text):
    # Deterministic feature hashing, deliberately not a language model.
    out = [0.0] * 128
    for token in re.findall(r'[a-z0-9]+', text.casefold()):
        n = int.from_bytes(hashlib.sha256(token.encode()).digest()[:4], 'big') % len(out)
        out[n] += 1.0
    return out


class VectorCache:
    """Disposable experiment-only exact-input cache; no model verification or I/O."""
    def __init__(self):
        self.vectors = {}
        self.hits = 0
        self.misses = 0

    def encode(self, text, prompt, model, model_digest, variant):
        key = identity(text, prompt, model, model_digest, variant)
        if key in self.vectors:
            self.hits += 1
            return self.vectors[key]
        result = vector((prompt.get('document') or '') + text)
        self.vectors[key] = result
        self.misses += 1
        return result


def run():
    rows = {}
    with tempfile.TemporaryDirectory(prefix='context-inputs-') as tmp:
        vault = Path(tmp).resolve()
        (vault / 'wiki').mkdir()
        for path, meta in PAGES.items():
            (vault / path).write_text(source_for(meta), encoding='utf-8')
        for variant in ('raw', 'context'):
            pages, total_chars, count = {}, 0, 0
            cache = VectorCache()
            prompt = {'query': '', 'document': ''}
            model, digest = 'fixture-feature-hash', 'fixture-digest-v1'
            for path, meta in PAGES.items():
                source = (vault / path).read_text(encoding='utf-8')
                projected = C.projection.current(source)
                units = C.text_units(projected, 128)
                inputs = [u['text'] if variant == 'raw' else enriched(path, projected, u, meta) for u in units]
                total_chars += sum(map(len, inputs))
                count += len(inputs)
                vectors = [cache.encode(value, prompt, model, digest, variant) for value in inputs]
                # Explicit second pass exercises unchanged-input reuse on the actual inputs.
                warm = [cache.encode(value, prompt, model, digest, variant) for value in inputs]
                if vectors != warm:
                    raise AssertionError('warm vectors differ')
                chunks = C.document_chunks(path, source, vectors, 128, 80)
                for chunk in chunks:
                    chunk['pageHash'] = C.sha256(source)
                    chunk['source'] = source
                    assert chunk['sourceHash'] == C.sha256(source[chunk['start']:chunk['end']])
                pages[path] = chunks
            queries = []
            for path, query in [('wiki/a.md', 'violet archive box room'), ('wiki/b.md', 'blue harbor crate room')]:
                ranked = R.score_semantic_pages(pages, vector(query), vault)
                results = [{'path': page} for page, _, _, _ in ranked]
                metric = EVAL.page_metrics(results, [path], [1, 2], 2)
                page, _, _, chunk = ranked[0]
                source = chunk['source']
                expected = PAGES[path]['body']
                target_source = (vault / path).read_text(encoding='utf-8')
                gold = {'intent': 'current', 'queries': {'en': query}, 'targets': [{'path': path,
                        'evidence': gold_spans(target_source, expected)}]}
                start, end = chunk['start'], chunk['end']
                result, visible_end = exposed_result(page, source, start, end)
                evidence = EVAL.evidence_metrics([result], gold, vault)
                queries.append({'query': query, 'top': page, 'metrics': metric, 'answerHit': evidence['answerHit'],
                                'exposedLabel': evidence['exposedLabels'][0], 'visibleEnd': visible_end})
            rows[variant] = {'inputs': count, 'inputChars': total_chars, 'cacheHits': cache.hits,
                             'cacheMisses': cache.misses, 'queries': queries}
    return {'experiment': 'context-inputs-v1', 'model': 'deterministic feature hash, not a model', 'variants': rows}


if __name__ == '__main__':
    print(json.dumps(run(), indent=2, sort_keys=True))
