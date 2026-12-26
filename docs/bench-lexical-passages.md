# Synthetic lexical passage experiment (#145 PR5)

**Decision: no-go for rollout.** Page-first selection finds the deliberately late
answers while preserving the existing page ordering in this small fixture. That
is promising, not sufficient evidence for a production change: the examples are
highly repetitive and constructed for this experiment, and the prototype does
not implement the runtime's safety and freshness contract. Full chunk BM25 also
changed ranking on one query. No runtime behavior or persistent cache changes
are proposed here.

## Reproduce

From the checkout, with the existing Python runtime dependencies installed:

```sh
python3 -m unittest discover -s tests -p test_bench_lexical_passages.py -v
python3 tests/bench_lexical_passages.py
```

The executable creates a temporary synthetic vault and isolated HOME, config and
state locations, builds its BM25 index there, prints aggregate JSON, and removes
the temporary tree. It makes no model or network calls and reads no real vault.
The Python script owns the deterministic fixture and gold; there are 12 long
pages, 12 current English queries (the required paired query fields are identical,
not a language evaluation), 12 late answer spans, and one long keyword distractor.
Gold includes source hashes, full coverage of each target page, answer support and
current/neither labels; the existing evaluator validates it and judges evidence.
The content is invented and not sampled from personal material.

## Methods

* **Existing:** production page BM25 and its usual first matching-line excerpt.
* **First:** preserve that exact page ordering, but use the first heading-aware
  chunk per page and the existing lexical excerpt selection within it.
* **Page-first:** preserve exactly the production top-10 page ordering. Only
  the retrieved pages are read and chunked, and a fresh in-memory BM25
  index is built over those chunks for that query. Choose each page's highest-
  ranked matching chunk and use the same lexical excerpt selection within it.
  If no chunk matches, retain the production result. Noncandidate chunks and
  the full-corpus index are neither accessed nor scored.
* **Full-chunk:** rank every chunk by BM25, take the best chunk per page in
  ranked order, deduplicate pages and retain the top 10.

Chunks are from the existing 1,800-character heading baseline, scored with the
production tokenizer, postings and BM25 query implementation (including exact
and alias backfill), over projected current text. Page-first corpus statistics
are computed over candidate chunks only, so their scores can differ from the
separately built full-corpus comparator. The first arm reuses candidate chunks,
without scoring them. Source reads preserve CRLF character coordinates. The
full page is projected before chunking; excerpt selection operates on that
already-projected slice without a second projection (the excerpt helper's
`historical=True` bypasses reprojection, not the current-query policy). This
preserves fenced literals even when a chunk starts inside an oversized fence.
Excerpt coordinates refer to the original source; evaluator checks bind the
rendered text to those coordinates. Focused CRLF and oversized-fence tests cover
these properties, but they are not included in the benchmark's quality counts.
The evaluator's existing `page_metrics`
and `evidence_metrics` judge the rendered excerpts and full selected spans.
Only target pages are judged; non-targets are unjudgeable. Answer hit counts a
supported, current answer fully visible within any top-10 result, not just page
recall. Unjudgeable is not a miss. Full-span answer hit concerns the selected
read span even if its answer is not in the displayed excerpt.

## Recorded run

macOS Darwin arm64, Python 3.14.10; one local run, 12 queries, 40 chunks.
Counts below are out of 12; ranking parity means the *entire ordered top-10 page
list* equals existing, not merely the top page.

| Method | Page hit@1 | Page hit@10 | Excerpt answer hit | Excerpt unjudgeable | Full-span answer hit | Ranking parity |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Existing | 12 | 12 | 0 | 12 | 0 | 12 |
| First | 12 | 12 | 0 | 12 | 0 | 12 |
| Page-first | 12 | 12 | 12 | 0 | 12 | 12 |
| Full-chunk | 11 | 12 | 12 | 0 | 12 | 11 |

The early partial query match makes the existing and first excerpts miss the late
answer; the distractor's concentrated terms move it above the target in one
full-chunk ranking. Existing answer-hit results are unjudgeable, **not twelve
confirmed incorrect answers**. Full-span zeros likewise do not by themselves
establish incorrectness. Exact parity for page-first follows from construction,
not a general proof about a future integration.

Each query returned 10 candidate pages containing 31 chunks; the complete corpus
had 40 chunks. Median production page search was 10.18 ms. Candidate-only
selection took a further 10.82 ms median, including candidate page reads,
chunking, index construction, scoring and rendering. The separate full-corpus
index took 12.78 ms to build once; its median query and render time was 0.42 ms.
These operations do different work: the full index is reused while page-first
rebuilds per query. The full index was built before query timing, warming the
process and filesystem. These are single-run, small-corpus measurements, not
end-to-end comparisons or deployment estimates; memory was not measured. Results
and timings vary by machine.

## Limitations, safety, and rollback

The fixture gives no representative quality, confidence interval, multilingual,
historical-date, strike-through, correction, metadata, adversarial Markdown,
large-scale memory, cold-start, or concurrent-update evidence. A selected chunk
can expose misleading or truncated context; current answer visibility is not
proof of correctness. No claim is made about ranking beyond this fixture.

Before reconsidering rollout, evaluate diverse reviewed held-out synthetic or
owner-authorized data using the existing evaluator, including temporal and
correction judgments, ranking regressions, resource costs and source mutation.
A separate reviewed production implementation would need bounded resource use,
verified source hashes and offsets, current/historical projection and date
policy, existing eligibility/filters and cache freshness, safe failure back to
the shipped page result, and privacy-preserving local operation. Do not treat
this experimental in-memory ranking as an authorized search or read path.

There is nothing to roll back in runtime: remove these three experiment files
if the experiment is abandoned. Any future rollout must provide an explicit
switch back to the existing page BM25 behavior, avoid losing source data, and
rebuild only disposable derived indexes as appropriate after rollback.
