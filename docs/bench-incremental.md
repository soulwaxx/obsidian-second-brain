# Incremental BM25 comparison (A11 versus A07 corpus)

## Decision

**Go for an explicit, optional update; no-go for treating these timings as a
reason to replace automatic full builds.** On this synthetic workload the
one-change update was 23–33% faster than a contemporaneous full build, but was
still 0.70–6.74 s at 1k–10k pages. It reads and hashes every source twice,
validates and repacks all postings, and republishes both views; it is not an
O(changes) update. Legacy, invalid or incompatible caches take the full-build
fallback. Performance at 50k, on real vaults, and on other filesystems remains
unmeasured here; do not infer a startup deadline or latency guarantee.

## Reproducer and method

From the repository root, with the package's normal Python dependencies:

```sh
python3 tests/bench_incremental.py --sizes 1000,5000,10000 --repeats 3
```

The first-party script imports the same `page()` generator used by
`tests/bench_scale.py` (A07): short, repetitive English pages, 100 directories,
and the same first page changed. It creates a disposable synthetic vault and
isolates HOME, config, and state for every spawned worker; no model, network,
real vault or Git write is used. It first seeds the update index, then rewrites
one page with a different suffix before each pair of measurements. Full build
and incremental update use separate index outputs in the same vault. Every
operation runs in a newly spawned Python process, excluding interpreter startup,
imports, fixture creation, source editing and cleanup from the timed interval.
The paired order alternates; the filesystem cache is warm, not cold. Each timed
operation includes the actual index publication, including deep source hashing,
the final deep publication check, sidecar and primary encoding and fsync. Both
methods verify the returned document count; this benchmark itself does not
compare rankings. Randomized current/historical index and query parity is
covered separately by `tests/test_bm25_incremental.py`.

This is a contemporaneous full-build comparison on the A07 corpus, **not** a
comparison against A07's previously recorded elapsed values: implementation,
machine load, and benchmark procedure differ. Both measurements use the same
current working-tree code, including the added primary integrity digest. A07's
published baseline and its separate search and semantic methodology are in
`docs/bench-scale.md`.

## Results

One local run on Apple M4, 16 GiB, macOS 27.3 arm64, Python 3.14.10; shared
working checkout based on `00154ea` with the A11 race fix and this reproducer
uncommitted. Three samples per size, in seconds; not a CI threshold.

| Pages | Full build samples | Update samples | Median full | Median update | Median reduction |
|---:|---|---|---:|---:|---:|
| 1,000 | 1.007, 1.219, 1.047 | 0.709, 0.677, 0.702 | 1.047 | 0.702 | 33.0% |
| 5,000 | 5.384, 4.820, 4.925 | 3.549, 3.518, 3.415 | 4.925 | 3.518 | 28.6% |
| 10,000 | 8.776, 8.701, 9.545 | 6.737, 6.665, 6.815 | 8.776 | 6.737 | 23.2% |

## Limits

Three paired samples do not establish percentiles; there was no CPU isolation,
OS cache flush, memory measurement, 50k run, concurrent-writer load, or
comparison across storage devices. Corpus repetition, document size, language,
vocabulary, historical content, change count, OS and filesystem can materially
alter both absolute times and the savings. The measured case always has a valid
cache and one edited page; it excludes first use, migration/fallback, additions,
deletions and renames. Concurrent replacement is refused by the pinned
publication identity check, including the full fallback path; interruption and
parity tests are focused regression evidence, not proof against every race.
