# Optional page identity

`x-page-id` is an optional frontmatter string, independent of the page's path,
title, and contents. An ID is 1–128 ASCII characters: the first must be a
letter or digit, and the rest may also contain `.`, `_`, or `-`. IDs are
case-sensitive and must be unique across the scanned wiki. The package does
not assign IDs, infer them from names, or rewrite pages or dependencies.
Checked page writes refuse a malformed ID but do not check uniqueness;
[maintenance](maintenance.md#page-ids-and-evidence-dependencies) reports both.

## Look up a page

```sh
obsidian-second-brain evidence identity --page wiki/projects/example.md --json
obsidian-second-brain evidence identity --page-id project-123 --json
# An explicit ID wins over an old path, even if another page now uses it.
obsidian-second-brain evidence identity --page wiki/projects/old.md --page-id project-123 --json
# To select a different vault, add --vault /path/to/vault.
```

This is a read-only CLI operation. It scans the visible wiki pages and reports
current identity evidence as JSON. A page argument must be a canonical,
visible vault-relative wiki Markdown path. When both arguments are provided,
the ID is authoritative; the path must still be syntactically valid. An
absent ID never falls back to the path. Looking up an unassigned page by path
returns that path, not an invented ID. Invalid arguments, invalid IDs on a
selected page, and duplicate selected IDs are errors rather than guesses.
Unrelated invalid IDs do not prevent looking up other pages. The CLI refuses
the lookup if scanned frontmatter is malformed; repair it before retrying.

The report contains `status` (`resolved` or `missing`), `page`, `pageId`, and
`contentHash`. A resolved page's content hash is raw lowercase SHA-256 hex.
Missing results have null `page` and `contentHash`; `pageId` retains the
requested ID, or is null for a path-only lookup. A resolved unassigned page
has null `pageId`. For example:

```json
{"status":"resolved","page":"wiki/projects/example.md","pageId":"project-123","contentHash":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"}
```

The report is current snapshot evidence, not a history store. An external
history system can retain an explicit ID and use it to look up the current
path after a rename, while treating the hash as a content version, not an
identity. A path-only record cannot establish continuity across renames, and
a reused ID can misattribute history. The lookup does not rewrite dependencies
or follow historical paths automatically.

A `withdrawn` page ([retrieval policy](retrieval-policy.md)) is refused, by path
or ID. A `no-search` page is reported when you select it. IDs of excluded pages
still count for uniqueness. The ID of a withdrawn page whose frontmatter cannot
be parsed is not known.

## Migration and rollback

Adopt IDs deliberately through the normal reviewed wiki write workflow: choose
new unique IDs, check the entire intended scope for collisions, record the
mapping externally, and preserve each ID on moves. Do not copy an ID onto a
second page or recycle retired IDs. Resolve duplicate or invalid metadata
before relying on that ID; the lookup refuses ambiguity rather than selecting
a winner. Scope is the visible pages in the scan, not other vaults, hidden
pages, or historical snapshots; uniqueness across those is the operator's
responsibility.

Direct Python callers using `maintenance.scan` and `page_identity` do not get
the CLI's malformed-frontmatter refusal: `maintenance.scan` supplies an empty
metadata mapping when frontmatter cannot be parsed, so those calls cannot
detect IDs hidden by malformed frontmatter. Validate and repair source pages
before using direct calls as a uniqueness audit.

To roll back adoption, restore the reviewed original frontmatter using the
normal write workflow and retain the mapping/history separately. Once an ID is
removed, lookup by that ID returns missing; it does not infer a replacement
from the old name or history. Rollback and migration are not automated. A
scan is a snapshot: run the lookup again after changes and do not treat a report
as proof that files have remained unchanged since it was produced.
