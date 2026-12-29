---
name: wiki-health
description: Run read-only diagnostics on the configured Obsidian wiki and report findings without repairing anything.
---

# Read-only Wiki Health

Read the [safety contract](../wiki/SKILL.md#safety-contract) first: it decides which
tools you may use and how you may write ([tool surface](../wiki/references/tool-surface.md)
has the details). This skill adds steps, not permissions. If you cannot read it, stay
read-only. Before any write, check which case you are in: the session context says
`writes are guarded and validated`: use file tools; otherwise, batch tools are listed:
use only those, with the user's approval; otherwise, you cannot write: say so, and never
use file tools or the shell on the vault. The contract's
[trust boundary](../wiki/SKILL.md#trust-boundary) and
[wiki-first answering](../wiki/SKILL.md#wiki-first-answering) apply here too.

Diagnose only: do not repair configs or exclusions, build indexes, edit pages, or finalize lifecycle state. A repair is a separate explicit request.

1. Call `wiki_doctor`. When it cannot be reached, the contract says who may run `doctor --json` through the package-relative launcher procedure ([CLI launcher](../wiki/references/cli-launcher.md)).
2. Summarize its reported config, dependencies, vault, cache exclusions, lifecycle and retrieval status, then `readiness.stage`/`reason`, any non-ready `capabilities`, `sync.advisories` and any `state-layout-*` refusal.
3. Present `readiness.nextActions` as suggestions: never run them. An action with `mutates` or `requiresReview` goes through the reviewed setup or build workflow.

Do not overstate the report: a `supported` capability was not probed, `appState: not-probed` is not evidence that Obsidian Git is syncing, and `not-applicable` means the package does not check sync at all.

A content/link audit (the read-only middleware lint) and a structural maintenance audit are separate, on request, and need the package: see [focused workflows](../wiki/references/focused-workflows.md#health). Report their findings separately; they never authorize edits.
