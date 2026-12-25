# Synthetic retrieval scale baseline (A07)

Run `python3 tests/bench_scale.py` from the checkout. The default runs 1,000,
5,000, 10,000 and 50,000 pages; `--sizes 1000,5000` selects sizes and
`--dimensions 128` sets synthetic vector dimensionality. It needs the normal
Python retrieval dependencies. `python3 -m unittest discover -s tests -p
test_bench_scale.py -v` runs the small offline contract tests, not the scale run.
Each size creates and removes a separate temporary vault, HOME, config selection,
and XDG state/config paths. An inherited vault override is removed. Stage workers
are internal spawned processes; there is no CLI for selecting an existing vault. No model,
network, personal vault, Git write, or runtime code change is used. It writes
only temporary fixtures and prints JSON to stdout. Allow substantial disk and
memory (at least ~1 GiB process RSS at 50k on this machine).

## Method

Deterministic English note templates (roughly 400 characters) are spread across
100 directories. Each has frontmatter, a heading, and two paragraphs, with a
rare three-token query in every 97th page and three other rotating topics. Page
numbers and group names vary. The benchmark calls the real BM25 builder and
search API in fresh spawned child processes, verifies a result and freshness, modifies
one source, checks for `stale`, fully rebuilds, and verifies freshness again.
The changed source is the first in scan order: this is an early-exit stale
check, not the worst case or incremental indexing. The second search is in the
same child as the first. "Cold" here means a **new process**, not a cold disk:
the build and filesystem cache have already touched files; the second search
is warm in-process. Times exclude process startup/import, fixture generation,
and cleanup; BM25 search includes index loading, freshness, and result
construction. Rebuild is a full rebuild. Peak RSS is process high-water mark,
including imports and allocations before the operation, from `getrusage`; it is
not incremental heap or system-wide memory.

For the semantic budget, an offline cache-shaped JSON payload contains one
chunk and one separately stored input vector per page, each 128 dimensions,
plus synthetic text and hashes. Vectors are deterministic repeated numeric
values, not embeddings. The payload is representative of the two vector copies
and JSON overhead, **not a valid model cache**: no inference, cache identity
verification, validation, scoring, or semantic quality is measured. We time a
full JSON read/parse and its process peak RSS. Then we time an actual BM25-only
`auto_recall.recall`, recording elapsed time, outcome and whether a block was
returned. If there is no block (including a timeout), both hybrid admission
results are marked not applicable and the report continues. Otherwise we call
the real hybrid size gate twice: with the full 3 s recall deadline and with that measured complete
BM25 recall time subtracted. The latter is a conservative proxy, not a timed
end-to-end hybrid recall (the real gate occurs before final formatting). The
production gate reserves 0.5 s, requires at least 0.2 s, and budgets 24 MiB/s.
If admitted, an offline stub returns immediately instead of contacting a model;
`fallback: None` indicates the stub was reached, **not** a successful semantic
search. A skip is the real gate decision for those bytes and that remaining
time. Parse timing alone cannot establish that an actual hybrid attempt meets
the deadline.

## Measured results

One run on Apple M4, 16 GiB RAM, macOS 27.3 arm64, Python 3.14.10. The
measurements are from the spawned-worker rerun in a shared working checkout
before the benchmark fixes were committed, not from a clean checkout of a
particular commit. The benchmark script used in that rerun matches the committed
reproducer at `c7364c3e9e48d3d623d8af23ded29b0c22036c6e`; concurrent checkout
changes mean the complete measured source tree is not independently pinned.
These numbers are a single local baseline, not a CI threshold. Times are
seconds, memory MiB; process peaks include startup state. Values rounded; cache
sizes are bytes.

| Pages | Build s / peak MiB | First search s | Second search s | Search peak MiB | Changed first s | Rebuild s / peak MiB |
|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 0.528 / 46.2 | 0.0168 | 0.0141 | 35.9 | 0.0129 | 0.536 / 46.2 |
| 5,000 | 2.648 / 109.5 | 0.0478 | 0.0428 | 52.7 | 0.0359 | 2.671 / 110.0 |
| 10,000 | 5.453 / 181.7 | 0.0865 | 0.0825 | 70.3 | 0.0629 | 5.491 / 181.9 |
| 50,000 | 31.846 / 899.5 | 0.4413 | 0.4469 | 229.1 | 0.3027 | 32.446 / 899.6 |

All original and post-rebuild searches were `current-by-stat`; changed searches
were `stale`. Post-rebuild first/second search times were respectively
0.0163/0.0136, 0.0484/0.0432, 0.0868/0.0838, and 0.4360/0.4401 s.

| Pages | Synthetic cache bytes | JSON parse s | Semantic process peak MiB | BM25 recall s | Gate full / after recall |
|---:|---:|---:|---:|---:|---|
| 1,000 | 2,276,036 | 0.0154 | 45.7 | 0.0286 | admitted / admitted |
| 5,000 | 11,384,350 | 0.0755 | 110.6 | 0.0658 | admitted / admitted |
| 10,000 | 22,769,722 | 0.1597 | 191.9 | 0.1119 | admitted / admitted |
| 50,000 | 113,892,750 | 0.8144 | 847.1 | 0.4553 | skipped / skipped |

All four BM25 recall outcomes were `completed` with a block. At 50k the production gate allowed approximately 62.9 MB with the full
budget, or 51.5 MB after the measured BM25 recall proxy, below the 113.9 MB
payload. The much faster parse observed here does not include semantic page
validation, scoring or model latency; the guard is intentionally conservative.

## Limitations

One sample per size, no percentiles, no OS cache flush, no CPU isolation, and
no network/model means these figures are not production latency guarantees.
The corpus is repetitive, short and ASCII; real pages, longer or multilingual
content, vocabulary, vector dimensions, number of chunks/inputs, historical
content, storage and hardware can substantially change cost. No answer-quality
or semantic-recall accuracy is tested. The benchmark does not test concurrent
writers, cold filesystem IO, multiple queries, changed-file position, model
inference, or actual end-to-end hybrid recall. Compare like-for-like runs and
measure those separately before making deployment or budget decisions.
