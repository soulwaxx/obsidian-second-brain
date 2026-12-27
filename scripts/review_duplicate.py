"""Conservative, offline lexical hints for passage pairs; not a fact check."""

import re


_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_NUMBER = re.compile(r"[+\-−]?\d+(?:[.,:/-]\d+)*%?")
_NEGATION = re.compile(
    r"\b(?:no|not|never|neither|nor|none|without|cannot|can't|won't|"
    r"isn't|aren't|wasn't|weren't|doesn't|don't|didn't|hasn't|haven't|"
    r"hadn't|shouldn't|wouldn't|couldn't|mustn't)\b|\w+n['’]t\b", re.I
)
_BOILERPLATE = re.compile(
    r"\b(?:all rights reserved|terms and conditions|privacy policy|"
    r"generated automatically|automatically generated|lorem ipsum|"
    r"template|copyright)\b", re.I
)
# Articles alone can vary. Other small words, including qualifiers, are material.
_ARTICLES = frozenset({'a', 'an', 'the'})
_COMMON = frozenset({'a', 'an', 'the', 'and', 'or', 'of', 'to', 'in', 'on',
                     'for', 'with', 'is', 'are', 'was', 'were', 'as', 'by',
                     'at', 'from', 'this', 'that', 'it', 'be', 'will'})
_REASON = 'Passages have closely matching wording; review for overlap.'


def suggest(left, right):
    """Return a fixed advisory reason or None for two current passage dicts.

    This is deliberately high precision and can miss genuine duplicates.
    """
    if left['page'] == right['page']:
        return None
    a, b = left['text'], right['text']
    if not (a and b) or max(len(a), len(b)) > 4000:
        return None
    # Avoid scoring examples, markup-heavy passages, and comparison operators.
    if any(marker in text for text in (a, b) for marker in ('```', '~~~', '`', '<', '>', '=', '<!--')):
        return None
    a, b = a.casefold().replace('’', "'"), b.casefold().replace('’', "'")
    if _NEGATION.search(a) or _NEGATION.search(b) or _BOILERPLATE.search(a) or _BOILERPLATE.search(b):
        return None
    if _NUMBER.findall(a) != _NUMBER.findall(b):
        return None
    words_a, words_b = _WORD.findall(a), _WORD.findall(b)
    if min(len(words_a), len(words_b)) < 12:
        return None
    content_a = [word for word in words_a if word not in _ARTICLES]
    content_b = [word for word in words_b if word not in _ARTICLES]
    if content_a != content_b:
        return None
    distinctive = {word for word in content_a if len(word) >= 4 and word not in _COMMON and not word.isdecimal()}
    if len(distinctive) < 6 or len(set(content_a)) * 2 < len(content_a):
        return None
    return _REASON
