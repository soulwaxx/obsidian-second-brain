# Explicit relationship advisories

Relationship checking is opt-in. Add `x-osb-relationships` to a page's YAML
frontmatter as a list of mappings, each with exactly `type` and `target`:

```yaml
x-osb-relationships:
  - type: broader
    target: wiki/topics/parent.md
  - type: references
    target: wiki/evidence.md
```

Targets are exact, case-sensitive vault-relative `wiki/...md` paths in the
supplied page set, not wikilinks, aliases, fragments, relative paths or URLs.
The Markdown extension may use any case, but the complete target must match
the visible path exactly (for example, `wiki/B.MD` is not `wiki/b.md`).
The supported vocabulary is deliberately small:

| Type | Meaning from this page to target | Explicit inverse on target |
| --- | --- | --- |
| `broader` | target is broader than this page | `narrower` |
| `narrower` | target is narrower than this page | `broader` |
| `related` | pages are related | `related` |
| `references` | this page references the target | none |

For example, the parent in the example would declare `narrower` targeting the
original page. Ordinary Markdown or Obsidian links neither declare a type nor
satisfy an inverse; no relationship is inferred from them. An undeclared inverse
is an advisory to review, not proof the pages are inconsistent. `references`
is asymmetric and does not require a reciprocal declaration.

`scripts/maintenance_relationships.py` exports the pure `findings(pages)`
iterator. It checks metadata shape, unknown types, invalid or absent targets,
and missing explicit inverses among the supplied pages. A target outside that
set is reported as missing, not checked for an inverse; a partial page set can
therefore produce misleading advisories. Duplicate declarations are treated as
one edge. Each page has at most one warning per code (five codes maximum),
with fixed content-free messages; findings do not include relationship values.
No pages are read or written by this module. This module is not itself a CLI
or automatic maintenance integration.

In the maintenance report, the inverse of a relationship to a `no-search` or
`withdrawn` page is not checked, and such a target is not reported as missing.
See [retrieval policy](maintenance.md#retrieval-policy).
