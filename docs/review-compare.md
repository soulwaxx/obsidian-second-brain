# Compare list: nearest pages

```sh
obsidian-second-brain review scan --vault /path/to/vault --kind compare --limit 20 --json
```

The [duplicate](review-duplicate.md) and [contradiction](review-contradiction.md) checks only accept nearly identical text or single sentences, so they miss rewritten copies and pages that disagree over several sentences. The compare list does not judge anything. It names pages that are close in wording so that a person can read them side by side. A listed pair may repeat content, conflict, or have nothing wrong with it. A pair that is not listed proves nothing.

It is offline and read-only, and uses no model, embeddings, network or cache. It appears only with `--kind compare`; scans without it are unchanged.

## Using the list

1. Run the scan. Pairs are ordered by similarity, the closest first. `--limit`, `--page` and `--prefix` work as for [other kinds](review.md#bounded-ranked-and-scoped-scans), and `total` and `truncated` say what was left out.
2. Read both pages through their `evidence` references. Each reference covers the whole current body, which is the text that was compared. It can be longer than one read returns; follow the `continuation` in the read result.
3. Decide yourself. Make any change through the usual reviewed wiki writing workflow.

`--page` lists that page's nearest pages and also the pages that chose it, so it can show more than two. `--classifications` works with `--kind compare`; labels are checked against the compare candidates only, so a label for another kind is refused. The [classification](review-classify.md) limit of 1,000 records still applies.

`review inbox scan --kind compare` is refused. An ordinary inbox scan refreshes stored items from the four other kinds and would mark stored compare items inactive.

## How pages are chosen

- Each page's whole body is compared, without frontmatter. Code blocks, inline code, HTML comments and struck-through text do not count.
- Words are lowercased. Single characters, common function words, wiki boilerplate such as `page`, `project` and `status`, and the link leftovers `http`, `https`, `www`, `com` and `md` are removed. Plain English endings (`-s`, `-ed`, `-ing`, `-ies`, a final `-e`) are stripped; there are no rules for other languages. Chinese, Japanese and Korean text is matched by character pairs.
- Each word is weighted `(1 + log tf) * log((N + 1) / (df + 0.5))`, where `tf` is its count on the page, `N` the number of pages and `df` the number of pages that use it. Pages are compared by cosine similarity.
- Each page takes its two nearest pages. The list is the union of those pairs. Ties are broken by path.
- A neighbour must share at least two words; bare numbers do not count, so dates alone do not link pages. A page with no such neighbour gets none. This is a floor against coincidence, not a similarity threshold. A compound word such as `GitHub` or `snake_case` also counts as its parts, so one such word alone can pass it.

The `reason` is the same for every pair: "These pages are close in wording; compare them for repeated or conflicting content." The identity depends on the kind and the two paths. The `evidenceHash` changes when either file changes.

### Why the whole body

The other kinds cite the first 3,000 characters of each page. Comparing only that passage would miss repeated or conflicting text further down a long page. Comparing the whole body but citing only the passage would hide from the reader why the pages are close. So the compare references cover the whole body. For pages whose body fits in 3,000 characters the references are the same as for other kinds.

## Limits

- Wording is all it sees. Pages that say the same thing in different words can be missed, and pages built from the same template can be listed although they have nothing to compare.
- Two neighbours per page. A page with three copies shows only some of the pairs; run the scan again after merging.
- A word used on more than 64 pages links no pages, and each page keeps its 128 heaviest words that another page also uses. Both bounds can only lower a similarity, and in a large vault can drop a neighbour.
- The scan refuses the same oversized vaults as [pair selection](review-pairs.md) (1,000 pages, 256 KiB per file, 16 MiB read in total, link scan work). It does not use pair selection's 5,000-pair cut, and `pairLimitReached` is always `false`.
- The list holds at most two pairs for every page in the vault. That is a long reading list on a large vault: use `--limit`, `--page` or `--prefix`.

## Development results

`python3 tests/experiment_review_volume.py` reports the list on the 69-page synthetic set in `tests/fixtures/review-volume` (agent-authored labels, not human-validated). Only pairs inside the Tidewren and Papercairn projects were used during development. The whole set is scanned, and two neighbours per page was fixed beforehand.

| Development pairs | Useful pairs listed | Missed |
| --- | ---: | --- |
| duplicate | 2 of 2 | none |
| contradiction | 3 of 4 | `tidewren-export` and `tidewren-offline-storage` |
| outdated | 3 of 4 | the archived Papercairn shared-folder preview and `papercairn-preview-builds` |

The list has 103 pairs for the whole set and 42 inside the two development projects. Of those 42, 8 are labeled useful duplicate, contradiction or outdated pairs and 12 are useful for any kind: most pairs a reader opens need no change. The strict duplicate and contradiction checks emit none of the development duplicates and contradictions.

All development pages are shorter than 3,000 characters, so comparing only the passage gives the same list: these results cannot show whether the whole body helps. Removing the two word bounds also gives the same list.

## Held-out result and go/no-go

Scored once, after the design was fixed. Reproduce with `python3 tests/experiment_review_volume.py --projects copperloom mossbell` (or `--projects all`).

| Useful pairs listed | Held-out projects | Whole set |
| --- | ---: | ---: |
| duplicate | 4 of 4 | 6 of 7 |
| contradiction | 2 of 3 | 5 of 7 |
| outdated | 3 of 3 | 6 of 7 |
| list size | 51 | 103 |

The missed held-out contradiction is `copperloom-job-leases` and `copperloom-worker-guide`. The missed duplicate is the pair of cross-project pages on repeat-safe requests, `idempotency-keys` and `safe-retries-with-request-tokens`. Useful pairs were spread over positions 2 to 94, so a short `--limit` hides some of them.

**Independent classification.** A separate agent, given only the page texts and all 103 pairs in shuffled order, chose `duplicate`, `contradiction`, `outdated` or `none` for each. It gave all 17 useful pairs the right label and raised no false alarm on the other 86. The labels and the judgment both come from language models, and the pages are short, tidy and synthetic: expect worse results on a real wiki.

- **Go** as an explicit reading list whose pairs a person or agent reads and judges.
- **No-go** for automatic invocation, for treating a listed pair as a finding, and for the inbox.

## Cost

On an Apple M4, macOS 27.3, Python 3.14.11, warm cache. "Before" is e860600. The first vault is the generated 1,000-page benchmark in [review](review.md#cost) (short pages; median of five runs). The second has 1,000 pages of about 8 KiB each, 8.1 MB of body text from a 20,000-word vocabulary, close to the read budget (median of three runs).

| Vault and scan | Time | Peak RSS | Output |
| --- | ---: | ---: | ---: |
| short pages, default, before | 2.039 s | 131.8 MiB | 2,476,169 bytes, 3,980 candidates |
| short pages, default, now | 1.990 s | 127.9 MiB | byte-identical |
| short pages, `--kind compare` | 1.258 s | 52.8 MiB | 935,913 bytes, 1,529 candidates |
| short pages, `--kind compare --limit 50` | 1.259 s | 51.4 MiB | 30,724 bytes, 50 candidates |
| long pages, default, before | 11.226 s | 216.9 MiB | 3,085,063 bytes, 5,000 candidates |
| long pages, default, now | 11.174 s | 212.7 MiB | byte-identical |
| long pages, `--kind compare` | 7.059 s | 178.5 MiB | 870,595 bytes, 1,427 candidates |

The default differences are within run-to-run variation.
