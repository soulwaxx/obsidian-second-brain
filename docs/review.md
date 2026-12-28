# Offline review suggestions

`obsidian-second-brain review scan --vault /absolute/vault --json` explicitly scans current passages and proposes pairs for human review. This is CLI-only, local and offline; it makes no factual determination and never edits wiki pages. Suggestions can be wrong or incomplete. A missing suggestion is not evidence that no issue exists. Inspect both hash-bound `evidence` read references before acting. Results are bounded; limit failures are refusals, not complete reports.

Kinds are `duplicate`, `contradiction`, `outdated`, and `relationship`. A separate list of each page's nearest pages, for finding rewritten duplicates and conflicting pages by reading them, is shown only with `--kind compare`: see [compare list](review-compare.md). See [pair selection](review-pairs.md), [duplicate](review-duplicate.md), [contradiction](review-contradiction.md), [outdated](review-outdated.md), and [relationship](review-relationship.md) for heuristic limitations. Each result includes a stable identity by kind and page paths. Its evidence revision binds the current passage references and the suggestion signal; relationship candidates also include sorted canonical shared passage-link targets in `support`. A change in the signal or supporting targets makes previous classifications and inbox decisions stale even if the two passage references are unchanged.

Optional `--classifications /path/to/labels.json` attaches caller-provided labels; it is not an inference service. The UTF-8 JSON file must be a regular file (symlinks are refused) and is a bounded array of `{ "id": "...", "evidenceHash": "...", "label": "relevant" }`; labels are `relevant`, `irrelevant`, or `abstain`. Unknown, duplicate or stale bindings refuse the request. See [classifications](review-classify.md).

[Review inbox](review-inbox.md) operates on review state, not wiki content; it pins the agreed state layout and rechecks the selected configuration and layout during the operation, refusing if they change. Use `review inbox scan` to refresh it, `review inbox list` to inspect it, and `review inbox accept|dismiss|defer|comment --id ID --evidence-hash HASH` to record a decision or comment; `comment` also requires `--comment TEXT`. Decisions are bound to evidence and stale items need a fresh scan. State is stored under the selected lifecycle state directory, not in wiki pages. `review verify` prepares and checks an independently supplied review of a draft, without applying it; see [verification](review-verify.md). Both accept `--vault` and `--json` and delegate their subsequent arguments to their own subcommands. Neither authorizes automatic edits. Use the existing reviewed wiki writing workflow for any changes.

## Ideas and syntheses

`review ideas scan` lists pages that may be worth combining, and `review ideas check` checks a proposal that you or an agent wrote: quotes, hashes, numbers and premise independence, not whether the conclusion follows. `review inbox add` keeps a checked proposal for your decision, and `review inbox draft` prints a page draft for an accepted one. None of them writes a wiki page or calls a model. See [ideas and syntheses](review-ideas.md).

## Retrieval policy

A `no-search` or `withdrawn` page ([retrieval policy](retrieval-policy.md)) is never one of the two evidence pages, never `support`, and gives no terms, links or page counts to the ranking of other pairs, in every kind including `compare`. It is still a link target, so a link to it does not resolve to another page. `--page` for such a page gives `total: 0`. Scan limits still count it. `no-recall` changes nothing. See [review inbox](review-inbox.md#retrieval-policy) for stored items and [verification](review-verify.md) for sources.

## Bounded, ranked and scoped scans

A large vault can produce thousands of proposals, mostly `relationship`. Without the options below, `review scan` returns every candidate, sorted by kind and identity, as before. Any of them switches to a ranked list:

```sh
obsidian-second-brain review scan --vault /path/to/vault --limit 50 --json
obsidian-second-brain review scan --vault /path/to/vault --page wiki/concepts/example.md --json
obsidian-second-brain review scan --vault /path/to/vault --prefix wiki/concepts --kind relationship --limit 20 --json
```

- `--limit N`: at most N candidates, 1 to 10000.
- `--kind`: one of the four kinds, or `compare` for the [compare list](review-compare.md) (not accepted by `review inbox scan`).
- `--page PATH`: candidates where either page is this vault-relative page.
- `--prefix DIR`: candidates where at least one page is under this wiki directory.

Options combine with AND. Paths are checked for form, not existence: a mistyped path gives `total: 0`. The result adds `total` (all candidates matching the filters), `truncated` (whether `--limit` left some out) and `pairLimitReached`. `pairLimitReached: true` means more than 5,000 page pairs were nominated and the rest were never examined, so `total` is not the number for the whole vault. A list that is not truncated is still subject to every limit in [pair selection](review-pairs.md). Candidate fields, identities and evidence hashes are the same as in the default output; classifications are checked against all candidates, including those the bound leaves out. The existing refusal above 10,000 candidates still applies.

`review inbox scan` accepts the same options; see [review inbox](review-inbox.md#bounded-scans).

### How ranking works

`duplicate`, `contradiction` and `outdated` candidates come first, in that order, because their rules are narrow and relationship suggestions would otherwise push them past the limit. Within a kind, a pair scores higher when:

1. its passages share words that few other passages use, relative to how much text each has;
2. one page's passage uses the words of the other page's title (frontmatter `title`, else the first `#` heading in the passage), weighted by rarity and counted at one quarter;
3. both pages have link neighbours (incoming or outgoing) in common, where a neighbour with few links counts for more than a hub, also at most one quarter.

The sum is then halved once for each of these frontmatter facts: either page is retired (`status: deprecated`, `superseded_by`, or `x-osb-recall-role: archive`); either is a hub (`type: project` or `index`); either is a dated note (`type: session`); both declare a `project` and the values differ. Nothing is inferred from file names or folders, so an obsolete page that does not say so is not demoted. Ties are broken by identity. The score is a sorting heuristic, not a probability or a confidence, and uses no model or network. Only pairs already nominated by pair selection are ranked, and the 5,000-pair cut there still uses the older pair score.

### Development results

`python3 tests/experiment_review_volume.py` scans the 69-page synthetic set in `tests/fixtures/review-volume` (agent-authored labels, not human-validated) and reports counts without gating on them. The ranking was developed only on pairs inside the Tidewren and Papercairn projects. "Existing" orders by the older pair score, not by the default identity order. Cells are useful pairs in the top 10 / 20 / 50 / 100; ambiguous pairs count as neither hit nor miss.

| Development pairs | Candidates (useful / ambiguous / not) | Missed useful | Existing order | Ranked order |
| --- | --- | ---: | --- | --- |
| relationship | 221 (10 / 16 / 195) | 0 | 1 / 4 / 5 / 8 | 3 / 5 / 9 / 9 |
| all kinds | 224 (13 / 16 / 195) | 7 | 3 / 5 / 8 / 11 | 5 / 8 / 12 / 12 |

Those positions count development pairs only. In the whole-vault list, where other projects' pairs take places too, the same useful development pairs number 0 / 1 / 4 / 5 (existing) and 2 / 2 / 6 / 9 (ranked) in the top 10 / 20 / 50 / 100 for relationship, and 1 / 2 / 5 / 8 and 4 / 5 / 8 / 12 for all kinds.

The seven misses are two duplicates, four contradictions and one outdated pair whose old page declares nothing. Ranking cannot add candidates the detectors do not emit. Ten useful relationship pairs are too few to separate small changes in the weights, most of the ranked top 10 and 20 is still not labelled useful, and the set is small and tidy. **A suggestion that is missing from a list, bounded or not, proves nothing.**

### Held-out result and go/no-go

Scored once, after the ranking was fixed, with `python3 tests/experiment_review_volume.py --projects copperloom mossbell`. The ranking's author had seen a few examples of unhelpful pairs from these projects in the fixture README, so this is not a fully blind test.

| Held-out pairs | Candidates (useful / ambiguous / not) | Missed useful | Existing order | Ranked order |
| --- | --- | ---: | --- | --- |
| relationship | 300 (10 / 25 / 265) | 0 | 1 / 2 / 5 / 8 | 1 / 2 / 7 / 7 |
| all kinds | 301 (11 / 25 / 265) | 9 | 2 / 3 / 6 / 9 | 1 / 3 / 8 / 8 |

The gain on the development pairs did not carry over to the top 10 or 20. The nine misses are four duplicates, three contradictions and two outdated pairs.

- **Go** for the explicit options: they make a scan readable and scoped, state what was left out, and change nothing when unused.
- **No claim** that the ranking beats the older order. Treat it as a reading order and prefer `--page`, `--prefix` or `--kind` to a bare `--limit`: when a vault has many `outdated` candidates, they alone can fill a bounded list.
- **No-go** for automatic invocation or for filling the inbox from a whole-vault scan.

### Cost

On an Apple M4, macOS 27.3, Python 3.14.11, a generated 1,000-page vault with links (3,980 candidates, `pairLimitReached`), median of five warm runs:

| Scan | Time | Peak RSS | Output |
| --- | ---: | ---: | ---: |
| default at 1b4584d | 2.096 s | 131.8 MiB | 2,476,169 bytes, 3,980 candidates |
| default now | 2.050 s | 127.7 MiB | byte-identical |
| `--limit 50` now | 2.065 s | 127.7 MiB | 31,793 bytes, 50 candidates |

The time and memory differences are within run-to-run variation: a bound shortens the output, not the scan. Reproduce by saving the script below as `bench.py`, then running these from the repository root:

```sh
base=$(mktemp -d) && git archive 1b4584d | tar -x -C "$base"
python3 bench.py "$base" "$PWD"
```

```python
import json, os, random, statistics, subprocess, sys, tempfile, time

with tempfile.TemporaryDirectory() as d:
    rng = random.Random(145)
    words = sorted({''.join(rng.choice('bcdfgklmnprst') + rng.choice('aeiou') for _ in range(3)) for _ in range(400)})
    for i in range(1000):
        project, n = divmod(i, 50)
        os.makedirs(f'{d}/vault/wiki/p{project:02}', exist_ok=True)
        links = range(1, 50) if n == 0 else rng.sample(range(50), 3)
        kind = 'project' if n == 0 else 'concept'
        body = ' '.join(rng.choices(words, k=25))
        with open(f'{d}/vault/wiki/p{project:02}/page-{n:02}.md', 'w') as page:
            page.write(f'---\ntype: {kind}\nproject: p{project:02}\n---\n# Page {i} {rng.choice(words)}\n{body}\n\n'
                       + ''.join(f'- [link](page-{x:02}.md)\n' for x in links))
    env = dict(os.environ, HOME=d, OBSIDIAN_AGENT_CONFIG=d + '/none.json', PYTHONDONTWRITEBYTECODE='1')
    env.pop('OBSIDIAN_VAULT_PATH', None)
    for root, extra in ((sys.argv[1], []), (sys.argv[2], []), (sys.argv[2], ['--limit', '50'])):
        command = [sys.executable, root + '/scripts/obsidian-second-brain.py', 'review', 'scan',
                   '--vault', d + '/vault', '--json', *extra]
        times, peaks = [], []
        for _ in range(6):  # the first run only warms the file cache
            with tempfile.TemporaryFile() as out:
                started = time.perf_counter()
                child = subprocess.Popen(command, env=env, stdout=out)
                _, status, usage = os.wait4(child.pid, 0)
                times.append(time.perf_counter() - started)
                child.returncode = os.waitstatus_to_exitcode(status)
                assert child.returncode == 0
                peaks.append(usage.ru_maxrss / (1048576 if sys.platform == 'darwin' else 1024))
                size = out.seek(0, 2)
        print(root, extra, round(statistics.median(times[1:]), 3), 's',
              round(statistics.median(peaks[1:]), 1), 'MiB', size, 'bytes')
```

## Evaluation and rollout

**No-go for default or automatic invocation.** The agent-authored, manually labeled synthetic assessment in `tests/test_wiki_review.py` runs actual pair generation and all four suggesters over seven isolated two-page vaults. Every emitted kind is counted, not just the intended kind; all other kinds are labeled irrelevant except explicitly ambiguous cases. It is reproducible with `python3 tests/test_wiki_review.py`. Results: duplicate 1 relevant, 0 irrelevant, 0 ambiguous, 1 missed relevant; contradiction 1, 0, 0, 0; outdated 1, 0, 0, 0; relationship 1, 1, 2, 0. Excluding ambiguous outputs, overall precision is 4/5 and labeled recall is 4/5; the two ambiguous emissions are reported separately, not silently counted as correct. The relationship false positive is an additional suggestion on the duplicate pair. Two examples explicitly represent ambiguity, including different time scopes. This tiny convenience fixture is neither independent nor representative, and its labels are judgments of review usefulness, not factual verification. A broader independently labeled evaluation is required before considering defaults. Benchmark comparison with equivalent baseline input work is needed separately; maintenance is not an equivalent review algorithm.
