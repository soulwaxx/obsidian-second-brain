# Maintenance report

`obsidian-second-brain maintenance` is a read-only, advisory CLI report. It scans visible wiki pages directly; it does not use Git, a retrieval cache, or generated indexes and never changes vault data. It requires PyYAML and `markdown-it-py` (install the package's `requirements.txt`). Select the vault with `--vault`, `OBSIDIAN_VAULT_PATH`, or the integration config, in that order. An invalid selected config is refused.

```sh
obsidian-second-brain maintenance --json --limit 20
obsidian-second-brain maintenance --scope wiki/concepts --type consolidation --severity warning
obsidian-second-brain maintenance --page wiki/concepts/example.md
obsidian-second-brain maintenance --json --limit 20 --offset 20 --expected-snapshot SNAPSHOT
```

Filters combine with AND: `--page` is an exact vault-relative page, `--scope` a canonical directory prefix, `--type` is `consolidation`, `hub`, or `relationship`, and `--severity` is `info` or `warning`. Results are sorted deterministically. JSON reports `findings`, `total`, `snapshot` and a `continuation` with the next offset and expected snapshot. Keep the same filters when continuing. The snapshot binds the vault, source contents, filters and findings; any change refuses the continuation rather than returning a mixed report. Start over after a change. Limit is 1–100 (default 10).

The scan refuses rather than returning partial results above 1,000 pages, 256 KiB per page, 16 MiB total source reads (including verification), 10,000 findings, or the catalog's directory and path limits. Hidden, reserved, ambiguous, symlinked and hardlinked pages are not visible. Only visible Markdown pages are link targets: attachments, generated indexes and other unavailable targets are counted as unresolved, so hub findings require human review. Neither a clean report nor a missing finding proves a wiki is healthy.

See the [consolidation](maintenance-consolidation.md), [hub](maintenance-hubs.md), and [relationship](maintenance-relationships.md) heuristics and the separate [autofix guide](maintenance-autofix.md). The report does not apply fixes. The separate `okf-upgrade` command handles version migration.

Link parsing is limited to authored `type: hub` and `type: index` pages, and is skipped for non-hub type filters. Fenced and indented examples (including inside blockquotes) and HTML comments are excluded from hub links. Explicit `./` and `../` Markdown destinations resolve only relative to the source page. Invalid unquoted YAML timestamps are retained as text for advisory date checks; other malformed metadata cannot be assessed. Sibling alias checks have a fixed five-million-entry budget, including both source reads; it supports a flat 1,000-page wiki with ordinary parent directories, but unusually large directories can exhaust it.

Link parsing also refuses a page when its estimated link-scan work exceeds 100 million (the sum, over lines, of line length times the number of `[` characters). This bounds repeated unfinished link openers and destinations; the report fails without partial findings.
