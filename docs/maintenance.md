# Maintenance report

`obsidian-second-brain maintenance` is a read-only, advisory CLI report. It scans visible wiki pages directly; it does not use a retrieval cache or take findings or freshness from generated indexes, and never changes vault data. It requires PyYAML and `markdown-it-py` (install the package's `requirements.txt`). Select the vault with `--vault`, `OBSIDIAN_VAULT_PATH`, or the integration config, in that order. An invalid selected config is refused.

```sh
obsidian-second-brain maintenance --json --limit 20
obsidian-second-brain maintenance --scope wiki/concepts --type consolidation --severity warning
obsidian-second-brain maintenance --page wiki/concepts/example.md
obsidian-second-brain maintenance --json --limit 20 --offset 20 --expected-snapshot SNAPSHOT
```

Filters combine with AND: `--page` is an exact vault-relative page, `--scope` a canonical directory prefix, `--type` is `consolidation`, `hub`, `relationship`, or `evidence`, and `--severity` is `info` or `warning`. Results are sorted deterministically. JSON reports `findings`, `total`, `snapshot` and a `continuation` with the next offset and expected snapshot. Keep the same filters when continuing. The snapshot binds the vault, source contents, filters and findings; any change refuses the continuation rather than returning a mixed report. Start over after a change. Limit is 1–100 (default 10).

The scan refuses rather than returning partial results above 1,000 pages, 256 KiB per page, 16 MiB total source reads (including verification), 10,000 findings, or the catalog's directory and path limits. Hidden, reserved, ambiguous, symlinked and hardlinked pages are not visible. Link targets are visible Markdown pages and [verified generated indexes](#links-to-generated-indexes): attachments and other unavailable targets are counted as unresolved, so hub findings require human review. Neither a clean report nor a missing finding proves a wiki is healthy.

## Retrieval policy

The report applies each page's [`x-osb-retrieval`](retrieval-policy.md) declaration. `no-recall` changes nothing.

- A `withdrawn` page has no findings, also with `--page`; the result is empty, not an error.
- A `no-search` page has findings only when `--page` names it exactly. `--scope` and the unfiltered report leave it out.
- A link or relationship to either is not a missing reference. The target is not freshness evidence for the linking hub, and its missing inverse relationship is not reported.
- A page whose declaration or frontmatter cannot be understood counts as withdrawn and does not refuse the scan.

An empty result for an excluded page does not mean it has no problems. A policy change changes the page bytes, so it makes a continuation stale.

## Links to generated indexes

A hub link to a generated `index.md` under `wiki/` is not a missing reference when the index is verified. The link must resolve to exactly one target by the same rules as other links (so `[[index]]` means `wiki/index.md` when that exists and is ambiguous between several nested indexes when it does not), including directory links ending in `/`. A Markdown link must also name that exact path, from the hub's folder or, with a leading `/` or `wiki/`, from the wiki root: a missing `topics/index.md` is not satisfied by `archive/topics/index.md` or by the root index. Only `index.md` files under `wiki/` are considered. Verification needs all of:

- the canonical name `index.md`, opened without a symlinked component, as a regular file without hardlink, case or Unicode-normalization aliases, no larger than 256 KiB;
- the generated marker that `sync.py` writes;
- the package's ownership evidence for those exact bytes: the postimage recorded in the generated-index ownership journal (in `.git/`, `.vault-meta/` or, for `external` and `none`, the state folder), or, except for `external` and `none`, bytes equal to the tracked file at `HEAD`, read with read-only Git commands.

A marker alone is not evidence. Committed bytes show that the generator may own the file under the sync rules, not that `sync.py` produced them: a marked index that was edited by hand and then committed is accepted. Without the journal (a copy on another device, or a fresh clone before the index is committed or in a vault below another repository's root) the link stays `hub-missing-references`, even if the file was generated. `sync.py` records an index that is identical to what it would generate; see [recovering ownership](setup.md#recover-generated-index-ownership-on-a-second-device) for others. Verification does not check that the listing is current.

A verified index is not a page: it gets no findings, is absent from the hub's links and never affects freshness. Its bytes count toward the 16 MiB source limit, and it is read again before publishing; a change to it, or an added or removed `index.md`, refuses the report.

## Page IDs and evidence dependencies

Findings of type `evidence` name pages whose metadata the `evidence` reports refuse:

| Code | Meaning |
| --- | --- |
| `evidence-invalid-dependencies` | [`x-evidence-dependencies`](evidence-dependencies.md) is malformed. `evidence impact`, `neighbors` and `premises` refuse every report until it is repaired. |
| `evidence-invalid-page-id` | [`x-page-id`](page-identity.md) is malformed. |
| `evidence-duplicate-page-id` | Another page declares the same `x-page-id`. Excluded pages count, but are not named. |

Page writes refuse the two malformed forms. They can still exist in pages written before that check, or by Obsidian, a shell or a sync tool. A write does not check that an ID is unique.

See the [consolidation](maintenance-consolidation.md), [hub](maintenance-hubs.md), and [relationship](maintenance-relationships.md) heuristics and the separate [autofix guide](maintenance-autofix.md). The report does not apply fixes. The separate `okf-upgrade` command handles version migration.

Link parsing is limited to authored `type: hub` and `type: index` pages, and is skipped for non-hub type filters. Fenced and indented examples (including inside blockquotes) and HTML comments are excluded from hub links. Explicit `./` and `../` Markdown destinations resolve only relative to the source page. Invalid unquoted YAML timestamps are retained as text for advisory date checks; other malformed metadata cannot be assessed. Sibling alias checks have a fixed five-million-entry budget, including both source reads; it supports a flat 1,000-page wiki with ordinary parent directories, but unusually large directories can exhaust it.

Link parsing also refuses a page when its estimated link-scan work exceeds 100 million (the sum, over lines, of line length times the number of `[` characters). This bounds repeated unfinished link openers and destinations; the report fails without partial findings.
