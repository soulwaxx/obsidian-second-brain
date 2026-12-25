# Synthetic retrieval scale baseline (A07)

Run `python3 tests/bench_scale.py` from the checkout. The default runs 1,000,
5,000, 10,000 and 50,000 pages; `--sizes 1000,5000` selects sizes and
`--dimensions 128` sets synthetic vector dimensionality. It needs the normal
Python retrieval dependencies. `python3 -m unittest discover -s tests -p
test_bench_scale.py -v` runs the small offline contract tests, not the scale run.
Each size creates and removes a separate temporary vault, HOME, config selection,
and XDG state/config paths. An inherited vault override is removed. No model,
network, personal vault, Git write, or runtime code change is used. It writes
only temporary fixtures and prints JSON to stdout. Allow substantial disk and
memory (at least ~1 GiB process RSS at 50k on this machine).

## Method

Deterministic English note templates (roughly 400 characters) are spread across
100 directories. Each has frontmatter, a heading, and two paragraphs, with a
rare three-token query in every 97th page and three other rotating topics. Page
numbers and group names vary. The benchmark calls the real BM25 builder and
search API in fresh child processes, verifies a result and freshness, modifies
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
`auto_recall.recall`, requiring a returned block, and call the real hybrid size
gate twice: with the full 3 s recall deadline and with that measured complete
BM25 recall time subtracted. The latter is a conservative proxy, not a timed
end-to-end hybrid recall (the real gate occurs before final formatting). The
production gate reserves 0.5 s, requires at least 0.2 s, and budgets 24 MiB/s.
If admitted, an offline stub returns immediately instead of contacting a model;
`fallback: None` indicates the stub was reached, **not** a successful semantic
search. A skip is the real gate decision for those bytes and that remaining
time. Parse timing alone cannot establish that an actual hybrid attempt meets
the deadline.

## Measured results

One run on Apple M4, 16 GiB RAM, macOS 27.3 arm64, Python 3.14.10; source
checkout based on `92fe8291efc912c280de4979ebc30548b55f6ada`. The shared
checkout may contain concurrent independent changes; these numbers are a
single local baseline, not a CI threshold. Times are seconds, memory MiB;
process peaks include startup state. Values rounded; cache sizes are bytes.

| Pages | Build s / peak MiB | First search s | Second search s | Search peak MiB | Changed first s | Rebuild s / peak MiB |
|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 0.550 / 45.3 | 0.0166 | 0.0138 | 34.0 | 0.0133 | 0.543 / 45.3 |
| 5,000 | 2.721 / 108.7 | 0.0509 | 0.0448 | 49.9 | 0.0364 | 2.740 / 108.8 |
| 10,000 | 5.512 / 180.7 | 0.0881 | 0.0865 | 69.5 | 0.0658 | 5.488 / 180.5 |
| 50,000 | 30.572 / 900.3 | 0.4330 | 0.4445 | 227.1 | 0.3012 | 28.724 / 898.7 |

All original and post-rebuild searches were `current-by-stat`; changed searches
were `stale`. Post-rebuild first/second search times were respectively
0.0170/0.0140, 0.0489/0.0441, 0.0925/0.0894, and 0.4326/0.4483 s.

| Pages | Synthetic cache bytes | JSON parse s | Semantic process peak MiB | BM25 recall s | Gate full / after recall |
|---:|---:|---:|---:|---:|---|
| 1,000 | 2,276,036 | 0.0157 | 44.4 | 0.0296 | admitted / admitted |
| 5,000 | 11,384,350 | 0.0788 | 109.2 | 0.0683 | admitted / admitted |
| 10,000 | 22,769,722 | 0.1566 | 190.7 | 0.1110 | admitted / admitted |
| 50,000 | 113,892,750 | 0.8310 | 845.4 | 0.4600 | skipped / skipped |

At 50k the production gate allowed approximately 62.9 MB with the full
budget, or 51.3 MB after the measured BM25 recall proxy, below the 113.9 MB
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
