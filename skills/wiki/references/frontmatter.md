# OKF Frontmatter Requirements

Section numbers refer to the [Open Knowledge Format v0.3 specification](https://github.com/open-knowledge-format/open-knowledge-format/blob/dfef2d1572aba0f9a1b7d305f6cf02836b62cce1/SPEC.md).
This guide also describes package-specific checks and compatibility rules.

Every non-reserved `.md` page written to `wiki/` is an OKF **concept document**
and MUST carry a YAML frontmatter block delimited by `---`. Under Open
Knowledge Format, `type` is the **only required field** — a page carrying just
`type` is fully conformant. Everything else is optional; absence carries meaning (an
unverified page is distinguishable from a verified one) and is never an error.

`validate.py` enforces this and, per OKF §11 (permissive conformance), never
rejects a page for unrecognized fields, including nested ones inside `sources`,
`generated`, `verified`, `executor`, and `attester`. It reads v0.3 and v0.2
pages and legacy v0.1 shapes so an existing vault keeps validating without a
rewrite (dual-read).

**Bundle version.** The stricter OKF v0.3 rules below apply only when the root
`wiki/index.md` declares `okf_version: "0.3"`; under `"0.2"` (or no declaration)
validation is unchanged. Callers that know the vault name the bundle with
`validate.py --wiki <vault>/wiki`; without it the version is read from the
outermost enclosing `wiki/` directory that holds a root `index.md`, so a nested
folder that is itself named `wiki` is never taken for the bundle root.

**Not a concept (OKF §3.2).** A `.md` file with no frontmatter or no `type`
(`README.md`, `AGENTS.md`, `SKILL.md`) is not a concept and does not make a
bundle non-conformant. For pages already in the vault (`validate.py --existing`,
the evidence report) it is a warning. A page being written is still refused: the
write path (hook validation, batch inspect/apply) requires `type`.

## Required

- `type` (string) — the concept's kind. Consumers use it for routing,
  filtering, and presentation, and MUST tolerate unknown values. Not registered
  centrally. Values in active use: `concept`, `reference`, `index`, `project`,
  `meta`, `question`, `entity`, `analysis`, `comparison`, `fold`, `synthesis`,
  `source`. `index` marks a human-authored section-hub page — a naming
  convention only: `sync.py` generates the reserved directory `index.md` files
  purely from directory structure and never reads `type`, so no field value is
  mechanically enforced. Also defined but reserved: `decision`, `domain`.

## Recommended

- `title` (string) — display name. Defaults to the filename stem when absent
  (used by `sync.py` index generation).
- `description` (string) — a single sentence summarizing the concept. Used in
  index listings, search snippets, and previews. This is the canonical preview
  field in OKF (legacy `summary` may remain when it carries longer content).
- `resource` (string) — a URI uniquely identifying the underlying asset the
  concept describes (`https://…`, a file path, a package name). Absent for
  concepts that describe abstract ideas. Supersedes legacy `source_url`, which
  remains accepted input; do not add it alongside canonical `resource` merely
  for compatibility.
- `tags` (list of strings) — cross-cutting categorization. Quote numeric-only
  values (`- "2026"`) so YAML keeps them strings; a bare `2026` parses as an int
  and `validate.py` rejects it.

## Optional families (provenance, trust, lifecycle)

These make "where did this come from", "how much should I trust it", and "is it
still current" answerable from frontmatter. All optional; all validated
leniently.

- `sources` (list of mappings) — provenance. Each entry has at least `id` or
  `resource` (`resource` is required in every mapping under a v0.3 bundle),
  plus optional credibility signals `author`, `usage_count`,
  `last_modified`. When an entry carries `usage_count`, add a sibling
  `usage_window: { from: <ISO 8601>, to: <ISO 8601> }` (OKF §5.1) that frames
  the count's observation range; a single entry may override the shared window
  with its own `usage_window`. Per-claim attribution uses Markdown footnotes
  keyed to a source `id` (see `markdown-standards.md`), not a body
  `# Citations` list. Legacy scalar and string-list `sources` remain accepted
  under v0.2 only; a v0.3 bundle rejects them with a message that names
  `okf-upgrade`, the package migration command. New bundles use mappings rather
  than a fabricated singleton URL.

  ```yaml
  sources:
    - id: backup-runbook
      resource: https://example.org/operations/backups
      title: Restoring the weekly backup
      author: team:operations
      usage_count: 18
      last_modified: 2026-03-19
  usage_window: { from: 2026-04-01, to: 2026-04-30 }
  ```

- `generated` (mapping) — how the current content was produced:
  `generated: { by: <actor>, at: <ISO 8601> }`. Records the last content change
  (supersedes legacy `timestamp`).
- `verified` (mapping, or list of mappings) — `{ by: <actor>, at: <ISO 8601> }`.
  Under a v0.3 bundle every event needs both `by` and `at`. Its presence and actor kind describe the declared trust tier (unverified /
  machine-confirmed / human-reviewed), not independently attested review or
  proof of factual support/current truth. Apply the shared
  [evidence-state distinctions](../SKILL.md#wiki-first-answering); a recent
  `generated.at`, `verified.at`, or future `stale_after` alone verifies no claim.
  Under OKF §5.3, ignore reviews that predate `generated.at`. Without
  `generated`, all reviews count. Rewriting a page after a
  human review drops it out of human-reviewed until a human confirms it again,
  so never restamp `verified` to hide a rewrite and keep earlier events as history.
- `status` (string) — lifecycle state, one of `draft` (not yet reviewed),
  `stable` (the default when absent), or `deprecated` (kept for links and
  history, not current). OKF §5.4: any other value "is not `stable`", and a
  consumer that filters to current knowledge drops the page. `lint.py` warns
  on other values (one entry per page; its Markdown report groups them by
  value), and `doctor` counts the pages in `okfUpgrade`. Write only the three values on new pages; a legacy value
  (`active`, `developing`, `historical`, …) stays valid under v0.2 and is
  migrated with `okf-upgrade` from a mapping file the user reviews, never guessed.
- `superseded_by` (string) — one path (see **Path fields**) to the concept
  that replaces a `status: deprecated` concept (type-checked under a v0.3
  bundle). To retire a page, keep the file, set `status: deprecated`, and add
  `superseded_by` when a replacement exists. When moving or renaming a
  concept, preserve incoming links by keeping a deprecated stub at the old
  location. Point its `superseded_by` field to the renamed page.
- `stale_after` (date) — the date past which the concept should be treated as
  stale.
- `x-osb-recall-role: archive` — optional, directly authored package extension
  marking a page as archival evidence for current automatic recall. Use the
  exact string `archive` as a top-level value; aliases, YAML merges and other
  values do not declare it. Among otherwise eligible, relevant results, recall
  stably prefers unmarked pages, but can still return an archive when needed.
  Unmarked does not mean canonical or factually current. ISO-date historical
  recall and public search are unchanged. This is not a privacy or exclusion
  control and does not change `status` or source provenance.
- `x-osb-retrieval: no-recall | no-search | withdrawn` — optional, directly
  authored package extension that keeps a page out of retrieval. `no-recall`:
  not used in automatic recall. `no-search`: also absent from search, the
  catalog, generated indexes and review suggestions; an exact path can still be
  read. `withdrawn`: also refused by package reads and left out of reports. Any
  other value fails validation and counts as `withdrawn`. Set, change or remove
  it only when the user asks. It is not access control or erasure: the file,
  Git history, backups and quoting pages still hold the content.
- `x-page-id` — optional stable ID: 1–128 ASCII letters, digits, `.`, `_` or
  `-`, starting with a letter or digit, and unique in the wiki. Validation
  refuses a malformed ID; `maintenance` reports duplicates.
- `x-evidence-dependencies` — optional list of the pages or ledger sources this
  page's evidence depends on. Each entry is `{page: wiki/...md}` with optional
  `pageId` and `hash`, or `{source: source-...}`. A bare path is invalid.
  Validation refuses a malformed list, because one invalid list stops the
  evidence reports for the whole wiki.

**Timestamps.** `generated.at`, `verified[].at`, `stale_after`,
`sources[].last_modified`, and `usage_window.from`/`to` take a date-only value
(`2026-06-30` means midnight UTC at the beginning of June 30) or a date-time with an offset
(`2026-06-30T14:00:00Z` or `+02:00`), quoted or YAML-native. Under a v0.3 bundle
lowercase `t`/`z` are accepted in a quoted string, an impossible calendar value
(`"2026-13-45"`) fails, and a blank or `null` value counts as absent. A
date-time without an offset fails under a v0.3 bundle and is still accepted
under v0.2, which keeps its pattern-only check;
`last_modified` and `usage_window` are format-checked only under v0.3. Write new
`generated.at` and `verified.at` values as a date-time with `Z`, because
consumers compare those two values (§5.3) and a date-only value cannot order
two events on one day. Extension keys such as `last_updated` are not affected.

**Path fields.** `resource`, `sources[].resource`, `superseded_by`,
`computation`, `executor.resource`, and `attester.resource` hold a path or a
URI and resolve by the OKF v0.3 rule (§6): a value with a URI scheme
(`https:`) is a URL; a value starting with `/` resolves from the bundle root
(`wiki/`). A relative path resolves from the directory of the file where
it appears. For example, `resource: ./sources/x.md` in `wiki/topics/a.md` is
`wiki/topics/sources/x.md`. Both in-bundle forms are valid; percent-encode
spaces and reserved characters. A path that resolves to a concept is a graph
edge, and `lint.py` counts it as an inbound link. While the bundle declares
`0.2` or nothing, a bare value that does not resolve from its file but does
from the bundle root is still accepted (OKF §12.1) and `lint.py` lists it
under `fallback_only_paths`; rewrite it relative to the file (or with a leading
`/`) before the bundle declares 0.3, where it becomes a `dead_links` entry
(`syntax: path-field`). A path naming an existing directory resolves too
(§6.1). Not links, so never reported as broken: URIs and values that leave the
bundle root. Resolution is tried first, so a real path containing a space is a
graph edge. Only a `sources[].resource` may be a **scope descriptor**: when it
resolves to no file or directory it may name a population or scope instead of
an artifact (OKF §5.1) and is not reported. Any other path field, including a
top-level `resource`, is a path, so an unresolved value there is a dead link
under 0.3. A dot-path is never resolved either: the package's capture
convention writes `sources[].resource: .raw/agent-captures/<hash>`, which lives
outside the bundle (§3.2) and is never resolved relative to the page. Keep
writing capture references that way; do not turn them into `../../.raw/...`
paths.

**Actor convention** for `generated.by` and `verified[].by`: `<producer>/<version>`
for agents (`reference_agent/gemini-2.5-pro`), `human:<id>` for people
(`human:ahormati`), `process:<id>` for automated processes
(`process:finance-nightly`).

## Attested Computation (OKF §10) — intentionally out of scope

OKF defines a `type: Attested Computation` concept with `runtime`,
`parameters`, `computation`, `executor`, and `attester` fields, plus a
`# Computation` body heading, for values a consumer can re-run and verify. This
is a data-catalog feature; this vault is a personal knowledge brain with no
sanctioned computations, so it is deliberately unimplemented — not an oversight.
`validate.py` accepts such a page (it is a valid `type` with extra keys OKF
requires consumers to tolerate) but enforces none of the §10 contract. If the
vault ever needs attested metrics, add the type here and extend `validate.py`
to require `runtime` for it.

## Vault extensions (producer-defined, preserved)

OKF preserves unknown producer keys, and this vault relies on several. Never
drop a key just because the spec does not name it:

- `last_updated` (ISO date) — the vault's staleness signal. Use it on every new
  page and substantive edit; retrieval and the compounding KPI consume it. A
  recommended extension, no longer spec-required; format-checked when present.
  Legacy `updated` is accepted as input, but when a substantive edit already
  touches such a page, migrate it to `last_updated`.
- `created` / `created_date` — freshness baseline (freshness = `last_updated`
  vs `created`).
- `related`, `aliases`, `recall_triggers`, `category`, `domain`,
  `confidence`, `source_url` (legacy), `timestamp` (legacy).

These unprefixed keys are **legacy** extension keys: keep them and never
rename or drop them while editing (§4.1 requires a producer to keep keys it
does not know, and unchanged values are not re-serialized). OKF will never
define keys starting with `x-`, so a **new** package-defined key uses
`x-osb-<name>` (for example `x-osb-status` to keep an original status value
when migrating); do not add new unprefixed keys. `related` is the most exposed
legacy name, because OKF may later define typed relationships.

- `secretScan: allow` — opts this one page out of the write-path secret check
  (see [writing standards](writing-standards.md#secret-scan)). Use it only on pages that document token
  formats, and never to store a real credential. Edits read it from the page
  already on disk, so add it in its own earlier edit. Writes to other pages are
  unaffected; there is no global switch.

### Source dates

These source-date fields are optional, producer-defined conventions, not new
OKF requirements. Apply the stronger [source-authoring guidance](research-discipline.md#provenance-discipline)
when gathering evidence; the validator checks structure, not source quality.

| Field | Meaning |
| --- | --- |
| `retrieved` / `fetched` | When the source was actually accessed or fetched. Preserve either existing spelling; do not duplicate them to satisfy the guide. |
| `ingested` | When material entered the wiki workflow. Retain a historical ingest date only when evidence supports it; a new ingest does not establish an old access date. |
| `observed` | When an event, state, or attributed session statement was observed. |
| `published` | When the source was published, if known. |
| `source_created` | When the underlying source was created, if known; distinct from wiki page `created` / `created_date`. |

Observation, publication, source creation, and wiki page creation/update dates
are not substitutes for retrieval dates. Preserve existing producer field names
and their documented meaning rather than renaming them just to match this table.
For bundles, put source-specific dates on the relevant `sources` entries;
page-level `ingested` describes the bundle's ingest only.

For a missing original access date, omit the date and use
`retrieval_status: unknown`. For a source that cannot be accessed, use
`retrieval_status: unavailable` and explain the limitation in the body.
These statuses record authoring limitations, not automatic freshness or review
verdicts; unknown dates and unavailable evidence are not structural errors.

### Source provenance examples

These examples are synthetic. Each is format-valid without legacy `source_url`;
validation does not establish resolvability, factual support, or complete provenance.

A singleton external source with a known access date:

```yaml
type: source
resource: https://example.org/reference
retrieved: 2026-01-01
```

A bundle with separate source access dates and a known wiki ingest date:

```yaml
type: source
sources:
  - id: reference-a
    resource: https://example.org/a
    retrieved: 2026-01-01
  - id: reference-b
    resource: https://example.org/b
    fetched: 2026-01-02
ingested: 2026-01-03
```

A local artifact, with a portable path rather than an invented external URL.
Describe the inspected version in the body when known; a raw capture is optional.
The dot-path is a scope descriptor outside the bundle (see **Path fields**).

```yaml
type: source
resource: .raw/example.txt
retrieval_status: unknown
```

A session anchor supplied by the client or user, identifying the selected fourth
turn in this synthetic example. Describe the selected excerpt, speaker, and any
replay limitation in the body; never invent an anchor or archive a transcript
just to fill metadata.

The observation date does not imply external retrieval. A v0.3 bundle requires
`resource` in every `sources` mapping, so the entry carries the anchor the
client or user supplied as a scope descriptor (OKF §5.1; a URI scheme, so it is
never resolved as a path). When no anchor was supplied, do not invent one:
record the session in the body instead of a `sources` entry.

```yaml
type: source
sources:
  - id: example-session-turn-4
    resource: session:example-session/turn-4
observed: 2026-01-01
```

A retained historical source with no recoverable original access date. It remains
format-valid with explicit source-quality debt; do not invent a date to repair it.

```yaml
type: source
resource: https://example.org/historical-reference
retrieval_status: unknown
```

## Reserved files — no concept frontmatter

OKF reserves exactly two filenames at any directory level:

- `index.md` — directory listing, generated by `sync.py`. The root
  `wiki/index.md` is the only file that declares `okf_version` and may carry
  bundle metadata (`title`, `description`, `license`, extension keys; OKF §8.1).
  `sync.py` keeps an existing root frontmatter block byte for byte and writes
  `okf_version: "0.3"` only when there is none and the existing wiki is
  v0.3-ready (otherwise `"0.2"`); it never bumps an existing bundle (the
  reviewed `okf-upgrade` version step does). Subdirectory indexes have no
  frontmatter.
- `log.md` — chronological update history, written by the vault lifecycle hook.
  It has no frontmatter at all (OKF §9); `validate.py` rejects any.

The reserved set is defined once in `scripts/okf_mw/okf_paths.py` and shared by
`guard.py`, `validate.py`, and `sync.py`. Comparisons casefold: the vault lives
on case-insensitive APFS, where `wiki/Index.md` and `wiki/index.md` are one
file. (The former `toc.md` whole-vault map was retired in the v0.2 migration —
it was a non-conformant extra file; navigation now rides the `index.md`
hierarchy and the entry-point page.)

## Frontmatter template

```yaml
---
type: <Type name>                  # REQUIRED
title: <Page title, optional>
description: <Optional one-sentence summary>
resource: <Optional canonical URI for the underlying asset>
tags: [<tag>, <tag>]
status: <Optional: draft | stable | deprecated>
superseded_by: <Optional path to the replacement, with status: deprecated>
generated: { by: <actor>, at: <ISO 8601> }
verified: { by: <actor>, at: <ISO 8601> }
stale_after: <YYYY-MM-DD>
sources:
  - id: <source-id>
    resource: <URI, bundle path (/ from the root, else from this file), or scope descriptor>
last_updated: <YYYY-MM-DD>         # vault extension: staleness signal
---
```
