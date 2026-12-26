# Shell snapshot experiment (A10)

## Decision

**No-go for changing runtime snapshots based on this experiment.** Keep the existing full content-hash manifest. Fingerprints alone cannot distinguish metadata-only changes from content changes, and relying on unchanged fingerprints can miss a content edit if the fingerprint collides or is not reliable. That can also suppress the secret advisory for an edited page. The hybrid is worth further investigation, not deployment: it materially reduces unchanged run-end scan time here, but changes the correctness assumption. Content snapshots retain page text in state and cost much more space without improving this benchmark. None of these alternatives was integrated into the runtime.

A future proposal needs an explicit filesystem/trust contract, collision and concurrent-writer analysis, state privacy and migration review, end-to-end hook latency on representative vaults and filesystems, and lifecycle/secret regression coverage. If exact content-change detection under fingerprint collisions remains required, the hybrid is not equivalent.

## Method

Run from the repository root with Python 3.14+ and the package's dependencies. For example, isolate the profile and state without using a real vault:

```sh
T=$(mktemp -d)
HOME="$T" XDG_STATE_HOME="$T/state" OBSIDIAN_AGENT_CONFIG="$T/missing.json" \
  PYTHONNOUSERSITE=1 python3 tests/bench_snapshots.py --pages 1000 --size 4096 --repeats 7
rm -rf "$T"
```

The script creates and deletes a synthetic temporary vault, containing only generated files. It invokes the actual `source_manifest` used by lifecycle for the hash baseline, including its initial scan, safe reads and final rescan. Experimental alternatives use the same source scanner and safe reads:

* **hash:** all page bytes read and SHA-256 hashed at both boundaries.
* **fingerprint:** one source scan at each boundary, comparing stat fingerprints only. No final consistency scan is performed.
* **content:** read and retain full page bytes; compare bytes, with a final consistency scan.
* **hybrid:** record fingerprints and hashes at start; at end, reuse hashes for matching fingerprints and read/hash other pages, then rescan. Metadata-only changes trigger a read but compare equal by content.

Each iteration measures start, unchanged end, and end after rewriting one file to a different same-length body. Times are median wall-clock milliseconds in one process. Snapshot construction only is timed: no lifecycle lock, JSON encoding, disk publication, validation, secret scan, index rebuild, subprocess startup, or full hook latency. Reported representation sizes are compact JSON encodings of the page maps (content base64 encoded), excluding envelope and filesystem overhead; this encoding is not timed. These are experimental representations, not production serialization formats. The workload is flat, fixed-size, cache-warm, run in fixed method order; it does not represent cold storage, varied content, large changes, or concurrent system load. Results are descriptive, not a threshold or portable prediction.

## Results

Measured locally on Darwin arm64, Python 3.14.10; 4,097 bytes per generated page including newline. The 1,000-page case used 7 repeats; 5,000 pages used 5. All times are milliseconds; sizes are bytes.

| Pages | Method | Start | Unchanged end | One changed end | Representation |
|---:|---|---:|---:|---:|---:|
| 1,000 | hash | 150.733 | 150.919 | 149.949 | 89,001 |
| 1,000 | fingerprint | 1.999 | 1.945 | 1.935 | 78,001 |
| 1,000 | content | 149.562 | 146.454 | 144.125 | 5,489,001 |
| 1,000 | hybrid | 142.691 | 4.259 | 4.331 | 147,001 |
| 5,000 | hash | 768.269 | 766.338 | 770.040 | 445,001 |
| 5,000 | fingerprint | 11.534 | 11.923 | 11.350 | 390,001 |
| 5,000 | content | 754.500 | 756.658 | 758.680 | 27,445,001 |
| 5,000 | hybrid | 737.525 | 25.290 | 24.984 | 735,001 |

## Correctness evidence and limitations

`python3 -m unittest discover -s tests -p test_bench_snapshots.py -v` checks creation, deletion and update for all representations; metadata-only changes; a controlled edit during deep reads; a hybrid end-scan race after a baseline hash is reused (which the final rescan rejects); and a simulated fingerprint collision that the hybrid misses. `python3 tests/test_lifecycle_snapshot_contract.py` separately exercises the production hash race and the real lifecycle snapshot/merge with disposable state, checks the secret advisory does not reveal the synthetic value, checks no snapshot means no attribution of between-session edits, and verifies a foreign pending writer defers merge without losing the snapshot. Lifecycle layout and the Git-ignore gate are mocked in these tests; they are not end-to-end Git/agent-hook tests. The injected race is deterministic, not a proof of safety under all concurrent writes. Scans are not atomic filesystem snapshots: even the existing deep manifest has race boundaries, and a change after the final scan is outside its observation. A lifecycle lock coordinates lifecycle state, not arbitrary shell writers. Fingerprint-only's single scan has weaker consistency than the baseline; collision simulation models an unreliable or colliding fingerprint, not a demonstrated exploit on this machine.
