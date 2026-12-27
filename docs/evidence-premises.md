# Evidence premises

`obsidian-second-brain evidence premises` lists pages to review because a
premise they declare no longer matches what was recorded, or was explicitly
retired. It is a read-only report: marking a page for review means listing it.
No page is edited, tagged or deleted.

```sh
obsidian-second-brain evidence premises --limit 50 --json
obsidian-second-brain evidence premises --page wiki/projects/example.md --json
obsidian-second-brain evidence premises --page-id project-123 --json
# Select a different vault with --vault /path/to/vault.
```

A premise is an entry of [`x-evidence-dependencies`](evidence-dependencies.md):
a page (with optional `pageId` and `hash`) or a ledger source. Every page that
declares at least one is in scope, whatever its `type`. Links, citations and
`sources` are not premises, and the report does not guess which pages are
syntheses. [Evidence impact](evidence-impact.md) answers the other direction:
it starts from one changed seed and follows dependencies transitively.

## Premise states

A premise can have several states. A page is listed when any of its premises
has a state marked **yes**.

| State | Meaning | Review |
| --- | --- | --- |
| `matches` | The current bytes of the premise page have the recorded hash. | no: the bytes are the recorded ones |
| `changed` | The current hash differs from the recorded one. | **yes**: the recorded review was of other bytes |
| `not-recorded` | No `hash` is declared, so a change cannot be detected. | no: there is nothing to compare, and it is counted so that the gap stays visible |
| `moved` | The `pageId` was found at another path. Combined with a hash state. | no: the declared identity is the same, and the hash state says whether the bytes are |
| `missing` | No page has the declared `pageId`, or for a path-only premise, the path. | **yes**: the premise cannot be read |
| `withdrawn` | The premise page is [withdrawn](retrieval-policy.md). Never reported as `missing`. | **yes**: it can no longer be read |
| `no-search` | The premise page is `no-search`. It is not compared. | no: absent information, like `not-recorded` |
| `deprecated` | The premise page has `status: deprecated`. | **yes**: its author retired it |
| `superseded` | The premise page declares `superseded_by`. | **yes**: its author named a successor |
| `ledger-source-current` | The source record declares `freshness: current`. | no |
| `ledger-source-stale` | The source record declares `freshness: stale`. | **yes**: the ledger says so |
| `ledger-source-currentness-unknown` | The source record declares `freshness: unknown`. | no: like `not-recorded`, this is absent information |
| `missing-source-record` | The ledger has no record with this source ID. | **yes**: the premise cannot be read |
| `invalid-source-identity` | The record's locator and content hash no longer give its ID. | **yes**: the record is not the one the ID was made from |

`deprecated` and `superseded` are reported even when the hash matches, so a
page stays listed until its declaration names a current premise or drops the
retired one.

Page premises follow the [evidence impact](evidence-impact.md) rules. A
`pageId` follows moves, even when the old path has been reused. When no page has
the ID (the page was deleted or its ID removed) the premise is `missing`, even
if a file exists at the declared path. A path-only premise cannot distinguish a
replacement from the former page.

For a `withdrawn` or `no-search` premise the row has only the declared `page`,
`pageId` and `recordedHash`; `resolvedPage` and `currentHash` are null,
`hashStatus` is `unavailable`, and no other state is derived. These two states
appear in `totals` only when a premise has them. To compare a `no-search` page,
select it explicitly with `evidence impact --page`.

A declaring page that is `no-search` or `withdrawn` is left out of items and
totals, and the result has `policyOmitted: true`. Selecting a `no-search` page
includes it; selecting a `withdrawn` page is refused. A withdrawn premise is a
reason to review, not a finding that a conclusion is wrong.

Ledger states come from the record only. External assets are not read, and a
newer source record or observation for the same locator is not detected; use
[`source-check`](source-drift.md) for that.

## Reading the result

The `okf-evidence-premises-v1` result has:

- `totals`: the number of declaring `pages`, `reviewPages` and `premises`, and
  a count per state over all pages in scope. A premise with several states is
  counted in each. Totals cover the whole scan even when a page is selected.
- `items`: listed pages in path order, each with its declared `status` (null
  when absent, not a string, or longer than 1,024 characters), current
  `contentHash`, `premiseCount`, `notRecorded` count and `reasons`: the
  premises that need review, in declaration order, with `recordedHash` and
  `currentHash` for page premises.
- `premisesOnReviewList`: this page's premise pages that are listed
  themselves. It is one hop, is not a reason, and never adds a page to the
  list.
- `truncated`: more than `limit` pages were listed. `limit` defaults to 50 and
  accepts 1–100; there is no continuation.

With `--page` or `--page-id` only that page is shown, even when it declares no
premise or nothing needs review (`reviewNeeded` says which), and its remaining
premises appear in `otherPremises`. Pass one selector, not both. A selected page
that is not found, or has an invalid or duplicated ID, is an error.

## What the report does not say

A listed page is a candidate for review. A changed, missing or retired premise
says nothing about whether the page's content still holds. A matching hash shows
unchanged bytes and does not prove that the premise supports the page. Updating
a recorded hash is a human decision made after reviewing the page against the
premise, through the normal reviewed write workflow. The command never records
hashes.

## Limits

The scan is bounded to 1,000 pages and 10,000 declared dependencies; exceeding
either fails instead of returning a partial list. An invalid declaration on any
page, a duplicated declared ID, or a path-only declaration whose target has an
invalid or duplicated ID refuses the whole report and names the declaring page.
The CLI also refuses malformed frontmatter, an unsafe or invalid ledger,
changes detected while it reads, and output over 1 MiB (use a smaller
`--limit`). Page and ledger snapshots are not atomic together.
