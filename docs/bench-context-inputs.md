# Contextual embedding inputs: isolated experiment

**Decision: no-go for rollout.** On this deliberately tiny synthetic fixture,
context enrichment did not improve page Hit@1, while input characters rose
5.15×. It did improve judged top-result answer exposure on these two contrived
queries (0/2 to 2/2); that is not evidence about real embedding-model quality,
production cost, or users.
No runtime code, configuration, cache format, or shared wiring is changed.

## Reproduce

From the repository root, offline, with the existing Python dependencies:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p test_bench_context_inputs.py -v
PYTHONDONTWRITEBYTECODE=1 python3 tests/bench_context_inputs.py
```

The benchmark creates two invented pages in a temporary directory, deletes it
on exit, makes no model or network requests and never opens a configured vault.
The two fixed queries and page metadata are in the script. Production text
units, current projection, heading/title context, chunk grouping, source hash,
semantic page scoring and evaluation metrics are reused. The deterministic
128-dimensional feature-hash vectors are a test double, **not an embedding
model**. Context adds title, heading hierarchy, aliases, intro and status to
each input. Aliases, intro and status come from explicit fixture metadata, not
a general-purpose Markdown parser. It is an experiment, not an implementation
of production contextual extraction.

## Observed results

On macOS, Python 3.14.10, the commands above reported:

| Variant | Inputs | Input characters | Hit@1 / queries | Hit@2 / queries | Top exposed answer |
| --- | ---: | ---: | ---: | ---: | --- |
| Raw | 10 | 281 | 2/2 | 2/2 | 0/2 |
| Context | 10 | 1447 | 2/2 | 2/2 | 2/2 |

Each variant's disposable in-memory cache recorded 10 misses and 10 hits:
the benchmark encodes each page's inputs and immediately repeats the same
inputs as a warm probe. The warm vectors equal the first pass, which supplies
the actual production chunking/scoring path. These counts are fixture-specific,
not model requests, timings, or a full incremental-build measurement. Query
vectors are encoded separately and are not cached.

MRR@2 is 1.0 in both. Each invented target has fixed, result-independent
line-level current judgments for its non-answer context, separate from its
current answer sentence. All four top excerpts are judged current; the raw
ones expose only non-supporting text and the contextual ones expose the answer.
The labels describe these invented fixture texts, not a policy that `draft`
means current in real data. The unchanged evaluator judges truncated facts
unjudgeable rather than counting a partial answer. `visibleEnd` is the source
coordinate at the end of rendered text; for an ellipsized excerpt the evaluator
also needs the original rendering window to reproduce the ellipsis. Page
retrieval must not be conflated with visible answer evidence. The deterministic report has no timing measurement;
characters are not tokens or measured model latency. The labels, page set,
query set and feature hash are contrived and not held-out. They cannot establish
quality, performance, status-policy behavior, or generalization. No model or
production cache build was exercised.

## Identity, offsets, safety and rollback

The prototype identity tuple combines the exact candidate input hash with model
name, supplied model digest, production prompt scheme/options (both query and
document prefixes), and a distinct experimental context namespace. The digest
and model name are synthetic labels, not verified model identity. The in-memory
cache uses that tuple for document vectors and passes the document prefix to
the encoder. Tests observe actual encoder calls: unchanged inputs reuse a
vector; changing the model name, digest, document prefix, query prefix, context
or variant recomputes it. A query-prefix change invalidates document vectors
even though it does not change their encoded text. This is a local cache
prototype; it does **not** test production reuse, migration, publication,
unknown model identity, or persistence. A real design
must hash the exact post-enrichment input and bind extraction version, model
identity and both profile prefixes before considering reuse; metadata edits
can invalidate many units. Truncation, token limits, ambiguous frontmatter,
private metadata, status semantics and malformed Markdown need explicit policy.

Context is embedding input only, never source evidence. Production chunk
coordinates and hashes are checked against the original source, including a
Unicode and masked-strikethrough case; no artificial prefix is mapped to a
source offset. The small test is not a comprehensive offset or stale-evidence
safety proof. Future rollout requires reviewed representative held-out gold,
actual local model runs, exposed-evidence metrics, privacy review, bounded
inputs and migration/invalidation tests. Until then retain raw inputs. If a
future rollout is reverted, select the prior raw scheme and rebuild the derived
cache under its own verified model/profile identity; do not reuse contextual
vectors as raw vectors. Preserve source files and follow the existing atomic
cache publication and rollback procedures.
