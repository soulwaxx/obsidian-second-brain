# Review inbox

The inbox is an explicit, offline, CLI-only advisory record. It does not assert
that a suggestion is true, authorize a change, or write a wiki page. Proposals
and decisions are package state, separate from wiki content. Run a fresh scan
and inspect the evidence before deciding:

```sh
obsidian-second-brain review inbox scan --vault /path/to/vault --json
obsidian-second-brain review inbox list --vault /path/to/vault --json
obsidian-second-brain review inbox accept --vault /path/to/vault --id ID --evidence-hash HASH --json
obsidian-second-brain review inbox dismiss --vault /path/to/vault --id ID --evidence-hash HASH --comment 'reason' --json
obsidian-second-brain review inbox defer --vault /path/to/vault --id ID --evidence-hash HASH --json
obsidian-second-brain review inbox comment --vault /path/to/vault --id ID --evidence-hash HASH --comment 'note' --json
```

Use the exact `id` and `evidenceHash` from the listed candidate. Decisions and
comments require that the candidate is still active, the supplied hash matches
both the stored and freshly generated candidate, and both source snapshots
still match. A stale action is refused; scan again and reconsider. Scanning
marks absent candidates inactive, retains history, and replaces the current
candidate for a matching identity. A prior decision applies only to the same
exact evidence hash. `list` does not write state: it reports stale candidates
and shows no current decision for stale or inactive entries. The caller still
performs a fresh advisory candidate scan to supply that comparison. `comment`
requires nonempty text; comments are not decisions.

## State and compatibility

The single JSON file is `.vault-meta/lifecycle/review/inbox.json` for
`obsidian-git`, or `lifecycle/review/inbox.json` inside the configured
per-vault external state root for `external` and `none`. The selected config
and layout must agree. In Git mode the existing lifecycle exclusion diagnostic
must succeed, no lifecycle subpath may be tracked, and the actual inbox and
staging names must be ignored. Nothing changes ignore rules. External and
local-only modes do not run Git exclusion checks. No file is written by list.

Version 1 has exactly `version`, canonical `vault`, and an `items` object keyed
by candidate ID. Each item contains `candidate`, boolean `active`, and
append-only `history`. The candidate has `kind`, fixed advisory `reason`, two
sorted current `evidence` read references, `id`, and `evidenceHash` (and may
have an advisory `classification`). IDs are SHA-256 of compact canonical JSON
`[kind, [sorted page paths]]`; the evidence hash is SHA-256 of compact canonical
JSON of the sorted references. A history entry contains `action`, `evidenceHash`
and `comment`; a decision is associated with that exact evidence. The inbox
is capped at 16 MiB. Source rechecks use the maintenance snapshot work limits.

There is no earlier inbox format to import, and no automatic schema migration.
Older package versions without this feature ignore the file rather than read
or update it. This version refuses unknown schema versions and malformed state
without overwriting them; a future format must explicitly support migration or
refuse likewise. Rolling back to a version without the inbox makes the record
inaccessible through that version but does not intentionally delete it. Keep a
backup before upgrading, moving state or changing versions. If a newer version
has migrated the schema, do not edit or discard it to make an older version
accept it; use a compatible version or a separately reviewed migration. Sync
owner changes do not migrate this inbox automatically: preserve and review it
explicitly when moving layouts; it is not a wiki page or a sync artifact.

Writes use a pinned directory lock, bounded source rechecks, a private staged
file, re-read verification and atomic replacement. Conflicting state changes,
unsafe paths and staging substitution detected before publication are refused.
The lock coordinates cooperating writers, not unrelated programs; checks and
rename cannot provide an atomic compare-and-swap against a hostile concurrent
writer, nor can a source be locked against edits immediately after the final
check. After a crash, an unreferenced private temporary file may remain. A
failure after replacement, including a directory fsync failure, can leave the
new state published despite an error; inspect the inbox before retrying. No
rollback of a successfully published replacement is attempted.
