# Explicit evidence dependencies

A wiki page can declare what its evidence depends on in optional frontmatter:

```yaml
x-evidence-dependencies:
  - page: wiki/research/observation.md
    pageId: observation-1
    hash: 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
  - source: source-0123456789abcdef01234567
```

Each entry is either a `page` with optional `pageId` and `hash`, or a `source`
only. Pages are canonical, visible vault-relative wiki Markdown paths, excluding
reserved index, log and plan pages. IDs use the same syntax as [`x-page-id`](page-identity.md);
source IDs use the ledger's `source-` plus 24 lowercase hexadecimal digits.
The optional hash is the raw 64 lowercase hexadecimal SHA-256 of the referenced
page bytes, without a `sha256:` prefix. At most 100 entries are accepted;
repeated paths, page IDs or source IDs, unknown fields, and malformed values
are rejected. Path length and depth are bounded by the wiki catalog limits.
Parsing checks syntax only: it does not prove that a page or ledger record exists,
that an ID or hash matches, or that a dependency is accurate or complete.
Checked page writes refuse a malformed declaration. One written another way stops
impact, neighbors and premises until it is repaired; [maintenance](maintenance.md#page-ids-and-evidence-dependencies)
names the page.

These are **evidence** edges, not ordinary wiki links, generated navigation,
`related` metadata, or implied by citation text. A link does not create an
edge, and a declaration does not prove support, contradiction, truth or the
need for an edit. Impact analysis starts with an explicitly selected changed
page, page ID, or source (`evidence impact --page`, `--page-id`, or `--source`);
it cannot discover undeclared relationships. See the [evidence impact guide](evidence-impact.md)
for traversal and CLI usage.

## Migration and rollback

Older vaults need no migration: absent metadata means no declared dependencies,
not that the page has none. Add declarations only after reviewing the actual
relationship, target identity, and optional byte hash; do not generate them
from navigation. Use the normal reviewed wiki write workflow. Removing the field
rolls back the declaration without changing pages or ledger records it names;
an older version may ignore this extension, so retain a backup and do not treat
its silence as evidence of no impact. No automatic vault rewrite or backfill is
performed by this parser.

A declared premise that is `withdrawn` or `no-search` is reported by
[premises](evidence-premises.md) under that name, not as `missing`. See
[retrieval policy](retrieval-policy.md).
