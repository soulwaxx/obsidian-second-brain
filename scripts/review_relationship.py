"""Suggest a possible missing link from shared passage vocabulary; no I/O."""

import re

# Common prose and wiki boilerplate are not useful topical evidence.
_STOPWORDS = frozenset("""
about after again against also among another because been before being between
both could does each from have into more most other over same should some such
than that their them then there these they this those through under using very
were what when where which while will with would your page pages wiki note notes
source sources related reference references project projects status current
information include includes including based used use review link links
""".split())
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)
_REASON = "Passages share topical vocabulary but neither page links to the other."
_LINK_REASON = "Passages link to at least two shared canonical pages."


def _terms(text):
    # Link destinations and labels are not independent topical evidence: an
    # ambiguous link or a lone hub must not trigger the vocabulary rule.
    text = "\n".join(line for line in text.splitlines()
                     if "[[" not in line and "](" not in line)
    return {word for word in _WORD.findall(text.casefold())
            if len(word) >= 5 and word not in _STOPWORDS}


def suggest(left, right):
    """Return a fixed advisory reason for an unlinked, topically overlapping pair."""
    if (left["page"] == right["page"] or right["page"] in left["links"]
            or left["page"] in right["links"]):
        return None
    if len(left.get("passageLinks", set()) & right.get("passageLinks", set())) >= 2:
        return _LINK_REASON
    if len(_terms(left.get("prose", left["text"])) &
           _terms(right.get("prose", right["text"]))) >= 2:
        return _REASON
    return None
