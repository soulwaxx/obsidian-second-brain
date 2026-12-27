"""Bounded offline candidate pairs and hash-bound current evidence, not judgments."""
from __future__ import annotations

from collections import Counter, defaultdict
import math
from pathlib import Path
import posixpath
import re

import maintenance
import maintenance_consolidation
import obsidian_compat
import retrieval_policy
import review_outdated
import retrieval_projection
import retrieval_reads
import retrieval_tokenizer
import wiki_catalog

MAX_PAGES = 1000
MAX_PASSAGE = 3000
MAX_TERMS = 128
MAX_POSTING = 64
MAX_CONTEXT_POSTING = 64
MAX_PAIRS = 5000
MAX_EDGES = 20000
MAX_LINK_WORK = 100_000_000
_STOP = frozenset('the a an and or to of in on for is are was were be been with this that it as by from at not no'.split())



def _link_scan_work(text):
    """Conservative whole-page budget for parser restarts and prefix scans.

    Markdown links can cross lines; each opening bracket can restart a scan
    over the entire source. Charge for the whole source on each restart, plus
    the possible interactions between links. This is a work proxy, not a timer.
    """
    brackets = text.count('[')
    return len(text) * (3 * brackets + 1) + brackets * brackets


def _passage_link_keys(page, start, end):
    """Find complete, single-line body links wholly inside source coordinates."""
    markdown = set()
    wiki = set()
    line_number = 1
    for line_start, line_end in retrieval_reads._lines(page.masked):
        line = page.masked[line_start:line_end]
        if line_start >= start and line_end <= end:
            for destination, _, offset, _, syntax in obsidian_compat._markdown_links(
                    line, line_number, line_start, 'body'):
                markdown.add((syntax, destination, offset))
            for match in maintenance.LINT._WIKILINK_RE.finditer(line):
                target = maintenance.LINT._wikilink_target(match.group('body'))
                syntax = 'embed' if match.group('embed') else 'wikilink'
                wiki.add((line_number, target, syntax))
        line_number += line.count('\n')
    return markdown, wiki


def _usefulness(ranked, data, documents, postings):
    """Order already nominated pairs for review; an explainable heuristic, not a probability.

    Rare shared words, one page naming the other's title and rare shared link
    neighbours raise a pair. Roles declared in frontmatter halve it.
    """
    weights = {term: (math.log((len(documents) + 1) / (len(members) + 1)) + 1) ** 2
               for term, members in postings.items()}

    def total(terms):
        return sum(weights.get(term, 0) for term in terms)

    totals = {path: total(terms) for path, terms in documents.items()}
    titles = {}
    for path in documents:
        title = data[path]['metadata'].get('title')
        if not isinstance(title, str):
            heading = re.search(r'^#[ \t]+(.+)$', data[path]['prose'], re.MULTILINE)
            title = heading.group(1) if heading else ''
        titles[path] = set(retrieval_tokenizer.tokens(title)) & weights.keys()
    neighbours = defaultdict(set)
    for path in data:
        for target in data[path]['links']:
            neighbours[path].add(target)
            neighbours[target].add(path)

    result = {}
    for pair in ranked:
        left, right = pair
        shared = total(documents[left] & documents[right])
        text = shared / math.sqrt(totals[left] * totals[right]) if shared else 0
        named = max((total(titles[a] & documents[b]) / total(titles[a])
                     for a, b in (pair, pair[::-1]) if titles[a]), default=0)
        common = sum(1 / math.log(1 + len(neighbours[page])) for page in sorted(neighbours[left] & neighbours[right]))
        metadata = [data[page]['metadata'] for page in pair]
        demotions = sum((
            any(m.get('status') == 'deprecated' or m.get('superseded_by')
                or m.get('x-osb-recall-role') == 'archive' for m in metadata),
            any(m.get('type') in ('project', 'index') for m in metadata),
            any(m.get('type') == 'session' for m in metadata),
            bool(all(m.get('project') for m in metadata) and metadata[0]['project'] != metadata[1]['project']),
        ))
        result[pair] = (text + 0.25 * named + 0.25 * common / (1 + common)) * 0.5 ** demotions
    return result


def _frontmatter(lint, validator, text):
    """The page's lint frontmatter, including aliases only the metadata loader can read, and its metadata."""
    fm = lint._parse_frontmatter(text)
    metadata = maintenance._metadata(text, validator)
    aliases = []
    for key in ('alias', 'aliases'):
        value = metadata.get(key)
        if isinstance(value, str):
            aliases.append(value)
        elif isinstance(value, list):
            aliases.extend(x for x in value if isinstance(x, str))
    if not fm.aliases and aliases:
        fm = lint._Frontmatter(fm.present, fm.fields, tuple(sorted(set(aliases))), fm.end_offset)
    return fm, metadata


def read_pages(vault: Path):
    """Read every eligible page of a resolved vault within the scan limits.

    Returns ``(paths, snapshot, budget, data, parsed)``; call ``verify_pages``
    before publishing anything derived from them. A page that is not
    discoverable has ``hidden`` set and no text or metadata: it is never
    evidence, and stays only so that links to it do not resolve elsewhere.
    """
    paths, offset, snapshot = [], 0, None
    while True:
        result = wiki_catalog.catalog(vault, limit=100, offset=offset, expected_snapshot=snapshot)
        snapshot = result['snapshot']
        paths.extend(result['paths'])
        if len(paths) > MAX_PAGES:
            raise ValueError('review page limit exceeded')
        continuation = result['continuation']
        if not continuation:
            break
        offset = continuation['offset']

    budget = maintenance.Budget()
    lint = maintenance.LINT
    validator = lint.validator_module()
    data, parsed = {}, {}
    link_work = 0
    for path in paths:
        raw, digest = retrieval_reads.read_snapshot(vault, path, budget=budget)
        text = raw.decode('utf-8', 'replace')
        if not retrieval_policy.discoverable(text):
            try:
                fm = _frontmatter(lint, validator, text)[0]
            except (ValueError, AttributeError, IndexError, KeyError, TypeError, RecursionError):
                fm = lint._Frontmatter(False, frozenset(), (), 0)
            parsed[path] = lint._Page(path, vault / path, '', '', fm, frozenset(), frozenset(), True)
            data[path] = {'page': path, 'hidden': True, 'text': '', 'prose': '',
                          'readRef': {'page': path, 'expectedHash': digest, 'start': 0, 'end': 0, 'view': 'current'},
                          'metadata': {}, 'links': set(), 'passageLinks': set()}
            continue
        text = raw.decode('utf-8')
        fm, metadata = _frontmatter(lint, validator, text)
        current = retrieval_projection.current(text)
        body = current[fm.end_offset:]
        start = fm.end_offset
        while start < len(current) and current[start].isspace():
            start += 1
        end = min(len(current), start + MAX_PASSAGE)
        link_work += _link_scan_work(current)
        if link_work > MAX_LINK_WORK:
            raise ValueError('review link scan work limit exceeded')
        masked = ''.join(c if c in '\r\n' else ' ' for c in current[:fm.end_offset]) + maintenance_consolidation.mask_examples(body)
        parsed[path] = lint._Page(path, vault / path, current, masked, fm, frozenset(), frozenset(), True)
        data[path] = {'page': path, 'text': current[start:end], 'prose': masked[start:end],
                      'readRef': {'page': path, 'expectedHash': digest, 'start': start, 'end': end, 'view': 'current'},
                      'metadata': metadata, 'links': set(), 'passageLinks': set()}
    return paths, snapshot, budget, data, parsed


def verify_pages(vault: Path, paths, snapshot, budget, data) -> None:
    """Refuse a changed source or inventory rather than publish stale evidence."""
    wiki_catalog.catalog(vault, limit=1, expected_snapshot=snapshot)
    for path in paths:
        raw, digest = retrieval_reads.read_snapshot(vault, path, budget=budget)
        ref = data[path]['readRef']
        if digest != ref['expectedHash']:
            raise ValueError('wiki changed during review scan')
        if data[path].get('hidden'):
            continue
        projected = retrieval_projection.current(raw.decode('utf-8'))
        if projected[ref['start']:ref['end']] != data[path]['text']:
            raise ValueError('review evidence changed during scan')
    wiki_catalog.catalog(vault, limit=1, expected_snapshot=snapshot)


def pairs(vault: Path, *, stats: dict | None = None) -> list[tuple[dict, dict]]:
    """Return deterministic candidate pairs, or raise ValueError on a resource limit.

    Evidence is a bounded first body passage in the current projection. Links are
    resolved against all eligible pages, not just that passage. A ``stats``
    dictionary receives ``usefulness`` per returned pair of paths and
    ``pairLimitReached``; it does not change the pairs or their order.
    """
    vault = Path(vault).resolve(strict=True)
    paths, snapshot, budget, data, parsed = read_pages(vault)
    lint = maintenance.LINT
    resolver = lint._Resolver([lint._Target(p, vault / p, parsed[p]) for p in paths], 'wiki')
    # Excluded pages stay link targets above but give no links, terms or counts below.
    visible = {path for path in paths if not data[path].get('hidden')}
    edges = set()
    for path in paths:
        if path not in visible:
            continue
        authored, _ = obsidian_compat._authored_links(parsed[path])
        ref = data[path]['readRef']
        markdown_keys, wiki_keys = _passage_link_keys(parsed[path], ref['start'], ref['end'])
        for item in authored:
            link = item['resolver_link']
            if link.markdown_relative and link.file_part.startswith(('./', '../')):
                relative = posixpath.normpath(posixpath.join(posixpath.dirname(path), link.file_part))
                targets = resolver._exact(relative) if relative.startswith('wiki/') else []
            else:
                targets = resolver.resolve(link)
            if len(targets) == 1 and targets[0].path in visible and targets[0].path != path:
                target = targets[0].path
                data[path]['links'].add(target)
                if item['area'] == 'body':
                    if item['syntax'] in {'markdown-link', 'markdown-embed'}:
                        in_passage = (item['syntax'], item['destination'], item['offset']) in markdown_keys
                    else:
                        in_passage = (item['line'], item['destination'], item['syntax']) in wiki_keys
                    if in_passage:
                        data[path]['passageLinks'].add(target)
                edges.add(tuple(sorted((path, target))))
                if len(edges) > MAX_EDGES:
                    raise ValueError('review link edge limit exceeded')

    # Successor metadata is not necessarily a Markdown link. Resolve it once per
    # page using the same canonicalization as the outdated classifier.
    for path in paths:
        target = review_outdated.successor(data[path])
        if target in visible and target != path:
            edges.add(tuple(sorted((path, target))))
            if len(edges) > MAX_EDGES:
                raise ValueError('review link edge limit exceeded')

    # Empty passages cannot be selected by the hash-bound read API. Keep such
    # pages in the graph as context, but never return them as evidence.
    eligible = {path for path in paths if data[path]['text'].strip()}

    # Sparse corpus-weighted term overlap; frequent terms do not generate pairs.
    documents = {}
    postings = defaultdict(list)
    for path in paths:
        if path not in eligible:
            continue
        counts = Counter(t for t in retrieval_tokenizer.tokens(data[path]['prose']) if len(t) > 2 and t not in _STOP)
        terms = sorted(counts, key=lambda t: (-counts[t], t))[:MAX_TERMS]
        documents[path] = set(terms)
        for term in terms:
            postings[term].append(path)
    scores = defaultdict(float)
    for term, members in postings.items():
        if len(members) < 2 or len(members) > MAX_POSTING:
            continue
        weight = math.log((len(visible) + 1) / (len(members) + 1)) + 1
        for i, left in enumerate(members):
            for right in members[i + 1:]:
                scores[(left, right)] += weight
    for edge in edges:
        if edge[0] in eligible and edge[1] in eligible:
            scores[edge] += 1

    # A shared, explicitly linked concept is second-order context: the two
    # sources need neither lexical overlap nor a direct link to one another.
    # Skip popular targets rather than expanding an unbounded hub clique.
    context = defaultdict(list)
    for path in paths:
        if path in eligible:
            for target in sorted(data[path]['links']):
                context[target].append(path)
    for members in context.values():
        if len(members) < 2 or len(members) > MAX_CONTEXT_POSTING:
            continue
        weight = math.log((len(visible) + 1) / (len(members) + 1)) + 1
        for i, left in enumerate(members):
            for right in members[i + 1:]:
                scores[(left, right)] += weight
    ranked = sorted(scores, key=lambda pair: (-scores[pair] / math.sqrt(max(1, len(documents[pair[0]]) * len(documents[pair[1]]))), pair))[:MAX_PAIRS]

    verify_pages(vault, paths, snapshot, budget, data)
    if stats is not None:
        stats['usefulness'] = _usefulness(ranked, data, documents, postings)
        stats['pairLimitReached'] = len(scores) > MAX_PAIRS
    return [(data[left], data[right]) for left, right in ranked]
