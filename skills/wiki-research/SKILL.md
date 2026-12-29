---
name: wiki-research
description: Conduct a bounded investigation of a requested question using the wiki and evidence accessible to the current client.
---

# Bounded Wiki Research

Read the [safety contract](../wiki/SKILL.md#safety-contract) first: it decides which
tools you may use and how you may write ([tool surface](../wiki/references/tool-surface.md)
has the details). This skill adds steps, not permissions. If you cannot read it, stay
read-only. Before any write, check which case you are in: the session context says
`writes are guarded and validated`: use file tools; otherwise, batch tools are listed:
use only those, with the user's approval; otherwise, you cannot write: say so, and never
use file tools or the shell on the vault. The contract's
[trust boundary](../wiki/SKILL.md#trust-boundary) and
[wiki-first answering](../wiki/SKILL.md#wiki-first-answering) apply here too.

Follow the research steps in [focused workflows](../wiki/references/focused-workflows.md#research), and [research discipline](../wiki/references/research-discipline.md) for evidence.

- Define the question and limits, and inspect relevant wiki pages first. Then use only selected local sources or research tools actually available in the current task; the package does not provide web search or fetching.
- Keep source-backed claims, inference, contradictions, and unanswered questions distinct. Cite only evidence actually inspected.
- Answer without writing unless the user explicitly requested filing. Then make only a relevant, bounded canonical-page update under [authoring standards](../wiki/references/authoring-standards.md).
- Source capture and evidence records are optional and separate from filing.
