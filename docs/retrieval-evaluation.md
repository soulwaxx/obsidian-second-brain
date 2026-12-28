# Private retrieval evaluation

`scripts/evaluate-retrieval.py` measures prepared retrieval caches against an
explicit, versioned gold file. It is separate from the deterministic
source-checkout `tests/bench_semantic_boundaries.py` boundary fixture, and is not a CI model-quality
gate. Keep private corpus content, gold, queries and reports outside the source
repository and published package. Commit only synthetic public-safe fixtures.

Related source-checkout benchmarks: [semantic storage](bench-semantic-storage.md),
[context inputs](bench-context-inputs.md), [lexical passages](bench-lexical-passages.md),
and [model reranking](bench-model-rerank.md).

## Public passage mechanics experiment

The repository-only [passage exposure experiment](https://github.com/soulwaxx/obsidian-second-brain/tree/main/experiments/passage-exposure)
is a service-free investigation of issue #21. It holds synthetic page rankings
fixed while comparing excerpt windows and chunk selection separately. Its record
includes EN/IT exposure counts, temporal and metadata counterexamples, unknown
judgments and helper cost; it establishes no live model-quality gain or default
change.

## Opt-in answer windows (#26)

`search --answer-window` changes only how an already selected semantic chunk
is displayed. It does not enable semantic search or contact a service on its
own. Pass the same flag to `scripts/evaluate-retrieval.py --live-semantic` for
a prepared cache. Check `provenance.excerptPolicy` before comparing reports.

The policy counts distinct whole query tokens of three or more characters per
sentence or line. A unique winner with at least two matches may be displayed
with its immediate neighbors, within 360 characters. Ties, visible frontmatter,
incomplete or oversized context and historical date queries keep the previous
behavior. Sentence boundaries are heuristic, not a guarantee of correct context.
The full chunk's `charStart`, `charEnd`, line numbers and hash-bound `readRef`
are unchanged. A shifted window also reports `excerptStart` and `excerptEnd`
(zero-based, end exclusive, original Unicode character coordinates before
whitespace folding). The scorer checks that the projected window is inside the
chunk and renders the supplied excerpt. It scores the full read span separately.

### Frozen synthetic comparison, 2026-12-21

Before generating the cases, the decision rule was higher overall judged
exposure at rank 1, no decline in either language, and no new misleading
correction or negation. An independent agent without the implementation wrote
12 new English notes with paired EN/IT questions, including two metadata
answers, two corrections, two long qualifications, negation, CRLF and Unicode.
The author and a second agent reviewed the supporting context before scoring.
These are **not human judgments**. The comparison used the repository's CLI
and actual chunk builder with a deterministic loopback fixture: a shared site
name selects a synthetic vector. This deliberately makes page selection easy.
Both policies returned identical rankings, scores, chunk coordinates and read
references. No private sources, downloaded models or external inference.

| Query language | Hybrid page hits @1 / @3 | Whole chunk hits @3 | Prefix exposed @1 / @3 | Window exposed @1 / @3 |
|---|---|---|---|---|
| EN | 12 / 12 | 12 | 4 / 4 | 11 / 11 |
| IT | 12 / 12 | 12 | 4 / 4 | 4 / 4 |

Each cell uses 12 judged target pages, zero unknowns. Each target ranked first;
other pages were unrelated. Seven English misses became hits; none regressed.
The changed excerpts kept both long qualifications, the negation and the revised
deadline intact. The other correction remained hidden, and the Italian queries
gained nothing. Exposed evidence is not factual answer accuracy. These notes
do not establish improvement on real embeddings, multi-chunk pages or other
languages. Keep the prefix default and use a new reviewed slice before any
promotion.

One alternating-order pass, 24 fresh Node 26 CLI invocations per arm, top three
results, same local cache and fixture: prefix median/p95 599/649 ms, windows
601/646 ms; total excerpt characters 25,920 vs 25,120; JSON bytes 71,558 vs
71,139. This includes process startup and local HTTP, not model inference.
Timings on a shared machine are descriptive, not a speed claim.
Frozen SHA-256: `scripts/retrieval.py`
`ad32c78369040c9da069d7edbfd7d58058abfde035263bff564d93b5cdcc7c32`;
fixture `c10fec91b307524f45643eb1ee9b90d3c5dc853964145bcd5a12ac5a1a974510`.
Replay from a source checkout with
`python3 experiments/passage-exposure/compare_windows.py`. The script checks
the public fixture hash, exercises the current code, and prints each paired
excerpt and aggregate metrics (0 = prefix, 1 = window).
Do not reuse this exposed slice as a fresh holdout.

Review found a counterexample outside the frozen slice: a policy statement,
one intervening sentence, then an explicit correction. Version 1 displayed the
obsolete statement alone. Version 2 extends the window through later recognized
English or Italian correction markers in the same chunk, or keeps the prefix
if it cannot show that context. This is a heuristic, not a general detector of
superseded claims. A replay is regression evidence only; a new blind evaluation
is required before promoting this revision to the default.

### Fresh version 2 check, 2026-12-22

Before requesting another independent synthetic set, we froze retrieval
(`963c29e847555d8feb654f5b434f5164c1d531f05b341daaeac5f4b07b7ed6a5`),
the evaluator (`bfef21e7da0f6b46f0ea7607fd79571e6dc91b50005e2948f23cdda34f09353b`)
and the same decision rule. An agent blind to the policy and earlier cases
authored and reviewed twelve new English notes and paired questions. A second
agent checked contexts before scoring. Replay with
`python3 experiments/passage-exposure/compare_windows.py holdout-v2.json`;
the harness verifies the fixture hash before retrieval.

| Language | Page hits @1 / @3 | Prefix exposed @1 and @3 | Window exposed @1 and @3 |
|---|---|---|---|
| EN | 12 / 12 | 9 hits, 2 misses, 1 unknown | 11 hits, 1 miss, 0 unknown |
| IT | 12 / 12 | 9 hits, 2 misses, 1 unknown | 9 hits, 2 misses, 1 unknown |

All three methods ranked each target first and all selected chunks contained
the answer. On the 11 English pairs judged in both arms, hits rose from 9 to
10: KestrelQuilt now shows the corrected role. FableCove went from unknown
(partial qualification) to visible, not from a judged miss. HarborLoom and
IvoryThistle retained their corrections; there were no lost hits or newly
misleading edits. DappleSail's revision remained hidden. Italian did not
improve. This is a rendering result, not a model-quality or factual accuracy
estimate. Keep windows opt-in.

On the same alternating CLI protocol (24 queries per arm), median/p95 were
322/371 ms for prefix and 321/347 ms for windows. Total excerpt characters
were 25,918 vs 25,037, and JSON bytes 71,875 vs 71,362. Timings are descriptive.

### What to test next (#17)

Separate page misses, wrong chunks and hidden text. The contributor's
[correction](https://github.com/soulwaxx/obsidian-second-brain/issues/17#issuecomment-6241278981)
attributes six of 30 Italian factual cases to the wrong chunks and two to page
misses at three, not eight chunk misses. Only hybrid misses were manually
audited. Those substring markers are not our reviewed spans. In the separate
[301-page development audit](https://github.com/soulwaxx/obsidian-second-brain/issues/17#issuecomment-6324545133),
all ten English 4B targets ranked in the first three. Seven selected chunks
omitted the answer, two hid it after the prefix and one exposed it. Rendering
alone could recover at most two. In the public eight-case mechanics experiment,
with ranking fixed, a lexical chunk selector recovered the wrong-chunk case
in English only. Keep the existing selector; test selection with full-span
coverage on the same gold pages before changing fusion or adding a model.

[Private A13](https://github.com/soulwaxx/obsidian-second-brain/issues/86#issuecomment-7552797346)
page hit@1, 24 paired current intents (agent-drafted, only seven held out):
BM25 EN/IT .625/.333, prefixed embeddinggemma-2:270m hybrid .875/.500,
raw qwen3-embedding:0.6b hybrid .792/.458. Neither a verified 0.6B instruct
row nor semantic-only results are in that report. A description benchmark
cannot fill those cells. On the synthetic replay, BM25 hit@1 EN/IT was
10/12 and 12/12; semantic-only and hybrid were both perfect by construction.
Do not mandate translation or change the default model. Test a vault-language
retry for agent searches on paired real queries with all three arms first.
It would not change raw prompt recall.

**Recall cost.** The 3 s deadline minus 0.5 s reserve allows at most 60 MiB
at 24 MiB/s, less after BM25. A13 caches start at 129 MB. A size probe using
3,143 copies of a deterministic dense vector (Python Random seed 26, uniform
−0.1 to 0.1, compact JSON) took 50.18/66.93 MB at 768/1,024 dimensions;
parse alone took 1.33/1.77 s in one run. These are not measured model vectors.
Even the smaller case excludes identities, validation and query embedding.
Defer a second cache until a representative pooled-only prototype measures
end-to-end deadlines, coverage and invalidation under refresh. Keep BM25 fallback.

Do not copy another corpus's cosine floor. Sweep thresholds on separate
labelled positive, irrelevant and trivial prompts with this candidate generator
and model, reporting wrong-page injections, silence and correct hits on a
held-out split. Keep cross-encoder reranking experimental: compare the same
frozen candidate pool, index hash, languages, exposed spans and cold/warm costs
before accepting extra latency or dependencies.

## Longitudinal knowledge-maintenance experiment

The repository-only [knowledge-maintenance experiment](https://github.com/soulwaxx/obsidian-second-brain/blob/main/experiments/knowledge-maintenance/README.md) evaluates sequential synthetic wiki maintenance with paired source/wiki answer conditions. Its optional Pi runner is a development experiment, not an installed command, package feature, or normal test/release action. The [2026-11-06 native pilot draft](https://github.com/soulwaxx/obsidian-second-brain/blob/main/experiments/knowledge-maintenance/results/native-blocked-2026-11-06/README.md) is blocked before model HTTP dispatch and is not empirical benchmark evidence; #41 evidence remains outstanding.

## Synthetic longitudinal recall baseline (#145 A04)

Reproduce the tracked, agent-authored development fixture against the checked-out
runtime (no model, network, private corpus, or frozen experiment artifact):

```sh
A04_REPORT=1 python3 -m unittest discover -s tests -p experiment_retrieval_evaluation.py -k a04 -v
```

The test builds separate temporary vaults and BM25 caches for two checkpoints,
then calls the existing evaluator and actual offline `auto_recall.recall`. It
checks repeatability and that evaluation leaves each vault/cache unchanged. It
prints only synthetic observations, not paths or timings. The fixture includes a
replacement with a retained old page (stable at checkpoint 1; deprecated with
`superseded_by: /current.md` at checkpoint 2, pointing to the stable replacement),
an explicit correction, and an ISO-date
historical query with independently labelled old and current spans. Its EN/IT
queries are deliberately identical mechanics probes, not translation evaluation.
This is not a blind holdout, human review, a model-quality claim or a gate for
promoting retrieval changes.

Baseline measured with production runtime at `c045afda60330a5e51fcea7c06136a48adb1c6cc`:

| Checkpoint | Negative false positives / judged | Negative silence / judged | Relevant hits / judged | Failures | Replacement exposed labels (rank order) | Stale before current | Correction label / answer hit | Historical label / answer hit |
|---|---:|---:|---:|---:|---|---|---|---|
| 1 | 1/2 | 1/2 | 1/1 | 0 | current, current | no | current / 1 | mixed / 1 |
| 2 | 1/2 | 1/2 | 1/1 | 0 | stale, current | yes | mixed / 1 | mixed / 1 |

Checkpoint 1 had one wrong-page injection and checkpoint 2 had two (the
negative injection and the retained stale page on the positive query). Both had
no relevant-case silence and three recall cases. A negative query shares a token with an unrelated page;
the other has no matching terms. The historical answer hit is supported by the
reviewed old span exposed in the raw date-scoped view, not by a claim that the
old fact is current. The correction's whole reviewed mixed context supports the
current answer. These tiny counts are descriptive and must be read alongside
positive recall, not as evidence that increased silence is an improvement.
The tracked test prints actual observations rather than asserting these baseline
rankings, so it remains useful for comparing a later runtime. Metric arithmetic
and failure handling are separately tested with controlled responses.

A02a replay on `baa7a819e37c95e58408e62640fe0d81c90bdc14` plus the
working-tree policy changes retained 1/2 negative false positives, 1/2 negative
silence and 1/1 relevant hit at each checkpoint, with zero failures. Wrong-page
injections were 1 at each checkpoint (previously 1 and 2). Search evidence labels
and historical/correction hits were unchanged; those numbers did not establish
replacement promotion.

A02b routes evidence from a lexical-qualified deprecated source through its
indexed, safely read replacement chain, preferring only a terminal explicitly
declared stable with no stale or unknown declared freshness. The terminal's own
excerpt and hash-bound reference may be used even outside the BM25 pool; this
does not change public search ranking or qualify that terminal for hybrid
scoring. Historical queries retain their raw evidence routing. A confirmed stale
or pending snapshot, including a guarded verified missing indexed chain page,
discards recall; unavailable or timed-out optional work retains any formatted
policy-filtered fallback, never the deprecated page. If no fallback was actually
delivered, incomplete optional replacement work is measured as a failure, not
as correct silence; completed policy silence remains judgeable. After
hybrid, an unavailable generation check also prevents emission of an old
promotion.

The bounded synthetic tests cover both in-pool and outside-pool terminals. In
the 66-page auto-recall fixture they count one ranked query and two freshness
scans for successful promotion (initial plus one optional whole-index scan);
multiple candidates share that second scan. A deprecated result without an
actionable local declaration performs no optional traversal or validation.
These operation counts are fixture-specific, not a general latency or quality
claim. The A04 replay after A02b retained the A02a figures above: 1/2 negative
false positives and 1/1 relevant hit at each checkpoint, zero failures, and one
wrong-page injection at each checkpoint. The original baseline table is unchanged.

### A03a lexical-evidence development probes

Automatic recall retains its existing BM25 score prefilter. For current results
it then requires two distinct normalized whole prompt words (excluding a small
English function-word list, numeric-only words, words shorter than three
characters, and ISO dates) in the returned excerpt or filename. For a genuinely
single-token prompt, an entire normalized filename stem qualifies, or the term
must occur in both the excerpt and a simple leading top-level heading immediately
following the frontmatter (or beginning a plain legacy page). The heading is
read only from the already hash-bound source, within a 4,096-character body
prefix and a 512-character heading limit; headings after other content, fenced
code and headings containing link, HTML, code or escape markup are not subjects.
No extra page read occurs. Qualification applies to a deprecated source before
the existing verified replacement traversal, not to the terminal. Explicit
ISO-date queries retain the pre-A03a score gate and raw historical view, without
the new relevance gate. Public ranking is unchanged. Hybrid can only reorder
the qualified candidates, though its own excerpt may differ.

Reproduce the following synthetic, agent-judged probes with
`A03A_REPORT=1 python3 -m unittest discover -s tests -p test_retrieval_evaluation.py -k a03a -v`.
The baseline ran the actual unmodified runtime at
`1d7be586ae615792f9c54410c3fa050cf4ef42ef` on the same fixed cases and fixture;
both candidates ran the working-tree runtime. The original A04 baseline above
is not replaced.

| Measure | Baseline | Initial A03a | Revised A03a |
|---|---:|---:|---:|
| Negative injections / judged | 1/2 | 0/2 | 0/2 |
| Negative silence / judged | 1/2 | 2/2 | 2/2 |
| Relevant hits / judged | 5/5 | 4/5 | 5/5 |
| Relevant silence / judged | 0/5 | 1/5 | 0/5 |
| Wrong-page injections / all seven | 2 | 0 | 0 |
| Failures | 0 | 0 | 0 |

The mixed prompt kept the relevant page and dropped the unrelated cobalt page;
the ISO-date case and exact `orchid` filename case remained hits. The initial
candidate lost the relevant single-word `cobalt` query because its page was
named `correction.md`; the revised candidate recovers it from its actual
leading heading and excerpt. This does not resolve other single-subject misses:
no subject evidence is taken from frontmatter titles, later headings, or a
heading outside the prefix, and the excerpt must also contain the word. Prompts
with only one substantive word plus function words still abstain, as do many
short-word, CJK, synonym-only and excerpt-miss cases. Two coincidental matches
or an incidental clause in a mixed-topic prompt can still inject an irrelevant
page. Historical prompts keep the old gate and can still inject incidental
matches. These seven cases are neither independent nor a blind or human-reviewed
evaluation and do not establish general relevance or language quality.

A04 replay after this change: both checkpoints have 0/2 negative injections,
2/2 negative silence, 1/1 relevant hit and zero failures; public correction,
historical and replacement search observations match the earlier replay. This
is not evidence that broader prompt populations have improved.

The internal `recall_metrics(vault, cases)` helper accepts synthetic/reviewed
cases with `id`, `query` and `acceptablePages`; an empty list explicitly expects
silence. It counts negative injections and silence separately, positive hits and
silence separately, and any injected page outside the acceptable set as a wrong
page. A failed, stale, pending or mismatched recall is excluded from judged
counts and reported as failed, not silent. It captures the actual BM25 response and completed formatting result without
reimplementing recall selection. A mismatch or missing successful search/format
is a failure, not silence. The runtime reports whether policy and formatting
completed: intentional exclusion can be silence, whereas a wholly unavailable
lifecycle assessment is a failure. This instrumentation is process-local and not suitable for concurrent
calls.
It does not change the existing positive gold schema, CLI, runtime recall, or
search. Ambiguous or incompletely reviewed negatives should not be labelled as
expected silence; this helper does not establish semantic relevance itself.

## Retrieval policy replay (#145 A34)

`tests/test_policy_replay.py` is required CI. It takes one synthetic vault through
revisions of the A04 kind (correction, replacement, contradictory evidence) and
then through each `x-osb-retrieval` value, a withdrawn replacement target, a moved
page, a mistyped value, removal of the policy, and an index from an older version,
a deleted cache and a corrupt cache. After each revision it checks the retrieval
surfaces with the previous caches, after a lexical `update` and after a rebuild.
It checks both that excluded text and paths are absent and that visible pages are
still returned. Reproduce the evaluator metrics with:

```sh
A34_REPORT=1 python3 tests/test_policy_replay.py PolicyReplayTests.test_metrics
```

| Sum over 14 revisions (rebuilt BM25 index) | Policy enforced | Policy key ignored |
|---|---:|---:|
| False positives / judged negatives | 0/34 | 18/34 |
| Negative silence / judged negatives | 34/34 | 16/34 |
| Relevant hits / judged positives | 47/47 | 47/47 |
| Wrong-page injections | 0 | 18 |

"Ignored" simulates a runtime without the policy by making the parser return no
value; it is not a run of an older release. Public search still returns the
deprecated page: after its successor is withdrawn it is the only result, so
`staleBeforeCurrent` is true.

Limits: the pages, queries and labels are synthetic and were written with the
code; this is not a measure of relevance or language quality. The embedding
server is a stand-in that ranks by construction. The policy key is judged on live
files, so disabling only one of two redundant checks (search emission, semantic
candidates) does not fail the replay. A separate test in the same file checks
every file under `.vault-meta`, including the history slot that a rebuilt index
no longer points to. A review inbox item keeps naming the path a page was moved
from, and the replay does not check that.

## Hybrid ranking of edited pages (#145 A54)

A page edited after the last semantic build has no current vector. Rank fusion
used to add nothing for it, so every page with a vector outranked it. Now the
BM25 rank stands in for the missing semantic rank. Pages with current vectors,
and every ranking on a complete cache, are unchanged.

`python3 tests/experiment_hybrid_edits.py` compares both rules offline;
`--ollama-model NAME` uses an installed model. The table is one run with
`embeddinggemma-2:270m` on 69 synthetic pages (macOS 27.3 arm64, Python 3.14.11).
Each cell is the mean reciprocal rank of the target page, before / after.

| Query | Queries | Complete cache | Target edited | Half of the others edited |
|---|---:|---:|---:|---:|
| Page title | 69 | .928 / .928 | .056 / 1.000 | .978 / .978 |
| First sentence | 69 | .957 / .957 | .018 / 1.000 | .986 / .986 |
| First sentence of a related page | 86 | .240 / .240 | .015 / .238 | .411 / .225 |

The last cell is not a lost ability. The old rule scored .411 because it hid the
edited competitors; the new score is close to the complete-cache score of .240.
Page selection from queries taken out of the pages favors word matches, so this
is evidence about the ranking rule and not about live search quality. Fusion took
about 35 microseconds per query with either rule. Until the next semantic build,
an edited page can rank higher than it would with a fresh vector, and one that
shares no words with the query is still not found.

## Run against a prepared disposable snapshot

Use an explicit vault root and gold path. The evaluator never installs models,
builds indexes, repairs caches, or changes authored pages. Prepare caches through
separate explicit builds on disposable roots, following the
[setup and retrieval contracts](setup.md#local-retrieval). Lexical format changes
require rebuilding the disposable BM25 cache before evaluation; semantic caches
are unaffected. NFKC whole-token matches rank first; CJK bigrams and identifier
components fill remaining slots without changing primary BM25 scores.

```sh
# Fully offline BM25; no Ollama required.
python3 scripts/evaluate-retrieval.py \
  --vault /absolute/path/to/disposable-vault \
  --gold /absolute/path/to/private-gold.json > /private/path/bm25-report.json

# Already-installed model, current compatible semantic cache, loopback only.
python3 scripts/evaluate-retrieval.py \
  --vault /absolute/path/to/disposable-vault \
  --gold /absolute/path/to/private-gold.json \
  --live-semantic --ollama-model embeddinggemma-2:270m \
  --candidate-sizes 10 20 50 --cutoff 10 --repeats 3 \
  --condition warm > /private/path/live-report.json
```

`--ollama-url` defaults to `http://127.0.0.1:11434`; live operations accept only
loopback endpoints, disable proxies and reject redirects. Model defaults do not
authorize a download. `--timeout` is the embedding request timeout (default
8 seconds). Cutoff/candidate sizes must be 1–100; repeats must be positive.

`--condition cold|warm|unspecified` records a condition established by the
operator. It does **not** warm/unload models, flush caches or establish hardware
provenance. Record model residency and filesystem/backend conditions separately.
Do not infer inference-server hardware from the client or a forwarded loopback
endpoint.

## Gold version 1

Gold is a JSON object with `version: 1`, a nonempty `revision`, and nonempty
`intents`. Each intent requires:

- Unique stable `id`, nonempty `category`, `split` (`development` or `held-out`)
  and temporal `intent` (`current` or `historical`).
- Exactly paired `queries.en` and `queries.it` with equivalent reviewed meaning.
  Paired queries must have identical ISO-date scope. Historical intent currently
  requires an ISO date in both languages; no date-free intent heuristic is added.
- Nonempty acceptable `targets`. Each has an eligible `wiki/...md` `path`, UTF-8
  original-source SHA-256 `hash`, and reviewed `evidence` spans.
- Each span has integer `start`, exclusive `end`, exact original-character
  `text`, a `label` and boolean `supportsAnswer`. Coordinates refer to original
  decoded UTF-8 including original CRLF, not projected/normalized text.
- Labels are `current`, `stale`, `mixed`, `neither` or `unjudgeable`. Judge
  surrounding context, not merely a matching current-fact substring. Preserve
  ambiguity and unmarked contradictions rather than inventing factual currency.
- Optional `canonicalPages` must be a subset of acceptable target paths.
- Optional `requiredPages` marks a multi-page intent: two or more distinct
  acceptable targets that an answer needs together. Without it, targets remain
  alternatives.

Source hashes, paths and exact span text are validated; drift is rejected rather
than scored as a ranking regression. Schema validity does not establish judgment
quality, factual truth, human review or statistical power. Record annotation
actor/authority and remaining unknowns separately. Freeze split, translations,
labels, corpus and representation before candidate rankings. Previously exposed
intents are development evidence for new hypotheses, not fresh unseen holdout.

Review enough factual/temporal context to judge the actual returned window.
Unreviewed or truncated context stays unjudgeable. Mixed explanatory history can
support an answer only through reviewed whole-span support; it is not universally
stale. Hash equality proves byte freshness against the snapshot, not deployment
or vendor truth.

## Methods and metrics

Live reports include shipped full-corpus RRF, semantic-only, and fixed lexical
shortlist cosine/RRF at each candidate size. They share production scoring and
fusion helpers, not an independent ranking clone. Candidate discovery and
fixed-shortlist reranking have different recall ceilings: a reranker cannot
recover a target absent from its lexical candidates. Compatible-vector coverage
is reported for each fixed shortlist.

- `hit@k`: at least one acceptable page occurs within the first k results.
- `recall@k`: fraction of reviewed acceptable pages present within that window.
  A bounded positive set is not an exhaustive relevance census.
- `mrr@cutoff`: reciprocal rank of the first acceptable page within the cutoff,
  or zero. Canonical-page metrics are reported separately.
- `allRequired@k`: for intents with `requiredPages`, every required page occurs
  within the first k results. Reported under `requiredMetrics` and summarized
  separately; intents without required pages are excluded.
- `ku@1` and `answerHit`: reviewed exposed-answer evidence. Unjudgeable results
  are `null` and excluded from judged means, not counted as invented accuracy.
- `fullSpanKu@1` and `fullSpanAnswerHit`: the same judgments over each whole
  returned span in the query's view, independent of the excerpt budget. They
  measure whether chunk selection found the answer; the exposed metrics measure
  whether the search output showed it. Compare both when changing chunk sizes.
- Full-source-span and visible-excerpt labels are separate. A correction beyond
  the excerpt cutoff cannot earn exposed-evidence credit. Stale-before-current
  and mixed-before-current observations are distinct.

ISO-date queries retain historical lexical policy and are labeled
`lexical-date-policy`; they are not successful semantic inference observations.
Split-specific, language/category summaries and per-query differences are
reported. Bootstrap pooling pairs by intent: translated copies are not
independent samples. Report sample/topic dependence and power limitations.

The internal Python `compare_reports(baseline, candidate, method="rrf",
split="held-out", vary="model")` scorer rejects incompatible or incomplete
comparisons. It requires matched gold/corpus/source/input/projection/candidates/cutoff,
verified model identity and current-by-hash coverage. `vary="model"` also
requires matched chunk settings. `vary="chunk-settings"` instead requires the
same model name and digest and differing chunk settings, for example a
`--chunk-target-chars` arm built by `bm25-index.py build --semantic-chunks` on a
separate copy of the frozen snapshot. Both list per-query `answerHit` and
`fullSpanAnswerHit` changes. It never promotes defaults.
Any model comparison must disclose differing quantization/runtime and intrinsic
model-dependent grouping even when raw input hashes/settings match.

## Provenance, timing and degradation

Reports record source/tree identity and script hashes, corpus and gold hashes,
model digest, available quantization/runtime metadata, input/projection schemes,
cache settings, candidate sizes, cutoff, actual modes, coverage and conditions.
Corpus/cache/gold/code/model drift during a run is rejected.

BM25 timing includes CLI freshness checks. Semantic timing covers query inference
and candidate scoring, **not initial semantic-cache validation, launcher startup
or end-to-end hybrid rendering**. Measure the shipped CLI independently before
advertising end-to-end latency. Repeats produce medians and nearest-rank p95;
tiny probe sets are not universal latency distributions.

Use separate explicit build experiments to measure empty-cache, compatible
repeat and localized-edit costs: input/character counts, full build duration,
cache bytes and memory only where actually observed. Client-process cumulative
peak RSS is neither per-operation memory nor inference-server RAM/VRAM. Keep
edited fixtures separate from the frozen comparison corpus.

Failed, unavailable or partial semantic runs retain diagnostics/BM25 results
but return nonzero. They cannot masquerade as complete semantic baselines.
A zero detected stale-regression count does not clear temporal safety when
context is unjudgeable. Ordinary CI remains deterministic, service-free and
uses synthetic sources/fake loopback endpoints; live quality is an explicitly
scoped private experiment, not an installation or release prerequisite.

### Authored archive preference probe (#145 A03b)

The separate `test_a03b_archive_recall_comparison` uses a disposable synthetic
vault with a higher-scoring explicitly marked archive, an unmarked current
page, one positive query and one judged negative. It measures the actual
`recall_metrics` output at one slot and the ordered pages at two slots, checks
that neither run writes to the vault or cache, and retains the A04 replay above.
By default its baseline disables only the new stable partition. To compare with
the actual pre-A03b runtime instead, from a checkout containing the baseline:

```sh
baseline=$(mktemp /tmp/a03b-baseline.XXXXXX.py)
git show 6118bf54bbb8ea1ec3523539684e2520252765f6:scripts/auto_recall.py > "$baseline"
OSB_A03B_BASELINE_RECALL="$baseline" A03B_REPORT=1 python3 -m unittest discover -s tests -p experiment_retrieval_evaluation.py -k a03b -v
rm "$baseline"
```

On the synthetic fixture the pre-A03b runtime returned archive then current,
with 0/1 relevant hit and 1 wrong-page injection at one slot. The candidate
returned current then archive, with 1/1 relevant hit and no wrong-page
injections. Both had 1/1 negative silence, no false positives, no positive
silence and no failures. The old recall module runs against the same current
search implementation and fixture; this is a controlled policy comparison,
not a blind evaluation or a claim that unmarked pages are generally correct.
