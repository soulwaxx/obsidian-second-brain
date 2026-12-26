# Offline attention cross-encoder and ensemble experiment

**Rollout: no-go.** This is an isolated mechanics experiment, not a runtime
feature. The synthetic training and evaluation cases share templates, and no
production-sized or pretrained cross-encoder was available or measured. There is no evidence here of general retrieval improvement, acceptable
end-to-end latency, or safe operation on real data. The ensemble matches model B and exceeds model A on this fixture.

## Reproduction and method

From the repository root, offline, with existing Python dependencies installed:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p test_bench_model_rerank.py -v
PYTHONDONTWRITEBYTECODE=1 python3 tests/bench_model_rerank.py
```

The script makes a disposable synthetic vault, builds the real BM25 index, and
calls the existing retrieval evaluator for baseline results and its `page_metrics`
for all rankings. The existing production `fuse_ranks` supplies RRF for the two
model rankings. The script checks vault and cache bytes before and after the
evaluation. No real vault, service, network, download, external model, or dependency
installation is used. It neither changes runtime code nor persists model weights.

Model A is a tiny learned **joint sequence cross-encoder**: it tokenizes the
query and passage into one sequence separated by a learned separator embedding,
adds learned position embeddings, applies one query-conditioned attention layer
across that sequence, and scores the pooled representation with a learned
classifier. All embeddings, positions and classifier weights are trained from
scratch with binary cross-entropy and gradient descent in the Python standard
library. There are four dimensions and one attention head; it is not a full
transformer, pretrained language model, or realistic proxy for a production
cross-encoder. A small fixed vocabulary maps unknown words to one token. The
sequence is truncated to eight query and 32 passage tokens, after tokenization.

Model B is independently trained logistic regression using hand-designed joint
overlap and proximity features. Both models train deterministically on eight
synthetic topics disjoint from the eight evaluation topics. Separate topics do
not prevent template/task leakage: training and evaluation use the same styles
of examples. The two evaluation language fields are identical, not translations;
16 measured queries represent only eight independent intents. The benchmark
deliberately creates a repeated-term decoy, so the results probe ranking
mechanics, not representative quality. Each model sees only the first ten BM25
results; it cannot recover a target outside that pool. Remaining candidates
retain their original order. Quality is page-level, not a judgment of exposed
answer evidence or correctness.

## Measured run

On Darwin arm64, Python 3.14.10, the commands above passed six tests. One
benchmark invocation yielded the following (eight intents, duplicated queries;
all values are means):

| Method | Hit@1 | MRR@10 | Hit@3 | Hit@10 |
| --- | ---: | ---: | ---: | ---: |
| BM25 | 0.000 | 0.500 | 1.000 | 1.000 |
| Attention cross-encoder A | 0.125 | 0.5625 | 1.000 | 1.000 |
| Logistic pair model B | 1.000 | 1.000 | 1.000 | 1.000 |
| A+B RRF | 1.000 | 1.000 | 1.000 | 1.000 |

Across 16 timings, the two tiny models and fusion together had median 0.2275 ms,
nearest-rank p95/max 0.2755 ms, and zero fallback events. This timing excludes
BM25, index loading, model training and any production model inference, and is
not end-to-end search latency. It is a single warm-process run on a small corpus;
repeated measurements vary. The table cannot establish statistical significance.

## Budgets, fallback and safety

The **experiment** has a 10-candidate cap, a 50 ms elapsed scoring-and-fusion
budget and zero network egress or real/private inputs; its small fixed synthetic sources
are the only passage text. An over-budget check or missing source returns the
original offline BM25 ordering for both models and the ensemble. Tests exercise
both conditions, including an overrun after fusion, and the unchanged candidate
tail. Time is checked after scoring and again after fusion; neither check
interrupts work, so this is not a hard deadline or production timeout. The token
cap applies after tokenization, which scans the entire input; the experiment uses
only small fixed inputs and does not enforce a general byte limit. No
service failure, hung inference, oversized input, concurrency, memory pressure,
model identity verification, privacy boundary enforcement, or actual deployed
fallback has been tested. Nothing here authorizes sending queries or pages to a
remote provider. Runtime remains unchanged and its existing offline BM25 fallback
continues independently of this experiment.

Before considering rollout, obtain separately approved, locally available trained
cross-encoder(s), define enforceable end-to-end latency and memory budgets and a
zero-egress privacy boundary, and evaluate against independently reviewed,
representative held-out relevance **and exposed-answer** judgments using the
existing evaluator, including temporal and multilingual cases. Measure paired
quality, candidate coverage, cold/warm p95 latency, failure and timeout behavior,
and model provenance. A production design must bound input and inference and
prove it returns unchanged BM25 results on unavailability or deadline expiry.
Require owner-reviewed quality and latency gates before any opt-in deployment.
Rollback for a future integration must disable the model path and restore the
existing BM25 path without deleting user data; no rollback action is required
for this experiment because it changes no runtime or configuration.
