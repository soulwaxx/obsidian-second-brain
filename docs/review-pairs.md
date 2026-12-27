# Review pair retrieval

`review_pairs.pairs(vault: Path)` is an offline, read-only helper for an explicit CLI review workflow. It returns pairs of dictionaries with canonical `page`, projected `text`, offset-preserving masked `prose`, hash-bound current `readRef`, parsed `metadata`, a set of canonical whole-page `links`, and a set of canonical `passageLinks`. It makes no factual determination and does not write wiki pages or contact a service.

Each page contributes its first 3,000 current-projected body characters. Sparse token overlap uses corpus-weighted terms from `prose`, at most 128 terms per page and inverted lists of at most 64 pages; ubiquitous terms are skipped. Explicit uniquely resolved links across the **entire** page also nominate pairs. Links use the existing compatibility resolver, including supported Markdown and wikilinks and aliases; ambiguous, hidden, generated, external, unsupported and unresolved targets are not inferred. This is not Obsidian's native graph. CommonMark reference links and HTML anchors are not resolved. A link can nominate a pair even when the passage does not itself contain the link.

The catalog excludes hidden and reserved pages and rejects unsafe aliases. The scan refuses more than 1,000 pages, maintenance's 256 KiB per-file and 16 MiB total read budgets (including verification), 20,000 distinct link edges, or 100 million link-scan work units. It returns at most 5,000 highest-ranked pairs, with deterministic tie breaking. These caps, the passage window, and skipped common terms can omit relevant pairs; absence is not evidence of absence. The source hash and decoded character offsets are checked again against the current projection and the catalog snapshot before return. Concurrent changes refuse the run, but a subsequent edit can make a returned reference stale; consumers must re-read with the hash. Scores are retrieval heuristics, not semantic or factual verification.

`passageLinks` is a conservative subset of `links`: it contains uniquely resolved body links whose complete physical line is within the returned `readRef` span. The existing link parser and resolver are reused; the link must also parse on that single complete line. Frontmatter links, code examples, ambiguous targets, multiline links, and links on a line cut by either passage boundary are excluded, even when part of such a link is visible. This may omit genuine links. Offsets refer to the current-projected source, not a separately normalized string; `text` remains exactly the selected read's text.

`prose` masks code examples and HTML comments with spaces, preserving passage offsets and line breaks. It is for advisory scoring, not a replacement for hash-bound `text`; hidden text cannot by itself generate token-overlap pairs.

The scan charges a deterministic whole-page work proxy before parsing: for each page of `n` projected characters and `b` opening brackets, `n * (3*b + 1) + b*b`. It covers cross-line restarts, repeated prefix scans and link interactions, including unresolved images. It is not a timer or exact operation count. The cap can refuse a link-dense but otherwise valid vault. The compatibility parser indexes newline positions and image embeds; upstream lint can still rescan prefixes, so the bound remains necessary.

A caller that passes a `stats` dictionary also receives a `usefulness` score per returned pair and `pairLimitReached`, used only by [bounded review scans](review.md#bounded-ranked-and-scoped-scans). Which pairs are returned, and their order, do not change.

## Shared-link context

In addition to direct links and token overlap, two pages can be nominated by a shared uniquely resolved outgoing link to the same third page. This second-order graph signal works even when their passages have distinct vocabulary and neither links to the other. It is a contextual hint, not proof of semantic equivalence. Links outside the passage can contribute; the evidence remains the bounded passage, so a reviewer may need to inspect the full pages. Context targets can have empty passages, but a page with an empty or whitespace-only projected passage is never returned as evidence.

For each target, at most 64 eligible source pages are expanded; larger incoming lists are skipped, not truncated. The existing 20,000-edge and 1,000-page limits bound the context index and work, and the 5,000-pair output cap still applies across all signals. A common hub or an unresolved or ambiguous target cannot supply this signal. The rank uses corpus-weighted shared context alongside lexical and direct-link scores; ranking and caps can suppress otherwise valid suggestions.

## Reproducing the context benchmark

Run this exact command from the repository root with the pre-context implementation and again with the updated implementation. It creates and removes a synthetic disposable vault, makes no configuration or real-vault writes, and reports Python `tracemalloc` peak (not process RSS). Each group of ten pages links to one concept outside its evidence window; distinct `wordN` tokens prevent lexical overlap between the pages. The output count tests this fixture, not general retrieval quality.

```sh
PYTHONPATH=scripts python3 - <<'PY'
import tempfile, time, tracemalloc
from pathlib import Path
import review_pairs
with tempfile.TemporaryDirectory() as d:
    wiki = Path(d) / 'wiki'; wiki.mkdir()
    for i in range(30):
        (wiki / f'concept-{i:02}.md').write_text(f'---\ntype: concept\n---\nanchor{i}\n', encoding='utf-8')
    for i in range(300):
        (wiki / f'page-{i:03}.md').write_text(f'---\ntype: concept\n---\nword{i}\n' + ' ' * 3100 + f'\n[[concept-{i % 30:02}]]\n', encoding='utf-8')
    tracemalloc.start(); start = time.perf_counter()
    result = review_pairs.pairs(Path(d))
    elapsed = time.perf_counter() - start
    print(f'pages=330 pairs={len(result)} seconds={elapsed:.3f} peak_MiB={tracemalloc.get_traced_memory()[1]/1048576:.2f}')
PY
```

On macOS ARM64 with Python 3.14.10, the prior pair helper returned 300 direct-link pairs in 2.918 s with 4.39 MiB peak traced memory. The context and successor-edge implementation returned 1,650 pairs in 2.985 s with 4.69 MiB: the additional 1,350 are the 30 groups of 45 shared-context pairs. These single runs are illustrative, not timing gates; both versions include link parsing and source verification. The measured pre-context implementation was an uncommitted shared-checkout snapshot, not a recorded revision; reproducing that exact baseline requires a retained copy of that snapshot. This fixture has no successor declarations and does not measure successor-edge quality. No external model, embedding index or network service is used.

## Explicit successor metadata

A safely canonicalized `superseded_by` target that names an eligible page also nominates a pair, even without shared words or Markdown links. Resolution uses `review_outdated.successor`, the same rule used by the outdated advisor; missing, unsafe and non-catalog targets do not nominate a pair. This declaration is an advisory signal, not verification that either page is outdated. Successor edges count against the same 20,000-edge work limit and 5,000-pair output cap. Metadata declarations do not appear in the `links` set.

The returned `readRef` and `text` remain matched body passages so passage classifiers do not accidentally analyze frontmatter. To inspect the declaration or `status` supporting an outdated suggestion, call the existing selected read with the same `page` and `expectedHash`, `section: "metadata"` and `view: "current"` instead of the passage's `start` and `end`. A source edit invalidates both references; request fresh candidates rather than reading a changed page under the old hash. The selected read may require pagination for large frontmatter.

For example, set `VAULT`, `PAGE`, and `HASH` to the vault, page, and
`expectedHash` from the returned reference, then run:

```sh
obsidian-second-brain read --vault "$VAULT" --page "$PAGE" \
  --expected-hash "$HASH" --section metadata --view current --json
```


For the `passageLinks` change, the same benchmark above on macOS ARM64,
Python 3.14.10 measured 2.905 s and 4.69 MiB before, and 2.957 s and
4.79 MiB after (1,650 pairs in both). These single runs include no
passage-grounded links and do not assess link-detection quality; the
pre-change shared-checkout snapshot was not retained as a revision.

## Link-parser and masked-prose measurement

The existing 330-page synthetic fixture above measured 2.957 s and 4.79 MiB
before this change and 3.359 s and 5.66 MiB after, returning 1,650 pairs in
both runs (macOS ARM64, Python 3.14.10, single runs, traced Python allocations).
The added mask is retained per passage. This is not a timing gate, and the
fixture does not measure review quality. The pre-change snapshot was not
retained as a revision.

For a link-dense parser microbenchmark, run the following against the versions
being compared. This intentionally calls the compatibility parser directly,
not the bounded review entry point; the latter refuses the larger examples
before parsing. It uses only an in-memory synthetic page:

```sh
PYTHONPATH=scripts python3 - <<'PY'
import time, tracemalloc
from pathlib import Path
import maintenance, obsidian_compat
lint = maintenance.LINT
for n in (1000, 2000, 4000):
    text = '![alt](image.png)\n' * n
    fm = lint._parse_frontmatter(text)
    page = lint._Page('wiki/a.md', Path('/tmp/a.md'), text, text, fm,
                      frozenset(), frozenset(), True)
    tracemalloc.start(); start = time.perf_counter()
    result, _ = obsidian_compat._authored_links(page)
    elapsed = time.perf_counter() - start
    print(n, 'links', len(result), 'seconds', round(elapsed, 4),
          'peak_MiB', round(tracemalloc.get_traced_memory()[1] / 1048576, 2))
    tracemalloc.stop()
PY
```

Before, the 1k/2k/4k cases took 0.0499/0.1016/0.2261 s and
0.84/1.39/2.63 MiB peak; after, 0.0504/0.0917/0.1973 s and
0.93/1.50/2.87 MiB. The baseline was the uncommitted pre-change shared
checkout, not a retained revision. The deterministic work-budget test, not
these machine-dependent timings, checks bounded refusal.

## Retrieval policy

Pages that are [not discoverable](retrieval-policy.md) are read only to resolve
links by path and alias. They have no text, links or metadata in the result and
are not counted in term weights.
