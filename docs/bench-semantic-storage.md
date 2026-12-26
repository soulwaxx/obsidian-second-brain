# Synthetic semantic storage experiment (#145 PR5)

**Decision: no-go for rollout.** The binary SQLite prototype reduced fixture
read-and-score latency and size, but this is not a production-cache comparison.
The candidate bound also excluded a known relevant page. Neither these numbers
nor the transaction tests establish production recall, safe migration, or crash
recovery. Keep the existing JSON runtime unchanged. This is an offline experiment,
not an implementation or a recommendation to ship a storage switch.

## Reproduce

From the repository root, with the existing Python environment (no new
packages or service):

```sh
python3 -m unittest discover -s tests -p test_bench_semantic_storage.py -v
python3 tests/bench_semantic_storage.py
```

Only synthetic text and seeded vectors are created in a temporary directory,
which is removed after the run. No vault, endpoint, downloads, or model is used.
The existing evaluator's `page_metrics` and production
`score_semantic_pages` are used for page ranking and recall; this is not a new
retrieval evaluator. The experiment directly supplies synthetic prevalidated
chunks, bypassing cache loading, model identity, source-span validation,
embedding and BM25. It does not evaluate natural-language quality.

The fixture has 500 pages, one chunk per page, 128-dimensional random vectors
(seed 145), and three queries using a target page's exact vector. The candidate
set is the first 40 page paths, **not** BM25 results; two targets are in it and
one is not. Full-corpus scores give the reference; both storage readers feed the
same 40 candidates into the production scorer. SQLite stores binary little-endian
float64 vectors, not quantized floats; JSON contains the same values. The reader
rejects more than 40 requested paths and performs indexed lookups inside one read
transaction. The fixed fixture has at most one row per page: this does not bound
bytes or rows for arbitrary real pages. It measures read plus scoring, including
source eligibility and hash checks, not a complete search. JSON reads and parses
the entire synthetic file on each query, then selects the same pages.

## Recorded result

One run on Darwin arm64, Python 3.14.10 and SQLite 3.54.1; warm process and
filesystem cache, seven read-and-score repetitions per query (21 samples per
storage). Timings are wall-clock milliseconds and will vary with the machine.
The build timings are single samples and exclude fixture creation, embeddings,
and source scanning. SQLite rebuild replaces the rows in the existing database.

| Measure | Synthetic JSON | Prototype SQLite |
| --- | ---: | ---: |
| Median bounded read and score | 12.431 ms | 3.301 ms |
| File size after completed build | 1,359,249 bytes | 716,800 bytes |
| Initial serialization/publication | 18.495 ms | 3.249 ms |
| Full replacement rebuild | not measured | 3.095 ms |

Sizes exclude temporary transaction journals and peak build space. These are
simplified representations: neither contains the production JSON cache's full
identity, settings, coverage, or exact-input vector pool. Compression, realistic
vector dimensions, multiple chunks, cold starts, memory, full-corpus SQLite reads,
concurrent load, different filesystems, and end-to-end search were not measured.
Do not extrapolate the speed or space ratio to deployed caches.

Both storage paths produced identical bounded rankings for all three queries.
For both in-bound targets, full and bounded recall@1 and recall@10 were 1; for
the out-of-bound target, full recall@1/10 was 1 and bounded recall@1/10 was 0.
Thus aggregate recall@10 is 3/3 full versus 2/3 bounded on this deliberately
constructed fixture. Equal storage rankings do not imply that bounded candidate
selection preserves full semantic recall, nor that an actual lexical shortlist
will lose or retain the same pages.

## Atomicity, coexistence, and rollback

The prototype writes rows and a generation marker in a single SQLite transaction.
A separate connection observes the old rows and marker while a replacement is
uncommitted; injected failure rolls the transaction back, and a successful commit
exposes the replacement. The tests also delete and rebuild the disposable database
and verify the original JSON bytes remain unchanged. The bounded reader holds a
single read transaction across its lookups. These are local functional tests, not
power-loss, concurrent-writer, filesystem, or production migration guarantees.
The prototype has no runtime integration, identity checking, safety gate,
schema migration, fallback, or incremental input-vector reuse.

A future proposal must preserve JSON as the served rollback path during a staged
build, verify complete model/profile/source identity before a single atomic
publication, respect existing state layout and exclusion rules, and fail closed to
the existing lexical/JSON behavior on incompatibility or corruption. Rollback
must not overwrite concurrent state; preserve the previous compatible JSON cache
or explicitly rebuild it with the existing supported builder. Rebuild only derived
cache data, never source pages, and account for peak coexistence/journal space.
Those are requirements for future engineering, **not capabilities delivered here**.
Before reconsidering rollout, measure actual first-party cache shapes and bounded
candidate recall with the existing evaluator on separately authorized data, define
acceptable recall and latency thresholds, and test interrupted/crashed builds,
concurrent readers/writers, corruption, migrations, rollback and rebuild on
supported platforms. No real vault was accessed in this experiment.
