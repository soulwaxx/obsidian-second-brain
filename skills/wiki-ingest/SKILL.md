---
name: wiki-ingest
description: Review one user-selected local or provided source and file a bounded, evidence-grounded wiki update when requested.
---

# Ingest Selected Material

Read the [safety contract](../wiki/SKILL.md#safety-contract) first: it decides which
tools you may use and how you may write ([tool surface](../wiki/references/tool-surface.md)
has the details). This skill adds steps, not permissions. If you cannot read it, stay
read-only. Before any write, check which case you are in: the session context says
`writes are guarded and validated`: use file tools; otherwise, batch tools are listed:
use only those, with the user's approval; otherwise, you cannot write: say so, and never
use file tools or the shell on the vault. The contract's
[trust boundary](../wiki/SKILL.md#trust-boundary) and
[wiki-first answering](../wiki/SKILL.md#wiki-first-answering) apply here too.

Follow the ingest steps in [focused workflows](../wiki/references/focused-workflows.md#ingest).

- Work only from the source or material the user selected. Ask before expanding the topic or source scope.
- Identify what it supports, what remains uncertain, and whether an existing canonical page is the right home.
- Make no wiki changes unless filing is authorized. Reading or capturing a source does not authorize filing.
- Capturing a source file is a separate, optional operation, only on request: see [explicit capture](../wiki/references/focused-workflows.md#explicit-source-capture). Never pick a file, adapter or `--field` the user did not ask for, and do not archive whole sources or transcripts without that request.
- Evidence records are optional too.
