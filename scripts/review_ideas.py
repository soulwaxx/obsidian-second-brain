"""Cross-page idea opportunities and a mechanical check of proposals; no model, no wiki writes.

The check verifies quotes, hashes, numbers and premise independence. It does not
decide whether a statement follows from its quotes. See docs/review-ideas.md.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import heapq
import json
import math
from pathlib import Path
import posixpath
import re
import unicodedata
from urllib.parse import quote as url_quote, unquote

import evidence_dependencies
import evidence_premises
import maintenance
import maintenance_consolidation
import obsidian_compat
import page_identity
import retrieval_policy
import retrieval_projection
import retrieval_reads
import review_compare
import review_inbox
import review_outdated
import review_pairs
import review_verify

SCOPE = ('A mechanical check of quotes, page hashes, numbers, dates and premise independence. '
         'It does not decide whether a statement follows from its quotes.')
REASON = ('These pages share specific wording and do not link to each other; '
          'check whether together they support something that none of them states.')

# Opportunity bounds. A term on more than MAX_TERM_PAGES pages is too common to be specific.
MAX_TERM_PAGES = 6
MIN_SHARED = 5
MAX_TERMS = 128
MAX_GROUP = 5
MAX_GROUPS_PER_PAGE = 2
MAX_GROUPS = 500
MAX_ABSTENTIONS = 20
MAX_SHARED_LISTED = 10
# Overview pages share words with everything they list; they are left out.
_HUB_TYPES = ('project', 'index', 'hub')

# Proposal bounds.
MAX_TITLE = 200
MAX_STATEMENTS = 20
MAX_TEXT = 1000
MAX_PREMISES = 8
MAX_PREMISE_PAGES = 16
MIN_QUOTE = 12
MAX_QUOTE = 500

# Share of one page's five-word runs found in the other that makes them near-copies.
NEAR_COPY = 0.5
_SHINGLE = 5

_WORDS = dict(zip('zero two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen '
                  'sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy eighty ninety '
                  'hundred thousand million'.split(),
                  '0 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 30 40 50 60 70 80 90 100 1000 1000000'.split()))
# "may" is left out: it is far more often a verb.
_DATE_WORDS = frozenset('january february march april june july august september october november december '
                        'monday tuesday wednesday thursday friday saturday sunday'.split())
_NUMBER = re.compile(r'(?:(?<![^\s(\[=])[-−])?\d+(?:[.,:/-]\d+)*')
_QUALIFIER = re.compile(
    r"\b(?:only|unless|except|not|never|no|none|without|cannot|until|if|when|about|approximately|around|roughly|"
    r"nearly|at least|at most|up to|may|might|should|usually|often|sometimes|typically|by default|currently|"
    r"planned|proposed|estimated|expected)\b|n['’]t\b", re.I)
_COMMENTS = (re.compile(r'<!--.*?(?:-->|\Z)|<(del|s|strike)\b[^<>]*>.*?(?:</\1\s*>|\Z)', re.S | re.I),
             re.compile(r'%%.*?(?:%%|\Z)', re.S))
# Strikethrough ends with its paragraph; the second form also ends it with its line.
_STRIKE_MARKS = (re.compile(r'(?<!~)~~(?!~)|\r?\n[ \t]*(?=\r?\n)'), re.compile(r'(?<!~)~~(?!~)|\n'))


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def _text(value, name, limit, minimum=1):
    if (not isinstance(value, str) or not minimum <= len(value.strip()) or len(value) > limit
            or '\ufffe' in value or '\uffff' in value  # not allowed in YAML, so a draft could not be read
            or any(unicodedata.category(char) in {'Cc', 'Cs', 'Zl', 'Zp'} and not (name == 'quote' and char in '\r\n\t')
                   for char in value)):
        raise ValueError(f'invalid proposal {name}: {minimum} to {limit} characters without control characters')
    return value


def parse(value):
    """Return a proposal that matches the strict bounded schema, or raise ValueError."""
    if not isinstance(value, dict) or set(value) != {'kind', 'title', 'statements'}:
        raise ValueError('proposal must be an object with kind, title and statements')
    if value['kind'] not in review_inbox.IDEA_KINDS:
        raise ValueError('proposal kind must be idea or synthesis')
    _text(value['title'], 'title', MAX_TITLE)
    statements = value['statements']
    if not isinstance(statements, list) or not 1 <= len(statements) <= MAX_STATEMENTS:
        raise ValueError(f'proposal needs 1 to {MAX_STATEMENTS} statements')
    pages = set()
    for statement in statements:
        if not isinstance(statement, dict) or set(statement) != {'text', 'premises'}:
            raise ValueError('each statement needs text and premises')
        _text(statement['text'], 'text', MAX_TEXT)
        premises = statement['premises']
        if not isinstance(premises, list) or len(premises) > MAX_PREMISES:
            raise ValueError(f'each statement takes at most {MAX_PREMISES} premises')
        for premise in premises:
            if not isinstance(premise, dict) or set(premise) != {'readRef', 'quote'}:
                raise ValueError('each premise needs readRef and quote')
            _text(premise['quote'], 'quote', MAX_QUOTE, MIN_QUOTE)
            review_inbox.check_ref(premise['readRef'])
            pages.add(premise['readRef']['page'])
    if len(pages) > MAX_PREMISE_PAGES:
        raise ValueError(f'proposal names more than {MAX_PREMISE_PAGES} premise pages')
    return value


def identify(proposal):
    """The inbox item: identity from kind and title, revision from title, statements, quotes and references."""
    title = ' '.join(unicodedata.normalize('NFKC', proposal['title']).casefold().split())
    return {**proposal, 'id': review_inbox._hash([proposal['kind'], title]),
            'evidenceHash': review_inbox._hash({'title': proposal['title'], 'statements': proposal['statements']})}


def validate_stored(candidate):
    if not isinstance(candidate, dict) or set(candidate) != {'kind', 'title', 'statements', 'id', 'evidenceHash'}:
        raise ValueError('invalid stored idea')
    calculated = identify(parse({key: candidate[key] for key in ('kind', 'title', 'statements')}))
    if calculated['id'] != candidate['id'] or calculated['evidenceHash'] != candidate['evidenceHash']:
        raise ValueError('invalid stored idea identity')
    return candidate


def refs(candidate):
    return [premise['readRef'] for statement in candidate['statements'] for premise in statement['premises']]


def _strict_metadata(text):
    """The page's frontmatter, or None when it cannot be read: its status and sources are then unknown."""
    try:
        return maintenance._metadata(text, maintenance.LINT.validator_module(), strict=True)
    except (ValueError, AttributeError, IndexError, KeyError, TypeError, RecursionError):
        return None


def _load(vault, page, budget):
    """One live premise page, or None when it cannot be read. ``_states`` applies its retrieval policy."""
    try:
        raw, digest = retrieval_reads.read_snapshot(vault, page, budget=budget)
    except retrieval_reads.ReadError:
        return None
    text = raw.decode('utf-8', 'replace')
    meta = _strict_metadata(text)
    return {'digest': digest, 'source': text, 'meta': meta or {}, 'readable': meta is not None,
            'policy': retrieval_policy.policy(text)}


def _states(page, loaded, recorded):
    """Premise states as ``evidence premises`` defines them; ``['matches']`` alone is fresh."""
    if loaded is None:
        return evidence_premises.page_states({}, {}, page, recorded)
    # A readRef names a path, so a page ID plays no part, and an invalid one must not refuse the report.
    meta = {key: value for key, value in loaded['meta'].items() if key != 'x-page-id'}
    return evidence_premises.page_states({page: {'meta': meta, 'policy': loaded['policy']}},
                                         {page: loaded['digest']}, page, recorded)


def premise_report(vault, candidate, budget=None, loaded=None):
    """One row per distinct premise page and recorded hash, judged against the live page.

    Callers reporting several ideas pass one ``budget`` and ``loaded`` so that a page is read once.
    """
    budget = budget or maintenance.Budget()
    loaded, rows = {} if loaded is None else loaded, []
    for page, recorded in sorted({(ref['page'], ref['expectedHash']) for ref in refs(candidate)}):
        if page not in loaded:
            loaded[page] = _load(vault, page, budget)
        rows.append({'page': page, 'recordedHash': recorded, 'states': _states(page, loaded[page], recorded)})
    return rows


def require_fresh(vault, candidate):
    if any(row['states'] != ['matches'] for row in premise_report(vault, candidate)):
        raise ValueError('unknown or stale idea; check the proposal and add it again before deciding')


def _body_start(text):
    try:
        return maintenance.LINT._parse_frontmatter(text).end_offset
    except (ValueError, AttributeError, IndexError, KeyError, TypeError, RecursionError):
        return 0


def _struck(text, marks):
    """Spans of strikethrough, in one pass so that unclosed markers stay cheap.

    A marker that closes one span also opens the next when it could: a stray marker then hides more, never less.
    """
    opened = None
    for mark in marks.finditer(text):
        start, end = mark.span()
        before, after = text[start - 1:start], text[end:end + 1]
        if mark.group() != '~~':
            opened = None
        elif opened is not None and not before.isspace():
            yield opened, end
            opened = (start if before == '\\' or after.strip() and (after.isalnum() or not before.isalnum())
                      else None)
        elif opened is None and after.strip():
            opened = start


def _visible(source):
    """The current projection without frontmatter, comments or struck text; offsets are kept.

    Each kind of hidden text is found on its own, in the source and in its projection, with and without code
    examples, and all of them are blanked: a stray marker must not make hidden text elsewhere quotable.
    """
    end = _body_start(source)
    body = retrieval_projection.current(source)[end:]
    spans = []
    raw = source[end:]  # the projection may already have paired a stray marker with a real one
    for text in (raw, body, *map(maintenance_consolidation.mask_examples, (raw, body))):
        for pattern in _COMMENTS:
            spans += [match.span() for match in pattern.finditer(text)]
        for marks in _STRIKE_MARKS:
            spans += _struck(text, marks)
    output, done = [], 0
    for start, stop in sorted(spans):
        if stop > done:
            start = max(start, done)
            output += [body[done:start], re.sub(r'[^\r\n]', ' ', body[start:stop])]
            done = stop
    return '\0' * end + ''.join(output) + body[done:]


def _quoted(quote, span):
    """Whether the quote occurs in the span as whole words and numbers; runs of whitespace are equal."""
    words = quote.split()
    pattern = r'\s+'.join(map(re.escape, words))
    first, last = words[0][0], words[-1][-1]

    def spaced(char):  # Wide scripts such as Chinese and Japanese put no spaces between words.
        return char.isalnum() and unicodedata.east_asian_width(char) not in ('W', 'F')

    if first.isdigit():
        pattern = r'(?<![0-9.,:/+\-−])(?<![A-Za-z_])' + pattern
    elif spaced(first):
        pattern = r'(?<!\w)' + pattern
    if spaced(last):
        pattern += r'(?!\w)'
    if last.isdigit():
        pattern += r'(?![.,:/-]\d)'
    return re.search(pattern, span) is not None


def facts(text):
    """Numbers and date words of a text, in one comparable form."""
    text = unicodedata.normalize('NFKC', text)
    found = set()
    for number in _NUMBER.findall(text):
        number = number.replace('−', '-')
        if re.fullmatch(r'-?\d{1,3}(?:,\d{3})+(?:\.\d+)?', number):
            number = number.replace(',', '')
        found.add(number)
    for word in re.findall(r'[^\W\d_]+', text.casefold()):
        if word in _WORDS:
            found.add(_WORDS[word])
        elif word in _DATE_WORDS:
            found.add(word)
    return found


def qualifiers(text):
    found = _QUALIFIER.findall(' '.join(text.split()))
    return {'not' if word.casefold() in ('cannot', "n't", 'n’t') else word.casefold() for word in found}


def _source_key(page, value):
    value = value.strip()
    if value.startswith('[['):
        return '[[' + value.strip('[]').split('|')[0].split('#')[0].removesuffix('.md').casefold()
    if maintenance.LINT._URI_SCHEME_RE.match(value) or value.startswith('//'):
        return value
    value = unquote(value.split('#')[0])
    if value.startswith(('wiki/', '.raw/')):
        return posixpath.normpath(value)
    if value.startswith('/'):
        return posixpath.normpath('wiki' + value)
    return posixpath.normpath(posixpath.join(posixpath.dirname(page), value))


def _basis(page, meta):
    """What a page declares it rests on: sources, resource and evidence dependencies.

    Returns ``(keys, page IDs depended on, whether the declarations could be read)``.
    """
    entries = meta.get('sources') or []
    entries = entries if isinstance(entries, list) else [entries]
    entries = [*entries, meta.get('resource'), meta.get('source_url')]
    keys, ids = set(), set()
    for entry in entries:
        if isinstance(entry, dict):
            entry = entry.get('resource') or entry.get('id')
        if isinstance(entry, str) and entry.strip():
            keys.add(_source_key(page, entry))
    try:
        for dependency in evidence_dependencies.dependencies(meta):
            keys.add(dependency.get('source') or dependency['page'])
            if 'pageId' in dependency:
                ids.add(dependency['pageId'])
    except ValueError:
        return keys, ids, False
    return keys, ids, True


def _profile(page, meta, body, readable=True):
    words = re.findall(r'\w+', body.casefold())
    shingles = {hash(tuple(words[i:i + _SHINGLE])) for i in range(max(1, len(words) - _SHINGLE + 1))}
    keys, ids, valid = _basis(page, meta)
    return {'page': page, 'shingles': shingles, 'keys': keys, 'ids': ids, 'valid': valid, 'readable': readable,
            'pageId': meta.get('x-page-id')}


def dependence(left, right):
    """Why two page profiles are not independent premises; empty when they are."""
    reasons = []
    if len(left['shingles'] & right['shingles']) >= NEAR_COPY * min(len(left['shingles']), len(right['shingles'])):
        reasons.append('near-copy')
    def named(page):
        return {page, page[:-3], '[[' + page[:-3].casefold(), '[[' + page[5:-3].casefold(),
                '[[' + posixpath.basename(page)[:-3].casefold()}

    if any(named(other['page']) & one['keys']
           or (isinstance(other['pageId'], str) and other['pageId'] in one['ids'])
           for one, other in ((left, right), (right, left))):
        reasons.append('declared-dependency')
    elif len(left['keys']) == 1 and left['keys'] == right['keys']:
        reasons.append('same-single-source')
    if not (left['valid'] and right['valid']):
        reasons.append('invalid-dependency-declaration')
    if not (left['readable'] and right['readable']):
        reasons.append('unreadable-frontmatter')
    return reasons


def evaluate(vault: Path, proposal) -> dict:
    """Check a parsed proposal against the live pages. Nothing from a page is printed."""
    vault = Path(vault).resolve(strict=True)
    budget = maintenance.Budget()
    loaded, visible, profiles, quotes_by_statement, statements = {}, {}, {}, [], []
    for number, statement in enumerate(proposal['statements'], 1):
        problems, failed, quotes, used = set(), [], [], set()
        for index, premise in enumerate(statement['premises'], 1):
            ref, page = premise['readRef'], premise['readRef']['page']
            if page not in loaded:
                loaded[page] = _load(vault, page, budget)
            states = _states(page, loaded[page], ref['expectedHash'])
            if {'no-search', 'withdrawn'} & set(states):
                problem = 'premise-excluded'
            elif states != ['matches']:
                problem = 'stale-premise'
            elif not loaded[page]['readable']:
                problem = 'unreadable-frontmatter'
            else:
                if page not in visible:
                    visible[page] = _visible(loaded[page]['source'])
                    profiles[page] = _profile(page, loaded[page]['meta'],
                                              visible[page][_body_start(loaded[page]['source']):])
                if ref['end'] <= len(visible[page]) and _quoted(premise['quote'], visible[page][ref['start']:ref['end']]):
                    quotes.append(premise['quote'])
                    used.add(page)
                    continue
                problem = 'quote-not-found'
            problems.add(problem)
            failed.append({'premise': index, 'problem': problem})
        if not statement['premises']:
            problems.add('no-premise')
        elif not failed:
            if facts(statement['text']) - facts('\n'.join(quotes)):
                problems.add('number-not-in-premises')
        if any(dependence(profiles[a], profiles[b]) for a in used for b in used if a < b):
            problems.add('premise-not-independent')
        quotes_by_statement.append((quotes, used))
        result = {'statement': number}
        if problems:
            result['problems'] = sorted(problems)
        else:
            result['result'] = 'supported-by-quotes'
        if failed:
            result['failedPremises'] = failed
        # What the verified quotes say that the statement leaves out. For a person to judge, not a problem.
        joined = '\n'.join(quotes)
        dropped = {'numbers': sorted(facts(joined) - facts(statement['text'])),
                   'qualifiers': sorted(qualifiers(joined) - qualifiers(statement['text']))}
        if any(dropped.values()):
            result['dropped'] = dropped
        statements.append(result)

    for page, entry in loaded.items():
        again = _load(vault, page, budget)
        if (again and again['digest']) != (entry and entry['digest']):
            raise ValueError('wiki changed during the check; check again')

    used = sorted(set().union(*(pages for _, pages in quotes_by_statement)))
    pairs = [(a, b) for i, a in enumerate(used) for b in used[i + 1:]]
    dependent = [{'pages': [a, b], 'reasons': reasons} for a, b in pairs
                 if (reasons := dependence(profiles[a], profiles[b]))]
    problems = []
    if facts(proposal['title']) - facts('\n'.join(quote for quotes, _ in quotes_by_statement for quote in quotes)):
        problems.append('title-number-not-in-premises')
    if len(dependent) == len(pairs):
        status = 'insufficient-evidence'
    elif problems or any('problems' in item for item in statements):
        status = 'unsupported'
    else:
        status = 'checkable'
    return {'kind': proposal['kind'], **label(proposal['kind']), 'status': status, 'scope': SCOPE,
            'statements': statements, 'premisePages': used, 'dependentPremises': dependent,
            **({'problems': problems} if problems else {})}


def label(kind):
    if kind == 'idea':
        return {'inference': True, 'label': 'inference, not a recorded fact'}
    return {'inference': False}


def read_proposal(vault: Path, path: str) -> dict:
    return parse(review_verify._json_file(Path(vault).resolve(), path))


def _escape(text):
    return re.sub(r'([\\`\[\]<~#])', r'\\\1', text).replace('%%', '%\\%')


def draft(vault: Path, candidate, target=None) -> str:
    """A page draft for a fresh idea. It is only returned: publication goes through the reviewed batch."""
    if target is not None:
        try:
            retrieval_reads._canonical_page(target)
        except retrieval_reads.ReadError:
            raise ValueError('--target must be a canonical vault-relative wiki Markdown path') from None
    hashes = {ref['page']: ref['expectedHash'] for ref in refs(candidate)}
    budget = maintenance.Budget()
    declared = {page: loaded['meta'].get('x-page-id')
                for page in hashes if (loaded := _load(vault, page, budget)) is not None}
    identities = {}
    if any(page_identity.valid_id(value) for value in declared.values()):
        # A duplicated ID would make `evidence premises` refuse, so only a vault-wide unique one is recorded.
        index = page_identity.IdentityIndex(maintenance.scan(vault, include_links=False)[0])
        identities = {page: value for page, value in declared.items()
                      if page_identity.valid_id(value) and index.ids.get(value) == [page]}

    def link(page):
        path = posixpath.relpath(page, posixpath.dirname(target)) if target else page.removeprefix('wiki')
        return f'[{_escape(posixpath.basename(page)[:-3])}]({url_quote(path)})'

    quoted = lambda value: json.dumps(value, ensure_ascii=False)
    lines = ['---', 'type: synthesis', f'title: {quoted(candidate["title"])}', 'status: draft',
             'x-evidence-dependencies:']
    for page in sorted(hashes):
        lines.append(f'  - page: {quoted(page)}')
        if page in identities:
            lines.append(f'    pageId: {quoted(identities[page])}')
        lines.append(f'    hash: {quoted(hashes[page])}')
    idea = candidate['kind'] == 'idea'
    notice = ('**Inference.** These statements are an idea drawn across pages, not recorded facts.' if idea
              else 'This synthesis combines the pages it cites; its statements are not verified facts.')
    lines += ['---', '', f'# {_escape(candidate["title"])}', '',
              f'> {notice} A mechanical check found each quote on its premise page. '
              'It did not decide that any statement follows.', '']
    for statement in candidate['statements']:
        cited = list(dict.fromkeys(premise['readRef']['page'] for premise in statement['premises']))
        prefix = 'Inference: ' if idea else ''
        lines.append(f'- {prefix}{_escape(statement["text"].strip())} (Premises: {", ".join(map(link, cited))})')
    return '\n'.join(lines) + '\n'


def _links(vault, paths, data, parsed):
    """Pairs of visible pages linked in either direction, and each page's outgoing targets.

    Resolution is the same as in review_pairs.pairs.
    """
    lint = maintenance.LINT
    resolver = lint._Resolver([lint._Target(p, vault / p, parsed[p]) for p in paths], 'wiki')
    outgoing, linked = defaultdict(set), set()
    for path in paths:
        if data[path].get('hidden'):
            continue
        for item in obsidian_compat._authored_links(parsed[path])[0]:
            link = item['resolver_link']
            if link.markdown_relative and link.file_part.startswith(('./', '../')):
                relative = posixpath.normpath(posixpath.join(posixpath.dirname(path), link.file_part))
                targets = resolver._exact(relative) if relative.startswith('wiki/') else []
            else:
                targets = resolver.resolve(link)
            if len(targets) == 1 and targets[0].path != path and not data[targets[0].path].get('hidden'):
                outgoing[path].add(targets[0].path)
                linked.add(tuple(sorted((path, targets[0].path))))
    return linked, outgoing


def _retired(meta):
    return (meta.get('status') == 'deprecated' or meta.get('superseded_by') not in (None, '')
            or meta.get('x-osb-recall-role') == 'archive')


def opportunities(vault: Path) -> dict:
    """Every bounded group of pages worth reading together, and the pairs refused for lack of independence."""
    vault = Path(vault).resolve(strict=True)
    paths, snapshot, budget, data, parsed = review_pairs.read_pages(vault)
    counts = {}
    for path in paths:
        page = data[path]
        if (not page['text'].strip() or _retired(page['metadata']) or review_outdated.successor(page)
                or page['metadata'].get('type') in _HUB_TYPES):
            continue
        start = page['readRef']['start']
        page['text'] = parsed[path].text[start:]
        page['readRef']['end'] = len(parsed[path].text)
        counts[path] = review_compare._terms(parsed[path].masked[start:])
    linked, outgoing = _links(vault, paths, data, parsed)

    df = Counter(term for terms in counts.values() for term in terms)
    weights, norms, postings = {}, {}, defaultdict(list)
    for path, terms in counts.items():
        all_weights = {term: (1 + math.log(tf)) * math.log((len(counts) + 1) / (df[term] + 0.5))
                       for term, tf in terms.items()}
        norms[path] = math.sqrt(math.fsum(w * w for w in all_weights.values()))
        specific = (term for term in all_weights
                    if 1 < df[term] <= MAX_TERM_PAGES and len(term) > 1 and not term.isdecimal())
        weights[path] = {term: all_weights[term]
                         for term in heapq.nsmallest(MAX_TERMS, specific, key=lambda t: (-all_weights[t], t))}
        for term in weights[path]:
            postings[term].append(path)
    common = Counter()
    for members in postings.values():
        for i, left in enumerate(members):
            common.update((left, right) if left < right else (right, left) for right in members[i + 1:])

    def score(a, b):
        return math.fsum(weights[a][t] * weights[b][t] for t in sorted(weights[a].keys() & weights[b].keys())) \
            / (norms[a] * norms[b])

    seeds = {pair: score(*pair) for pair, shared in common.items() if shared >= MIN_SHARED and pair not in linked}
    neighbours = defaultdict(set)
    for a, b in seeds:
        neighbours[a].add(b)
        neighbours[b].add(a)

    profiles = {}

    def reasons(a, b):
        for path in (a, b):
            if path not in profiles:
                profiles[path] = _profile(path, data[path]['metadata'], _visible(parsed[path].text),
                                          _strict_metadata(parsed[path].text) is not None)
        return dependence(profiles[a], profiles[b])

    groups, abstentions, used, grouped = [], [], Counter(), set()
    limit_reached = False
    for pair in sorted(seeds, key=lambda p: (-seeds[p], p)):
        if pair in grouped or any(used[path] >= MAX_GROUPS_PER_PAGE for path in pair):
            continue
        if found := reasons(*pair):
            abstentions.append((pair, found))
            continue
        if len(groups) == MAX_GROUPS:
            limit_reached = True
            break
        members = list(pair)
        shared = weights[pair[0]].keys() & weights[pair[1]].keys()
        near = (neighbours[pair[0]] | neighbours[pair[1]]) - set(pair)
        for path in sorted(near, key=lambda p: (-math.fsum(score(p, m) for m in pair), p)):
            if len(members) == MAX_GROUP:
                break
            narrowed = shared & weights[path].keys()
            if (len(narrowed) >= MIN_SHARED and used[path] < MAX_GROUPS_PER_PAGE
                    and not any(tuple(sorted((path, m))) in linked or reasons(path, m) for m in members)):
                members.append(path)
                shared = narrowed
        members.sort()
        used.update(members)
        grouped.update((a, b) for a in members for b in members if a < b)
        groups.append({
            'premises': [data[path]['readRef'] for path in members],
            'sharedTerms': sorted(shared, key=lambda t: (-weights[members[0]][t], t))[:MAX_SHARED_LISTED],
            'commonSupport': sorted(set.intersection(*(outgoing[p] for p in members)))[:MAX_SHARED_LISTED],
            'reason': REASON})
    review_pairs.verify_pages(vault, paths, snapshot, budget, data)
    return {'items': groups, 'groupLimitReached': limit_reached,
            'abstentions': [{'premises': [data[p]['readRef'] for p in pair], 'status': 'insufficient-evidence',
                             'reasons': found} for pair, found in abstentions]}


def scan(vault: Path, *, limit=None, page=None, prefix=None) -> dict:
    result = opportunities(vault)

    def matches(item):
        paths = [ref['page'] for ref in item['premises']]
        return ((page is None or page in paths)
                and (prefix is None or any(path.startswith(prefix + '/') for path in paths)))

    items = [item for item in result['items'] if matches(item)]
    abstentions = [item for item in result['abstentions'] if matches(item)]
    shown = items[:limit]
    return {'status': 'opportunities' if items else 'insufficient-evidence', 'items': shown, 'total': len(items),
            'truncated': len(shown) < len(items), 'groupLimitReached': result['groupLimitReached'],
            'abstentions': abstentions[:MAX_ABSTENTIONS], 'abstained': len(abstentions)}


def run(vault: Path, args: list[str], bounds: dict) -> dict:
    parser = _Parser(prog='review ideas', add_help=False)
    sub = parser.add_subparsers(dest='action', required=True, parser_class=_Parser)
    sub.add_parser('scan', add_help=False)
    sub.add_parser('check', add_help=False).add_argument('--proposal', required=True)
    options = parser.parse_args(args)
    if options.action == 'scan':
        return {'operation': 'review ideas scan', 'advisory': True, **scan(vault, **bounds)}
    if bounds:
        raise ValueError('--limit, --page and --prefix are only valid for scan')
    return {'operation': 'review ideas check', 'advisory': True,
            **evaluate(vault, read_proposal(vault, options.proposal))}
