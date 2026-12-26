# Consolidation candidate detection

`scripts/maintenance_consolidation.py` provides a pure `findings(pages)` iterator
for a caller that has already loaded wiki pages. It reads no files, runs no Git,
and makes no edits. It is an advisory component, not a maintenance command or
an automatic rewrite. Input keys are vault-relative `wiki/...md` paths; each
value contains `text`, frontmatter-free `body`, `meta`, `links`, and `missing`.
Findings contain only `page`, `type`, `severity`, `code`, and `message`.
Messages are fixed, bounded advisories and never include page content. Output is
ordered by path, then by the signal order below.

The following independent heuristics operate on body prose, excluding fenced and
indented code, including inside Markdown containers, inline code spans, and
HTML comments, using `markdown-it-py`
(the package runtime dependency). They are review prompts, not evidence that a
page is wrong. The public `mask_examples(body)` helper replaces those examples
with spaces while preserving line breaks and character offsets; an unclosed
comment is masked through the end of the body. Escaped comment openers are
neutralized without masking subsequent prose, and unmatched backtick runs stay
text. Masked characters do not count toward page length.

Signals:

- `long-page` (info): at least 30,000 prose characters, counting each actual unmasked
  line ending as one character (CRLF, CR and LF are normalized). Masked-only
  lines do not count.
- `repeated-headings` (info): the same case-insensitive, whitespace-normalized
  ATX heading at the same level occurs at least three times.
- `dated-updates` (warning): at least three distinct valid ISO dates in ATX
  headings consisting of a date or containing update/revision/change wording.
- `historical-density` (info): at least three history-related or dated-update
  headings, at least 12 nonblank prose lines, and at least half of those lines
  in historical sections. A section ends at a heading of equal or higher level.

Review candidates in context. Prefer consolidating current information rather
than appending update sections indefinitely, and preserve useful history and
provenance. Long reference material, repeated headings, and historical records
can be intentional; code exclusion and conservative thresholds reduce but do
not eliminate false positives. Setext headings, non-ISO dates, and other
historical wording are not recognized, so absence of findings is not a clean
bill of health. No recommendation authorizes an edit.
