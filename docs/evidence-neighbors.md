# Evidence neighbors

`obsidian-second-brain evidence neighbors --page wiki/topic.md --json` lists
the pages near one page. **Proximity is not support or truth.** A neighbor is a
page to look at; no edge says that one page confirms, verifies or invalidates
another.

Select exactly one seed: `--page` or `--page-id` (an explicit
[page ID](page-identity.md), which follows the page across moves). A missing,
ambiguous or invalid seed is an error. The report is read-only, uses no
network and contains no page text.

| Option | Values | Default |
| --- | --- | --- |
| `--depth` | 1–3 | 1 |
| `--direction` | `in`, `out`, `both` | `both` |
| `--kind` (repeatable) | `link`, `dependency`, `supersession`, `evidence` | all |
| `--limit` | 1–100 neighbors | 50 |

## Edge kinds

- `link`: a Markdown link or wikilink in the body, or a Markdown link in the
  `link`, `links`, `related`, `description`, `descriptions` or
  `navigation_description` frontmatter values. Links resolve against all
  scanned pages with the link resolver that review scans use. Code, HTML
  comments and self links are ignored; struck-through links still count.
  Reference-style Markdown links (`[text][label]`) and HTML anchors are not
  resolved, and are not counted in `unresolved`.
  Wikilinks written in frontmatter and the OKF path fields (`resource`,
  `sources[].resource`, `computation` and so on) are not link edges. A link is
  never evidence.
- `dependency`: a page entry in
  [`x-evidence-dependencies`](evidence-dependencies.md). The rules are those of
  [impact](evidence-impact.md): a page ID follows moves; if no page carries a
  declared ID any more, the declared path is used unless a page with a
  different ID holds it. `resolution` is `resolved`, `moved` or `missing` (the
  path fallback). No hash comparison is made; use `evidence impact` for that.
- `supersession`: `superseded_by`. `out` leads to the successor, `in` to a page
  that names this one as its successor. It is a path, not a page ID.
- `evidence`: two pages record the same ledger claim, source or asset.
  `record` is that shared record ID. A page records:
  - the claims in `claims`, and every source those claims list as support
    **or contradiction**;
  - source IDs in `sources[].id` and in source entries of
    `x-evidence-dependencies`;
  - for a reconciliation (baseline) of the page, its asset and the source of
    its **latest** history entry. `reconciliations` names the baselines
    involved on either page. A baseline stores a page path, so it does not
    follow a moved page.

  An `evidence` edge therefore also connects a page using a supporting source
  to a page using a contradicting one. One pair can share several records.

## Direction

`link`, `dependency` and `supersession` edges are directed, relative to the
`via` page: `out` means `via` declares the neighbor, `in` means the neighbor
declares `via`. `evidence` edges have no direction. They are reported as
`undirected` and are included for **every** `--direction` value; use `--kind`
to leave them out.

## Output

```json
{"page": "wiki/other.md", "distance": 1, "status": "draft",
 "contentHash": "<raw sha256>", "omittedEdges": 0,
 "edges": [{"kind": "dependency", "direction": "out", "via": "wiki/topic.md", "resolution": "resolved"},
           {"kind": "evidence", "direction": "undirected", "via": "wiki/topic.md", "record": "claim-example"}]}
```

Traversal is breadth-first and deterministic. Each page appears once, at its
shortest distance; the seed is never its own neighbor, so cycles end. `edges`
lists all selected edges from pages one step closer to the seed. `items` are
ordered by distance, then path. `status` is the page's declared `status`, or
null. `seed`, `total` (neighbors found before `--limit`), `depth`,
`direction`, `kinds` and `limit` are also reported.

## Limits and what is cut

- `limitTruncated`: more neighbors were found than `--limit`.
- `depthTruncated`: a page at the maximum depth has a further neighbor, including
  one connected only through a record too large to expand.
- `skippedGroups`: a ledger record shared by more than 64 pages (the whole
  record is not expanded), or a page other than the seed with more than 64
  neighbors (it is listed, but traversal does not continue through it). The
  first 100 are named; `skippedGroupCount` counts all.
- `omittedEdges`: at most 20 edges are shown per neighbor.
- `policyOmitted`: present and true when a `no-search` or `withdrawn` page
  ([retrieval policy](retrieval-policy.md)) was left out. Such pages are not
  listed, traversed, counted in `skippedGroups` or named; links to them are not
  `missing`. A `withdrawn` seed is refused and a `no-search` seed is accepted.
- `truncated`: any of the above happened.

`unresolved` counts, per selected kind, the declarations that could not be
resolved on the pages that were expanded (the seed and, for depth above 1,
listed pages closer than the maximum depth that were not skipped). It does not
depend on `--direction`. `ambiguous` covers several matching pages or an
unusable page ID. For links, `missing` means no single scanned page: it
includes links to index pages, `log.md`, attachments and files outside
`wiki/`. For evidence it counts references to absent ledger records.

The command refuses, instead of returning a partial graph, above 1,000 pages,
10,000 ledger records (the CLI's ledger reader stops at 1,000), 50,000 edges
and ledger memberships, or a 512 KiB report, and when a dependency declaration
is invalid. The link scan shares review's deterministic work budget: a page
costs about its length times three times its count of `[`, and the total may
not exceed 100,000,000. Large or densely linked vaults can exceed it well below
1,000 pages (for example, about 400 pages of 4 KB with 10 wikilinks each). Run
with `--kind dependency --kind supersession --kind evidence` to skip link
parsing.

## Measurement

`python3 tests/test_evidence_neighbors.py --measure 1` (or `3`) builds a
synthetic vault of 1,000 pages of about 1 KB, each with four links, one
dependency and one claim shared by 20 pages, then reports the median of five
warm runs, including the ledger read and page scan, and the peak RSS. On an
Apple M4, macOS 27.3, Python 3.14.11 (timings vary by machine and load):

| Depth | Whole run | Of which neighbors | Peak RSS | Neighbors found / shown |
| --- | --- | --- | --- | --- |
| 1 | 2.75 s | 0.60 s | 49 MiB | 26 / 26 |
| 3 | 2.76 s | 0.61 s | 50 MiB | 373 / 50 |
