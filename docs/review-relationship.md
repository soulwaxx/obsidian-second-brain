# Missing-link review suggestions

`scripts/review_relationship.py` provides `suggest(left, right)` for the
explicit, CLI-only review workflow. It does not read or write a vault, contact a
service, or run on its own. Each argument is a pair-provider record with
`page`, current passage `text`, `links` (canonical paths linked anywhere in the
entire page), and `passageLinks` (unambiguously resolved canonical body targets
within the evidence passage), and `prose` (that passage with examples and HTML
comments masked). It returns a short fixed advisory reason or `None`. A missing
`passageLinks` field supplies no link-based positive evidence; when `prose` is
absent the vocabulary check falls back to `text`. Provider records include
`prose`; the fallback cannot exclude hidden material from older callers.

The heuristic suggests a possible link only for distinct pages with no link in
either direction, and either:

- at least two shared `passageLinks` targets; or
- at least two shared, case-folded passage words of five or more letters,
  using the masked `prose` and excluding common words and wiki boilerplate.
  Lines containing wikilinks or
  inline Markdown links are excluded from this vocabulary check, so link text
  and destinations cannot substitute for independently grounded targets.

A single common hub is not enough. Whole-page links alone, links outside the
passage and ambiguous links do not establish the link-based signal; resolution
is the pair provider's responsibility. The vocabulary rule counts distinct
words, not repetitions. The heuristic ignores metadata and does not infer a
typed `x-osb-relationships` declaration.

The original hash-bound read references still point to the unmasked current
passages; masking changes scoring, not the evidence presented for review.

These signals are not proof of a relationship and can produce false positives;
synonyms, short terms, other languages, links on excluded vocabulary lines, and
related material outside the selected passages can be missed. Review both
current evidence passages and the full pages before deciding whether any link
is appropriate. A suggestion is not a factual claim, an instruction to edit, or
authorization for a wiki write. Existing typed relationship advisories are
documented separately in `maintenance-relationships.md`.
