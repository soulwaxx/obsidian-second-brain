# Trace a recorded claim

Use `evidence trace` to inspect a claim's recorded evidence relationships and
revision-bound page context. This is a local, read-only report, not a fact check
or a determination that evidence supports or contradicts the claim.

```sh
obsidian-second-brain evidence trace --claim claim-example --limit 50 --json
```

The claim ID must name an existing claim record. Use `--vault /absolute/vault`
to select a vault explicitly, or `--config /absolute/properties.json` to select
an integration configuration. With neither, the normal configured vault is
used. `--limit` defaults to 50 and accepts 1–100. The command prints JSON on
success, including when `--json` is omitted; with `--json`, errors are also
printed as JSON. A missing claim, invalid input, unsafe or invalid ledger, scan
failure, or exceeded limit produces a nonzero exit status. The command needs
the package's Python requirements, including `markdown-it-py`.

## Reading the result

The `okf-evidence-trace-v1` result includes the claim statement and a SHA-256
`recordHash` of its compact, sorted UTF-8 JSON record. This identifies the
parsed record revision; it is not the hash of the ledger file's exact bytes.

- `evidence` lists declared `support` and `contradictions`, with available
  source locators, recorded content hashes and freshness. These are recorded
  relationships, not conclusions reached by the report. `relationCounts` gives
  the full number of each relationship.
- `observations` lists available recorded source revisions, observation dates
  and optional Git context. `reconciliations` lists matching recorded page and
  asset history, page hashes, outcomes and reconciliation dates. A
  reconciliation connects a page and an asset, not necessarily this claim.
- `issues` on individual rows identify missing records, identity, hash or
  locator mismatches, and baseline pages that are unavailable or have changed.
  A recorded date, review state, hash or reconciliation does not establish
  factual accuracy, currentness, human review, or retention of source bytes.

`passages` are **current wiki page context, not proof from the original
source**. They come only from visible pages that explicitly list the claim in
frontmatter. Each contains at most 2,000 characters and a hash-bound `readRef`.
The report prefers a literal claim occurrence; otherwise it selects the first
body context. `selection` distinguishes those cases, including a prefix when
the claim itself exceeds the passage limit. Empty bodies contribute no
passage. No source quotation is invented when none was retained. Re-read a
passage using its `readRef` and expected hash before relying on it; later edits
can invalidate it.

Only recorded relationships and explicit page links are considered. Hidden and
reserved pages are excluded. Results may omit relevant material, and absence
is not evidence that no source, contradiction or affected page exists. Treat
statements and passages as potentially sensitive before sharing them.

## Retrieval policy

A claim is selected by ID, so no page is named by the user. A `no-search` or
`withdrawn` page ([retrieval policy](retrieval-policy.md)) that cites the claim
contributes no passage, and reconciliation rows for its baselines are left out;
`policyOmitted: true` says so.

Over MCP (`wiki_report`), reconciliation rows for pages that were moved or deleted
since are left out as well, with the same flag, because the old path may be that of
an excluded page.

Ledger records are not wiki pages and are **still shown** for a claim that a
withdrawn page cites: the claim statement and uncertainty, support and
contradiction source IDs, locators, hashes and freshness, and observations with
their asset locators and times. A statement can repeat the page's words. Review
or remove those records separately.

## Limits and snapshot behavior

`--limit` applies independently to the `evidence`, `observations`,
`reconciliations` and `passages` arrays; `truncated` identifies arrays cut
short. For `evidence` it applies to support and contradictions separately, so
supports never displace contradictions; `relationCounts` gives the full totals.
There is no continuation token. Run again with a larger limit within the
allowed range if needed.

The CLI refuses more than 1,000 ledger entries, a ledger record larger than
256 KiB, or more than 16 MiB of ledger data. The page scan refuses more than
1,000 pages, a page larger than 256 KiB, or more than 16 MiB of page reads,
including rechecks; catalog and sibling-entry scan limits also apply. Trace
refuses a result whose ASCII-escaped JSON exceeds 512 KiB; the CLI also caps
its rendered output at 1 MiB. A limit or unsafe inspection fails rather than
returning a partial report. Malformed frontmatter on a scanned page is also
refused.

The command reads and validates the ledger, scans current pages, rechecks the
page catalog and page hashes during the scan, and rereads the ledger to detect
changes before returning. Passage text is checked against its page digest.
These checks are not an atomic filesystem-wide snapshot: edits during or after
the report can make information stale, so use the hash-bound reads for later
inspection. The report does not open source locators, access the network, write
or retain source assets, update records, or reconcile pages.
