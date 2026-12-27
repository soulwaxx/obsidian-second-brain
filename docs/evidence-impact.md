# Evidence impact

`obsidian-second-brain evidence impact --page wiki/topic.md --json` identifies
possible downstream review candidates when a page changes. Choose exactly one
seed: `--page`, `--page-id`, or `--source` (a ledger source ID). A seed is an
explicit user-supplied change, not a detected change. `--limit` defaults to 50
(maximum 100) and `--depth` defaults to 5 (maximum 10).

Only explicit dependency metadata participates. Traversal is reverse,
breadth-first, deterministic, and visits each page at most once; `distance` is
the shortest dependency distance, and `via` shows one deterministic edge on
that route. A cycle does not return the seed as its own dependent. The result
reports `limitTruncated` and `depthTruncated` separately. The scan is bounded to
1,000 pages and 10,000 dependencies; exceeding either cap fails instead of
returning a misleading partial graph.

A dependency with a page ID follows that ID across moves, even when its old
path has been reused. A path-only dependency follows the current path; it cannot
distinguish a replacement from the former page. Missing page paths and IDs can
still be seeds, and matching declared references are reported. When no page
carries a declared ID any more (the page was deleted or its ID removed), the
dependency also matches a seed or intermediate page by its declared path, with
`resolution: missing`, unless a page with a different ID now holds that path.
An `--page-id` seed never falls back to a path. An invalid declaration, a
duplicated declared ID, or a path-only declaration whose target page has an
invalid or duplicated ID refuses the whole report and names the declaring page. A missing source ID may also be used as a seed; no ledger check is
performed.

For page edges, `resolution` says `resolved`, `moved`, or `missing` and
`hashStatus` says `matches`, `changed`, `not-recorded`, or `unavailable`.
Hashes compare the declared raw SHA-256 against the scanned current page bytes;
a matching hash does not establish truth or freshness. Source edges have no
page hash comparison. The displayed edge on a transitive result is its last
edge, not a complete explanation of every route.

This read-only report considers only declared metadata in the scanned visible
wiki, not implicit links, historical versions, or undeclared dependencies.
Candidates are advisory: neither a changed hash nor a listed dependent asserts
invalidity or authorizes an edit. Review the underlying pages and evidence.

## Retrieval policy

A `withdrawn` seed is refused; a `no-search` seed is accepted when you select it.
Other [excluded pages](retrieval-policy.md) are never listed and are not
traversed, so a page that depends on the seed only through one is not listed
either. The result then has `truncated: true` and `policyOmitted: true`.
`--source` never selects a page, so both kinds are left out.
