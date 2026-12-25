# Shared derived document metadata experiment (A09)

## Decision

**No-go for runtime adoption on this evidence.** The isolated prototype shows a
promising warm-scan improvement on one synthetic workload, with full-report
parity for the exercised changes. It is not a production cache: it monkeypatches
private lint functions, is process-global and sequential only, retains document
text in memory, and has no persistent cache format, resource bounds, concurrent
snapshot guarantee or integration with other consumers. A separate design and
realistic, multi-platform measurements are required before considering a runtime
change. In particular, do not treat a stat fingerprint alone as proof of content.

## Prototype and correctness boundary

`tests/bench_metadata.py` stores an in-memory record per Markdown path with a
SHA-256 of source bytes, device/inode/size/mtime/ctime fingerprint, lint's parsed
page (including frontmatter, masked text, headings and block IDs), parsed links,
frontmatter data, status and orphan eligibility. Every scan rereads and hashes
all Markdown sources, including when their fingerprints match. A changed hash or
fingerprint rebuilds the record. The original parser reads separately; a second
hash and fingerprint must match before publishing a new record. A detected
change during construction becomes the existing lint read-error path. Deleted
files are removed from the cache. Nothing is serialized or added to runtime.

Only per-document parsing and link extraction are reused. The real lint engine
still walks the entire tree, constructs a fresh resolver and recomputes all
cross-page link resolution, incoming links, categories, configuration,
provenance and the complete report on every scan. The benchmark compares the
entire report to unmodified `lint_vault`, with a fixed audit date. Tests cover
heading and alias changes, deleted and reintroduced targets, ambiguity from a
new target, same-fingerprint changed bytes, and source mutation during parsing.
They do not prove parity for every input or concurrent edit. As with the
reference scan, a file can change after verification; there is no atomic vault
snapshot. The prototype does not safely serve concurrent calls, and assumes its
private cached records are not externally modified. It does not validate
persistence, untrusted cache data, memory use, or a cache shared across processes.

## Method

Run `python3 tests/bench_metadata.py --pages 300 --repeats 7` and
`python3 -m unittest discover -s tests -p test_bench_metadata.py -v`. Use a
throwaway HOME/XDG profile; the benchmark creates and removes a temporary vault
containing only generated pages, without personal data, network or Git access.
Each page has frontmatter, a heading, and a link to the next page. A cold
prototype scan is timed, then checked against the full lint reference. Seven
warm comparisons alternate order, with report equality checked for every pair.
Afterward one target heading changes; the prototype is timed and again checked
against the full reference. Times are wall-clock seconds and include each
scan's file reads, hashing, cross-page analysis and report construction, but
not fixture creation or the comparison itself. The full reference run after the
cold and edited scans is not timed. These are warm OS-cache measurements, not
cold-disk or end-to-end command startup measurements; module imports before the
timer are excluded, though lazy imports during the first scan are included. No speed threshold is
asserted by tests.

## Observed results

One local run on Darwin arm64, Python 3.14.10, PyYAML 6.0.4, 300 synthetic
pages and seven warm iterations (individual times, seconds):

| Scan | Times | Median |
| --- | --- | --- |
| Full lint | 0.085374, 0.084728, 0.084405, 0.084125, 0.083591, 0.083804, 0.084423 | 0.084405 |
| Shared metadata | 0.045218, 0.045745, 0.046316, 0.045335, 0.044689, 0.044452, 0.045177 | 0.045218 |

The warm median was approximately **46% lower** in this run. Cold prototype:
0.134078 s; one-target-edit prototype: 0.045465 s. Across all prototype scans,
there were 2,399 hits and 301 misses. Complete reports matched the reference
in all comparisons. These numbers characterize only this generated workload and
machine, not real vaults, large documents, cold storage, concurrent operation,
other consumers or production end-to-end performance. No third-party service
or model was used.
