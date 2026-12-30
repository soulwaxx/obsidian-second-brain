---
name: wiki-save
description: Save one explicitly selected answer, decision, or insight from the current conversation into the configured Obsidian wiki.
---

# Save Selected Conversation Knowledge

Read the [safety contract](../wiki/SKILL.md#safety-contract) first: it decides which
tools you may use and how you may write ([tool surface](../wiki/references/tool-surface.md)
has the details). This skill adds steps, not permissions. If you cannot read it, stay
read-only. Before any write, check which case you are in: the session context says
`writes are guarded and validated`: use file tools; otherwise, batch tools are listed:
use only those, with the user's approval; otherwise, you cannot write: say so, and never
use file tools or the shell on the vault. The contract's
[trust boundary](../wiki/SKILL.md#trust-boundary) and
[wiki-first answering](../wiki/SKILL.md#wiki-first-answering) apply here too.

Follow the save steps in [focused workflows](../wiki/references/focused-workflows.md#explicit-selected-conversation-save).

- In Claude Code or Pi with a `wiki-vault` agent, you may [hand the save off](../wiki/references/focused-workflows.md#hand-a-save-to-the-wiki-vault-agent) instead of retyping the material. Then do not also save it yourself.
- Confirm the requested excerpt or insight is specific enough. If the destination or selected material is ambiguous, ask; do not broaden the save.
- Preserve only that selection: do not save the transcript, neighboring turns, or unrelated personal details.
- Search for an existing canonical page and read it before deciding whether to update it or create a distinct page.
- Keep attribution clear, and preserve uncertainty and disagreement. The conversation is not an independent external source: do not present assistant synthesis as verified, do not invent source records, and keep unsupported claims provisional.
- Optional evidence records may support a selected claim when useful; they are never required.
