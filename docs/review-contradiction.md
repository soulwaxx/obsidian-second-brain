# Contradiction candidate heuristic

The CLI review workflow is explicit opt-in, offline and advisory. A candidate is
not a factual determination or permission to edit a wiki. Review both current
passages and their context; no candidate does not mean there is no contradiction.
The scorer reads only the two supplied passage strings and writes nothing.

`review_contradiction.suggest(left, right)` returns a fixed short reason or
`None`. Each argument is a passage dictionary from `review_pairs.pairs`;
only `text` is inspected. Matching is case-insensitive and symmetric. Each
passage must contain a single plain English sentence, optionally ending in a
period, with zero or more preceding ATX headings such as `# Configuration`.
The headings must match in text and level on both sides; a heading on only one
side also causes abstention. Heading text is limited to letters, digits, spaces
and hyphens. The accepted sentence forms are (an optional `the` may precede the
subject):

- `The web service is enabled.` / `The web service is not enabled.`: identical
  subject and one-word state, with opposite polarity.
- `The retry timeout is 10 seconds.` / `The retry timeout is 20 seconds.`:
  identical subject and unit, both affirmative, with different decimal values.
  An absent unit matches only another absent unit; equivalent decimal values
  do not differ.

Subjects contain one to four words and reject common pronouns, quantifiers,
conjunctions and scope qualifiers. The narrow grammar abstains on additional
text, multiword states, differing heading context or units, negated numbers and
many ambiguous phrases. It does not resolve synonyms, grammar, temporal or
geographical scope, or distinguish all ambiguous words. Even exact matches can
refer to different entities or contexts; a person must inspect the evidence.
The caller owns candidate construction and read references, not this scorer.
