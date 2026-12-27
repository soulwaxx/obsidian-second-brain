# Evidence explanation

`evidence_explain.explain(vault, records, pages, hashes, *, page, limit=50)`
returns a JSON-compatible, read-only explanation of one scanned wiki page.
It describes **recorded** evidence, not whether a claim is true, whether a
source is reliable, or whether a review or reconciliation verified either.
The caller supplies a `Path` vault, a ledger dictionary keyed by record ID,
the page mapping from `maintenance.scan(vault, include_links=False)`, a
mapping of page paths to that scan's raw SHA-256 hex digests, and a resolved
page path. It must load the ledger safely and surface any ledger-load errors
or invalid-record diagnostics itself; an absent record here cannot distinguish
an incomplete ledger from an actually absent record. Page and ledger snapshots
are not atomic together.

The result includes the selected page hash and declared status, followed by
ordered items: linked claims and their support and contradiction references,
page source references, and the latest declared reconciliation for each
page/asset baseline. A missing claim, source, asset, or observation is named;
a reconciliation's page hash is compared to the supplied scan hash. Only the
latest baseline entry is examined, and source contents or current external
assets are not checked. A changed page hash is not by itself proof of a
problem. Page source states use the existing evidence report reference rules,
including the root index OKF version: legacy string sources are invalid in
0.3 and unchecked in earlier or undeclared bundles. A source whose ID does
not match its locator and hash is marked `invalid-source-identity` on claim
evidence and page references, or listed in reconciliation issues. The root
index is read separately from the page and ledger snapshots.
A recorded contradiction is not an adjudicated conflict. Empty categories are
reported as no records, not as evidence that nothing exists elsewhere.

`limit` is an integer from 1 to 100 and bounds the **total** number of items,
including claim evidence edges and empty-category markers. Items are emitted in
the order above (baselines sorted by ID); `truncated: true` means later items
were omitted, not that they do not exist. Support rows precede contradiction
rows, so check a claim's `relationCounts` when truncated. Text fields are capped at 1000
characters; `clippedFields` on an object names each field clipped there,
independently of item truncation. Clipped statements or uncertainty may omit
important qualifications. Input errors raise `ValueError`. The scan and ledger loading happen
outside this function and retain their own limits and safety requirements.

## CLI

```sh
obsidian-second-brain evidence explain --page wiki/projects/example.md --limit 50 --json
obsidian-second-brain evidence explain --page-id project-123 --limit 50 --json
# Select a different vault with --vault /path/to/vault.
```

Page IDs must be explicitly assigned and unique; when both selectors are
provided the ID is authoritative. The command refuses missing or ambiguous
pages and unsafe or invalid ledger records. It scans the visible wiki and
rechecks its page and ledger snapshots before returning. It does not check
external source content or establish factual truth.
