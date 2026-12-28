---
name: wiki-ingest
description: Review one user-selected local or provided source and file a bounded, evidence-grounded wiki update when requested.
---

# Ingest Selected Material

Follow [focused workflows](../wiki/references/focused-workflows.md) and [the wiki skill](../wiki/SKILL.md) for vault selection, page discovery, provenance, authoring, and the mandatory guard/validate/sync order.
Apply the shared [trust boundary](../wiki/SKILL.md#trust-boundary) and
[wiki-first answering](../wiki/SKILL.md#wiki-first-answering) rules; this focused
intent does not create separate permissions or evidence guarantees.

Work only from the source or material the user selected. Identify what it supports, what remains uncertain, and whether an existing canonical page is the right home. Make no wiki changes unless filing is authorized. The write path depends on the client ([tool surface by client](../wiki/references/tool-surface.md)). In a hook-guarded client (Claude Code, Pi, omp) prefer a normal guarded, validated lifecycle write with file tools for a small update; for a larger coordinated multi-page change, an explicit reviewed batch is available but is not required for every edit. In every other client (MCP-only) file only through `wiki_batch_inspect` → show the user its summary and `planHash` → explicit approval → `wiki_batch_apply`, and never edit vault files with file or shell tools.

For an explicitly selected local UTF-8 text file that should be preserved as source evidence, the package can create an immutable, content-hashed record under `.raw/agent-captures/`, with optional links and content hashes for selected existing wiki pages. This is a separate opt-in operation, available from Claude Code, Pi, and the CLI (not available here for an MCP-only agent; run from Claude, Pi or the CLI): inspect with `capture-inspect`, review the bounded summary and exact `planHash`, then apply with `capture-apply --plan-hash <exact-hash>`. It does not authorize filing or rewriting wiki pages, and it does not extract web pages, PDFs, audio, video, or other media. Report each source's `submission` status (`new`, `identical`, `changed`, `same-content`). For an email, chat or CSV/JSON file the user selected, `--adapter eml|chat|structured` stores bounded plain text instead of the file; let the user review it with `capture-inspect --show-text` before apply. Never pick a file, adapter or `--field` the user did not ask for. See [focused workflows](../wiki/references/focused-workflows.md) for command syntax and limits. Without that explicit capture request, do not archive whole sources or transcripts. Ask before expanding the topic or source scope.
