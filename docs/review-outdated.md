# Outdated-pair review signals

When integrated into the CLI's explicit opt-in review, this scorer offers
**advisory candidates**, not findings that content is invalid. The outdated scorer is offline and read-only; it does
not change wiki pages or decide what is true. A person should inspect both
current evidence passages and their surrounding context before deciding whether
anything needs attention. A missing candidate does not establish freshness.

A pair is suggested when one page's `superseded_by` explicitly names the other
using a direct wiki-rooted or source-relative Markdown path, or when a page
marked `status: deprecated` links to the other page. The latter is a weaker
relatedness signal: the link need not point to a replacement. Successor matching
is deliberately literal and conservative; ambiguous links, anchors, encoded
paths and non-page targets can be missed. Dates, age, similar wording, and
supersession language alone do not produce an outdated suggestion. Links are
page-wide while evidence is passage-level, so the passages may not explain the
relationship; review the whole pages as needed.

The integration supplies `review_outdated.suggest(left, right)` with current
passages, metadata, canonical page paths and page-wide canonical links. It
returns one fixed reason or `None`, without I/O or modifying its inputs. This
module does not expose a CLI by itself.

`review_outdated.successor(source)` exposes the same conservative declaration
resolution for pair generation. It returns a canonical `wiki/...md` path or
`None`, without opening the vault or checking that the target exists. Callers
must match the result against their eligible page inventory; a returned path is
not evidence of an existing page or an accepted replacement.
