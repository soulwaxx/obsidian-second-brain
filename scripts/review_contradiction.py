"""Conservative, offline contradiction hints for two current passages.

This is deliberately not a natural-language inference engine. See
``docs/review-contradiction.md`` for the accepted sentence forms.
"""
from __future__ import annotations

from decimal import Decimal
import re

# Match the entire assertion: qualifiers outside the subject must not disappear.
_SENTENCE = re.compile(
    r"\s*(?:the\s+)?(?P<subject>[a-z][a-z-]*(?:[ \t]+[a-z][a-z-]*){0,3})\s+is\s+"
    r"(?:(?P<negative>not)\s+)?"
    r"(?:(?P<number>[0-9]+(?:\.[0-9]+)?)(?:\s+(?P<unit>[a-z]+))?"
    r"|(?P<state>[a-z][a-z-]*))\s*\.?\s*",
    re.IGNORECASE | re.ASCII,
)
_AMBIGUOUS = frozenset({
    "a", "all", "an", "any", "each", "everything", "everyone", "he", "her",
    "here", "i", "it", "its", "many", "most", "no", "none", "nothing",
    "one", "other", "our", "she", "some", "that", "the", "their", "them",
    "there", "these", "they", "this", "those", "we", "what", "who", "you",
})
# Words that make a subject a quantified, relative, or qualified phrase rather
# than an unambiguous name. This is intentionally not a general English parser.
_SUBJECT_FORBIDDEN = _AMBIGUOUS | {
    "after", "and", "another", "before", "both", "by", "during", "either",
    "every", "except", "few", "for", "from", "if",
    "in", "may", "might", "multiple", "neither", "never", "not", "of", "on",
    "only", "or", "other",
    "per", "several", "sometimes", "than", "to", "unless", "until", "when", "where",
    "which", "while", "with", "without",
}
_HEADING = re.compile(r"^(#{1,6})[ \t]+([a-z0-9][a-z0-9 -]*)[ \t]*$", re.IGNORECASE | re.ASCII)

# These words do not express a standalone state, and can conceal quantification.
_NON_STATES = _AMBIGUOUS | {"also", "always", "never", "not", "only", "sometimes"}


def _claim(text: str):
    lines = text.strip().splitlines()
    headings = []
    index = 0
    while index < len(lines):
        heading = _HEADING.fullmatch(lines[index])
        if not heading:
            break
        headings.append((len(heading[1]), " ".join(heading[2].lower().split())))
        index += 1
        while index < len(lines) and not lines[index].strip():
            index += 1
    match = _SENTENCE.fullmatch("\n".join(lines[index:]))
    if not match:
        return None
    subject = " ".join(match["subject"].lower().split())
    state = match["state"]
    if any(word in _SUBJECT_FORBIDDEN for word in subject.split()) or (state and state.lower() in _NON_STATES):
        return None
    if match["number"] is not None:
        # Negated quantities do not assert an alternative quantity.
        if match["negative"]:
            return None
        return (subject, "number", (Decimal(match["number"]), (match["unit"] or "").lower()), False, tuple(headings))
    return (subject, "state", state.lower(), bool(match["negative"]), tuple(headings))


def suggest(left: dict, right: dict) -> str | None:
    """Return a fixed advisory reason for a narrowly matched conflict, or None."""
    a, b = _claim(left["text"]), _claim(right["text"])
    if a is None or b is None or a[:2] != b[:2] or a[4] != b[4]:
        return None
    if a[1] == "state" and a[2] == b[2] and a[3] != b[3]:
        return "Same subject and state with opposing polarity"
    if a[1] == "number" and a[2][1] == b[2][1] and a[2][0] != b[2][0]:
        return "Same subject and unit with differing numbers"
    return None
