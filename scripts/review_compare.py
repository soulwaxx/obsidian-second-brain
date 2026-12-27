"""Nearest pages by whole-page wording: pairs to compare by hand, not judgments."""
from __future__ import annotations

from collections import Counter, defaultdict
import heapq
import math
from pathlib import Path

import retrieval_tokenizer
import review_pairs
import review_relationship

NEIGHBOURS = 2
# Resource bounds, the same sizes as pair selection. A word on more than
# MAX_POSTING pages links no pages; each page keeps its MAX_TERMS heaviest
# words that another page also uses.
MAX_TERMS = 128
MAX_POSTING = 64
# One shared word is coincidence, the same floor as relationship suggestions.
MIN_SHARED = 2
REASON = 'These pages are close in wording; compare them for repeated or conflicting content.'
# Function words and the leftovers of link destinations are not topical wording.
_STOP = review_pairs._STOP | review_relationship._STOPWORDS | frozenset('''
all am an any can cannot did do done each few had has he her here his how if its
may me might must my nor off once one only our out own shall she so still them
then too up us we who whom why you yet
http https www com md
'''.split())


def _stem(word):
    """Strip common English inflections so that their forms match."""
    if len(word) > 4 and word.endswith('ies'):
        return word[:-3] + 'y'
    if len(word) > 5 and word.endswith('ing'):
        word = word[:-3]
    elif len(word) > 4 and word.endswith('ed'):
        word = word[:-2]
    elif len(word) > 3 and word.endswith('s') and not word.endswith('ss'):
        word = word[:-1]
    return word[:-1] if len(word) > 3 and word.endswith('e') else word


def _terms(prose):
    return Counter(_stem(token) for token in retrieval_tokenizer.tokens(prose)
                   if len(token) > 1 and token not in _STOP)


def nearest(documents):
    """Map each chosen ``(path, path)`` pair to its similarity.

    ``documents`` maps a path to its term counts. A page chooses at most
    NEIGHBOURS others, so a pair may come from either side. The similarity is
    the TF-IDF cosine over indexed terms: the bounds can only lower it.
    """
    df = Counter(term for counts in documents.values() for term in counts)
    vectors, postings = {}, defaultdict(list)
    for path in sorted(documents):
        weights = {term: (1 + math.log(tf)) * math.log((len(documents) + 1) / (df[term] + 0.5))
                   for term, tf in documents[path].items()}
        norm = math.sqrt(math.fsum(w * w for w in weights.values()))
        shared = (term for term in weights if 1 < df[term] <= MAX_POSTING)
        # Sorted by term so that both sides of a pair add the same floats in the same order.
        vectors[path] = [(term, weights[term] / norm)
                         for term in sorted(heapq.nsmallest(MAX_TERMS, shared, key=lambda t: (-weights[t], t)))]
        for term, weight in vectors[path]:
            postings[term].append((path, weight))
    chosen = {}
    for path, vector in vectors.items():
        scores, words = defaultdict(float), Counter()
        for term, weight in vector:
            for other, other_weight in postings[term]:
                if other != path:
                    scores[other] += weight * other_weight
                    # Dates and counts alone are not shared wording.
                    words[other] += not term.isdecimal()
        close = (other for other in scores if words[other] >= MIN_SHARED)
        for other in heapq.nsmallest(NEIGHBOURS, close, key=lambda o: (-scores[o], o)):
            chosen[tuple(sorted((path, other)))] = scores[other]
    return chosen


def pairs(vault: Path, *, stats: dict | None = None) -> list[tuple[dict, dict]]:
    """Return each page paired with its nearest pages, or raise ValueError.

    Unlike other review kinds, the evidence reference covers the whole current
    body, because that is the text compared. Code examples and HTML comments
    are inside the reference but do not count. A ``stats`` dictionary receives
    the similarity of each pair as ``usefulness``.
    """
    vault = Path(vault).resolve(strict=True)
    paths, snapshot, budget, data, parsed = review_pairs.read_pages(vault)
    documents = {}
    for path in paths:
        page = data[path]
        if not page['text'].strip():
            continue
        start = page['readRef']['start']
        page['text'] = parsed[path].text[start:]
        page['readRef']['end'] = len(parsed[path].text)
        documents[path] = _terms(parsed[path].masked[start:])
    chosen = nearest(documents)
    review_pairs.verify_pages(vault, paths, snapshot, budget, data)
    if stats is not None:
        stats['usefulness'] = chosen
        stats['pairLimitReached'] = False
    return [(data[left], data[right]) for left, right in sorted(chosen)]
