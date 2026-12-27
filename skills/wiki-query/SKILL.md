---
name: wiki-query
description: Answer a question from the configured Obsidian wiki using read-only local search and targeted page reads.
---

# Query the Wiki

Follow the vault selection, reading, citation, and safety rules in [the wiki skill](../wiki/SKILL.md). The [focused workflows](../wiki/references/focused-workflows.md) and [tool surface](../wiki/references/tool-surface.md) are on demand, not required for a normal query.
Apply the shared [trust boundary](../wiki/SKILL.md#trust-boundary) and
[wiki-first answering](../wiki/SKILL.md#wiki-first-answering) rules; this focused
intent does not create separate permissions or evidence guarantees.

For an existing-knowledge question, use the read-only `wiki_search`, `wiki_outline`, and `wiki_read` tools through the available route: use native or MCP tools, matching prefixed names by their trailing `wiki_*` name. If Pi does not list them, discover them through `codemode` or `tool_search`. Only when the tools cannot be reached, Claude Code, Pi, and omp may run `search "query terms" --json` through the package-relative launcher procedure in [CLI launcher](../wiki/references/cli-launcher.md), bound to the currently loaded package; do not use an `obsidian-second-brain` bin on `PATH`, which may be a different installed copy or version. An MCP-only agent has no launcher, package path, or CLI fallback: if the tools are not listed, say the wiki server is not connected and do not read vault files with its own tools. Search results include hash-bound `readRef` coordinates when a source snapshot was verified; use `wiki_outline` and `wiki_read` (or the package CLI's `outline` and `read` commands) for bounded targeted reads rather than loading whole pages. Cite wiki paths and separate facts from inference. For search filters, see the tool surface. If search fails or misses, use `wiki_catalog` for paths independent of indexes; narrow its directory `prefix` and follow its snapshot continuation. Inspect paths with `wiki_outline` and `wiki_read`. A catalog failure is not proof of absence. If a read returns `page-withdrawn`, report that and do not open the page another way. If unavailable, Claude Code, Pi, and omp may use the package-relative CLI `catalog --vault <verified-vault-root> --json`; MCP-only agents report unavailable tools. Do not modify the wiki unless filing was explicitly requested.
