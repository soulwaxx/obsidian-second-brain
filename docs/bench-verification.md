# A08: semantic source verification experiment

## Method

Run `python3 tests/bench_verification.py --pages 1000 --repeats 5` and
`python3 -m unittest discover -s tests -p test_bench_verification.py -v`.
The benchmark creates and destroys a temporary vault and cache; it uses only
synthetic pages and deterministic vectors. It stubs model identity, not source
validation, and does not contact a service or use a real profile. The actual
`retrieval._valid_semantic_pages` parses the cache, checks eligible paths,
model identity and settings, reads and hashes every page, validates each chunk
span and vector, and builds projected display sources. The actual
`score_semantic_pages` then checks eligibility and rereads and hashes every
validated page before scoring. A wrapper counts actual source reads; the first
validation pass is also profiled with cProfile. Timing includes profiler overhead
in the first validation sample, but reported medians cover all samples. It
excludes fixture construction, actual model identity verification, embedding,
lexical search and final result rendering. Warm local filesystem measurements
are not end-to-end search latency or a cold-cache benchmark.

The test-only prototype treats the validated pages and their source/hash as a
query-local snapshot, then performs a **fresh guarded full-content hash recheck**
before scoring and reuses the already validated chunk data. It does not merely
trust stat fingerprints and does not change the runtime. Its guarded read is
stricter than the existing scoring read (including alias and hardlink checks),
so parity is expected only for ordinary eligible fixtures, not all inputs.
The prototype has no filter or final-result integration and is not a complete
replacement. Both approaches retain a race after their last recheck; result
readRefs are hash-bound, not an atomic filesystem transaction.

## Observed results

On macOS 27.3 arm64, Python 3.14.10, 1,000 flat synthetic pages of about
675 bytes, five iterations, the median actual validation was **178.713 ms**,
actual second check plus scoring **90.084 ms**, and prototype guarded recheck
plus scoring **885.455 ms**. Actual validation and recheck each read 5,000
sources across the five iterations: two full reads per page per query. Rank
and chunk parity held on these unchanged fixtures. The first profiled validation
was 388.373 ms including profiler overhead; cumulative attribution included
projection 196.471 ms and eligibility 126.712 ms. These values overlap and are
not additive. Guarded reads scan sibling names, making this flat-directory
fixture particularly expensive; other vault layouts and operating systems can
differ. No personal data, live model quality, memory usage, filtered search,
remote filesystem, cold cache or full CLI timing was measured.

The focused tests cover unchanged ranking parity, a synchronized concurrent
same-size edit with restored mtime between validation and scoring, deletion,
symlink replacement, a synchronized edit during a guarded read, and a
guarded-read failure. These finite cases do not
prove equivalence under all concurrent edits, aliases, filesystem semantics,
or later query stages.

## Separate decisions

- **Removing or weakening the second source check: no-go.** The synchronized
  edit is rejected by that check even when size and mtime are restored. An early
  snapshot alone cannot establish that the source is unchanged at scoring.
- **Deploying this shared-snapshot prototype: no-go.** Its stricter recheck is
  materially slower on this fixture, and end-to-end semantics, concurrent
  races and integration remain unproven. Retain the shipped checks unchanged.
  Revisit only with representative workloads, a bounded guarded-read design,
  end-to-end parity and concurrency tests, and an independently reviewed
  performance and safety case; any later result emission must remain hash-bound.
