# Guided source review

`source-review` shows what is left to do when you compare one wiki page with one
local source file. It reads the vault and prints the next command. It never runs a
step, never approves one and stores nothing.

```sh
obsidian-second-brain source-review --root-id research-notes \
  --source-root "/absolute/path/to/research notes" \
  --asset-id asset-report --locator reports/current.pdf --page wiki/reports.md
```

You choose the root ID, the asset ID and the page. The IDs are the ones described in
[source baselines](source-baselines.md); the guide never invents them. Add `--json`
for a program. This is a command-line tool only, not an MCP or Pi tool.

## Steps

| Step | Command it prints | What it means |
| --- | --- | --- |
| `capture` (optional) | `capture-inspect` | Keeps an exact copy of a text source. The review does not need it. |
| `observe` | `observe-inspect` | Records the hash of the source bytes you look at. |
| `page` | `batch-inspect` | Publishes the page after you compared it with the source. Use the unchanged text when no edit is needed. |
| `baseline` | `baseline-inspect` | Records that this page version was compared with these source bytes. |
| `source-check`, `source-history`, `evidence-report` | the same names | Read-only reports for after the review. |

Each writing step keeps its own inspect, its own plan hash and its own approval. An
approval of one step never opens another. The guide prints only the inspect command;
you apply with the plan hash that inspect returns, after reading it.

The printed input is complete except for the values listed under "Fill in": times,
the page text and, when there is a choice, the page batch. The guide does not guess
them.

Step states:

- `done`: the vault already records it for the current bytes.
- `next`: do this now. `next` at the top of the JSON names it.
- `confirm`: a completed batch already published the current page text, but nothing
  records why. Use it only if it was made after comparing the page with this source.
- `waiting`: an earlier step comes first.
- `available`: optional, or a report you can run.
- `blocked`: nothing else is offered until this is solved.
- `unavailable`: does not apply, for example a capture of a binary file.

The whole review is `needs-action`, `blocked` or `reconciled`. `reconciled` means
that the comparison is recorded. It does not mean that the page is true.

## Repeating, rejecting and interrupting

Run it as often as you like. Every run works out the steps again from the evidence
ledger, the batch journals and the current files:

- **Rejected step:** if you do not apply an inspected plan, nothing changed, and the
  same step is still next.
- **Interrupted step:** the guide stops and prints `batch-recover` for the unfinished
  batch. You can also roll it back while that is still allowed.
- **Changed source:** the review starts again at `observe`. Earlier batches for this
  page and source are not offered again.
- **Changed page:** the review returns to `page`.
- **Moved source:** give the new `--locator`. The guide prints `--allow-move`, which
  you should keep only if it is the same source.

A page edited with ordinary file tools has no batch receipt. Publish the same text
once with the printed `batch-inspect` to get one.

## Limits

- One source and one page per run. The source must be a regular file under the given
  root, without symlinks.
- A withdrawn page is refused. Page text and source text are never printed.
- Web pages and other remote sources have no local file to observe. Use
  `source-record` and the [evidence ledger](source-baselines.md#source-record-identity).
- It reads every batch journal, so it stops when one cannot be read, as the write
  commands do.
- If `sync.owner` and the vault's state folder disagree, it refuses and names the
  problem, because every step would refuse too.
