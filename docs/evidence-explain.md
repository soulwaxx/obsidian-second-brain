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

A `withdrawn` page is refused and a `no-search` page is explained when you select
it ([retrieval policy](retrieval-policy.md)). Ledger claims, sources and
locators are shown as recorded. A `resource` that names a withdrawn page keeps
its ordinary reference state; nothing is read from that page.

`evidence-report` leaves out `no-search` and `withdrawn` pages, their baselines
in `baselines`, and sets `policyOmitted: true`. `ledgerSummary` still counts all
ledger records, and `sources`, `claims`, `assets` and `observations` are ledger
records that are still listed.

## Reference states

`evidence explain` and `evidence-report` give each `resource` and
`sources[].resource` the same state, resolved from the citing page by link
lint's path-field rule (OKF §6; "Path fields" in
`skills/wiki/references/frontmatter.md`): a URI scheme is external, a leading
`/` starts at the bundle root `wiki/`, and any other path starts at the page's
directory. Under a 0.2 or undeclared bundle a bare value that fails there may
still resolve from the bundle root (§12.1). `#fragment`, percent-encoding and
the case-insensitive name match behave as in lint. `..` is applied to the text
of the path, never by the filesystem, and no symlink is followed.

| State | Meaning |
| --- | --- |
| `resolved-in-vault` | A regular file or a directory is there. |
| `missing` | A valid path with no target, also under 0.2 or undeclared, where lint does not report it. |
| `unsafe-or-unresolved` | Not opened or not usable: the path leaves the bundle, contains a dot-path or a NUL, or meets a symlink, a special file or an unreadable directory. |
| `external-unchecked` | A URI (including `//host/...`), or a `sources[].resource` scope descriptor: nothing resolves and it contains whitespace, or has neither a slash nor a suffix. A top-level `resource` is never a descriptor. |
| `unresolved` | Nothing is left before `#` or `?`. |

`resolved-in-vault` says only that something exists at that path. Existence is
not evidence of truth.

Two vault-relative prefixes are also accepted in every bundle version.
`.raw/...` is checked in the vault's `.raw/`. `wiki/...` is read as
vault-relative first; only when that names nothing is it read by the rule
above, so the vault-relative meaning wins when both targets exist. Lint does not
know the `wiki/` prefix and can report such a value as a dead link under 0.3;
write `/...` in new pages. Both prefixes match exact names as the filesystem
does and also try the percent-decoded spelling.

Other differences from lint: the reports accept an empty directory and files
under `node_modules/` or `__pycache__/`, which lint does not index, and name a
symlink `unsafe-or-unresolved` where lint sees no target.

Earlier releases ignored the citing page: `./`, `../` and `/` values were
`unsafe-or-unresolved`, bare values were `external-unchecked`, and `wiki/` or
`.raw/` directories were `unsafe-or-unresolved`. Page `issues`, and
`resourceState` and `referenced-resource-*` on ledger-backed references, change
with them. A ledger locator is still compared with `resource` as written
(`ledger-resource-mismatch`), but a bare or relative one is now also looked up
as a path, so it can report `referenced-resource-missing`.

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
