---
name: wiki-query
description: Answer a question from the configured Obsidian wiki using read-only local search and targeted page reads.
---

# Query the Wiki

Read the [safety contract](../wiki/SKILL.md#safety-contract) first: it decides which
tools you may use and how you may write ([tool surface](../wiki/references/tool-surface.md)
has the details). This skill adds steps, not permissions. If you cannot read it, stay
read-only. Before any write, check which case you are in: the session context says
`writes are guarded and validated`: use file tools; otherwise, batch tools are listed:
use only those, with the user's approval; otherwise, you cannot write: say so, and never
use file tools or the shell on the vault. The contract's
[trust boundary](../wiki/SKILL.md#trust-boundary) and
[wiki-first answering](../wiki/SKILL.md#wiki-first-answering) apply here too.

The [focused workflows](../wiki/references/focused-workflows.md) and tool surface are on demand, not required for a normal query.

For an existing-knowledge question:

1. Use the read-only `wiki_*` tools, starting with `wiki_search`. If Pi does not list them, discover them through `codemode` or `tool_search`. For exact metadata, use the search filters in the tool surface.
2. If search fails or misses, use `wiki_catalog` for paths independent of indexes: narrow its directory `prefix` and follow its snapshot continuation. A catalog failure is not proof of absence.
3. Read the best candidates with `wiki_outline` and `wiki_read`, or pass the fields of a result's `readRef` to `wiki_read` as separate arguments, unchanged. Read sections, not whole pages. If a read returns `page-withdrawn`, report that and do not open the page another way.
4. Answer with the wiki paths you used, and separate facts from inference.

When the tools cannot be reached, the contract says who may use the package-relative launcher procedure ([CLI launcher](../wiki/references/cli-launcher.md)). Search and reads change nothing; do not modify the wiki unless filing was explicitly requested.
