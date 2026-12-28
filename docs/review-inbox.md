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

## Bounded scans

`review inbox scan` accepts `--limit`, `--kind`, `--page` and `--prefix` with the
[ranking and filters of `review scan`](review.md#bounded-ranked-and-scoped-scans):

```sh
obsidian-second-brain review inbox scan --vault /path/to/vault --limit 50 --json
```

`--kind compare` is refused; see the [compare list](review-compare.md).

The options limit only which **new** proposals are added. Every candidate is
still generated and every stored item is refreshed from that full set, exactly
as by a scan without options: an item outside the bound or scope stays active
with its decision while its evidence is unchanged, gets the new evidence (and
so needs reconsideration) when it changed, is active again if it reappears, and
becomes inactive only when the full candidate set no longer contains it. That
set is limited by the pair caps, as before. The result adds `total`,
`truncated` and `pairLimitReached`; `items` remains the number stored.

Repeating a bounded scan selects the same top proposals, including ones already
decided; it does not move on to the next batch. Use a larger `--limit` for
more. A smaller bound never removes items added by an earlier scan, and `list`
shows all of them, sorted by identity rather than rank. The state format is
unchanged.

## Ideas and syntheses

The inbox also keeps [proposals](review-ideas.md) of kind `idea` and
`synthesis`. Scans never create them:

```sh
obsidian-second-brain review inbox add --proposal /absolute/proposal.json --vault /path/to/vault --json
obsidian-second-brain review inbox draft --id ID --evidence-hash HASH --vault /path/to/vault
```

`add` runs `review ideas check` and stores only a `checkable` proposal. `list`,
`accept`, `dismiss`, `defer` and `comment` work on these items with `--id` and
`--evidence-hash` as above.

The ID depends on the kind and the title (ignoring case and spacing). Adding a
proposal with the same kind and title again replaces the stored statements,
premises and quotes, keeps the history, and gives a new `evidenceHash` if
anything changed, including the title's spelling. A decision applies only to the
exact `evidenceHash`. A different title is a new item. Adding such a revision to
an item that the retrieval policy withholds lists it again with its old history
and comments.

`list` adds `premises`, the [state](evidence-premises.md#premise-states) of each
premise page, and `inference` (with `label` for an idea). When any state is not
`matches` (changed, missing, deprecated, superseded), the item is `stale`, has no
current decision and refuses new ones: it is open again. Check and add a revised
proposal. If the pages return to the recorded bytes, the earlier decision applies
again. Stored quotes from a missing page are not printed. A `no-search` or
`withdrawn` premise page withholds the item, as below.

Actions on these items answer `status: recorded` (or
`recorded-durability-unconfirmed`, as for publication below) and `published: false`, with
the next step: the inbox was written, the wiki was not. `draft` writes nothing.
An inbox scan never changes or deactivates an idea, and `list` with only ideas
stored runs no scan.

## Retrieval policy

A stored item whose evidence or `support` names a page that is now `no-search` or
`withdrawn` ([retrieval policy](retrieval-policy.md)) is **withheld**: `list`
leaves it out and adds `withheld`, the number of such items, and decisions on it
are refused as unknown or stale. Neither its evidence, reason, ID nor comments
are printed. The item and its history stay in the state file, and a scan does not
mark it inactive. If the excluded page was only `support` and the pair is still
suggested without it, the scan refreshes the item as for any changed signal.

Remove the declaration and the item is listed again. When the page bytes are
then the same as before, the earlier decision applies without a new scan.
`items` in scan and decision results counts all stored items. The state format
is unchanged. Older package versions ignore the declaration and list the item.

## State and compatibility

The single JSON file is `.vault-meta/lifecycle/review/inbox.json` for
`obsidian-git`, or `lifecycle/review/inbox.json` inside the configured
per-vault external state root for `external` and `none`. The selected config
and layout must agree. In Git mode the existing lifecycle exclusion diagnostic
must succeed, no lifecycle subpath may be tracked, and the actual inbox and
staging names must be ignored. Nothing changes ignore rules. External and
local-only modes do not run Git exclusion checks. No file is written by list.

The file stays at version 2 while no idea or synthesis is stored. Storing the
first one writes version 3, which only adds those items: `candidate` has `kind`,
`title`, `statements` (with each premise's `readRef` and `quote`), `id` and
`evidenceHash`. Package versions without ideas refuse a version 3 file with
`unsupported or invalid inbox schema; refusing to overwrite` and leave it
unchanged; their inbox commands stay unavailable. To return to such a version,
copy the file aside before the first `add` and restore that copy (later decisions
are lost), or keep a copy, remove every item whose `candidate.kind` is `idea` or
`synthesis`, and set `version` to 2.

Version 2 has exactly `version`, canonical `vault`, and an `items` object keyed
by candidate ID. Each item contains `candidate`, boolean `active`, and
append-only `history`. The candidate has `kind`, fixed advisory `reason`, two
sorted current `evidence` read references, `id`, and `evidenceHash` (and may
have an advisory `classification` and a sorted list of canonical supporting
`support` paths). IDs are SHA-256 of compact canonical JSON
`[kind, [sorted page paths]]`; the evidence hash is SHA-256 of compact canonical
JSON of an object with `evidence` (sorted references), `reason`, and
`support` (sorted canonical paths). Changed graph support or reason therefore
requires reconsideration even if the source references are unchanged. A history entry contains `action`, `evidenceHash`
and `comment`; a decision is associated with that exact evidence. The inbox
is capped at 16 MiB. Source rechecks use the maintenance snapshot work limits.
`list` therefore refuses when the premise pages of all stored ideas exceed
16 MiB in total.

Version 1 bound only the two references. It is read and converted in memory;
`list` never writes, and the next successful mutation publishes version 2. Old
history is retained, but old decisions and classifications are not carried
forward to the new evidence revision. A version-1 reader refuses a version-2
inbox; rolling back requires a compatible version or a separately reviewed
migration, not an automatic downgrade. Package versions without the inbox
ignore the file. Unknown schema versions and malformed state are refused
without overwriting them. Rolling back to a version without the inbox makes the record
inaccessible through that version but does not intentionally delete it. Keep a
backup before upgrading, moving state or changing versions. If a newer version
has migrated the schema, do not edit or discard it to make an older version
accept it; use a compatible version or a separately reviewed migration. Sync
owner changes do not migrate this inbox automatically: preserve and review it
explicitly when moving layouts; it is not a wiki page or a sync artifact.

Writes use a pinned directory lock, bounded source rechecks, a private staged
file, re-read verification and atomic replacement. Directory identity, layout
agreement and Git exclusions are rechecked immediately before staging. The CLI
repeats bounded candidate discovery under the lock before publication and
refuses if the full candidate set differs, including graph support and reason;
source, stage, directory, layout and exclusion checks then run again. Conflicting state changes,
unsafe paths and staging substitution detected before publication are refused.
The original staging descriptor stays open through verification, replacement
and any cleanup, so an unlinked inode cannot be reused for a substituted stage.
The lock coordinates cooperating writers, not unrelated programs; checks and
rename cannot provide an atomic compare-and-swap against a hostile concurrent
writer, nor can a source be locked against edits immediately after the final
check. After a crash or a failure to identify or clean up a stage, an unreferenced
private temporary file may remain. A
directory fsync failure after replacement returns `status: published-durability-unconfirmed`:
the action is visible but its crash durability is uncertain. Inspect the inbox
before retrying; in particular, retrying a comment may duplicate it. A failure
before replacement is a refusal. No rollback of a published replacement is
attempted.

The CLI must pass the selected-layout agreement callback and a fresh candidate
provider to `run`; write actions invoke the provider under the pinned writer
lock twice. Precomputed candidate lists cannot be rediscovered and are supported
only for controlled callers that already guarantee freshness. The agreed layout is rechecked before
directory creation and publication.
