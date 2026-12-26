---
name: wiki-health
description: Run read-only diagnostics on the configured Obsidian wiki and report findings without repairing anything.
---

# Read-only Wiki Health

Follow [focused workflows](../wiki/references/focused-workflows.md) and the vault-selection/safety rules in [the wiki skill](../wiki/SKILL.md).
Apply the shared [trust boundary](../wiki/SKILL.md#trust-boundary) and
[wiki-first answering](../wiki/SKILL.md#wiki-first-answering) rules; this focused
intent does not create separate permissions or evidence guarantees.

Use the read-only `wiki_doctor` tool through the available route in [tool surface by client](../wiki/references/tool-surface.md), including Pi discovery when it is not directly listed. Only when the tool cannot be reached, Claude Code, Pi, and omp may run `doctor --json` through the package-relative launcher procedure in [focused workflows](../wiki/references/focused-workflows.md), bound to the currently loaded package; do not use an `obsidian-second-brain` bin on `PATH`, which may be a different installed copy or version. An MCP-only agent has no launcher, package path, or CLI fallback: if the tool is not listed, say the wiki server is not connected. Summarize its reported config, dependencies, vault, cache exclusions, lifecycle, and retrieval status, then `readiness.stage`/`reason`, any non-ready `capabilities`, and `readiness.nextActions`. Present next actions as suggestions only: never run them, and treat any action with `mutates` or `requiresReview` as needing a separate explicit request through the reviewed setup or build workflow. A `supported` capability was not probed, and `appState: not-probed` is not evidence that Obsidian Git is syncing (with an external or local-only owner, `syncOwner` and `not-applicable` mean the package does not check sync at all). Report `sync.advisories` (such as `conflict-copies`, `online-only-pages`, `orphaned-state`) and any `state-layout-*` refusal to the user without acting on them. It is diagnostic only: do not repair configs or exclusions, build indexes, edit pages, or finalize lifecycle state. If a content/link audit is requested, Claude Code, Pi, and omp run the existing read-only middleware lint and report findings separately; for an MCP-only agent it is not available here, so suggest running it from Claude, Pi or the CLI. Explain that suggested repairs require a separate explicit request and follow the existing reviewed setup or wiki write workflow.

For a requested structural maintenance audit, follow the read-only CLI-only maintenance guidance in [focused workflows](../wiki/references/focused-workflows.md#health). It is not available to MCP-only agents and never edits pages automatically.
