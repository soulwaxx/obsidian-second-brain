# Static maintenance dashboard (issue #145, A40)

**Recommendation: no-go.** Do not ship it. Keep the CLI reports.

The prototype works and meets its safety checks. The reason is missing demand:
nothing found shows that anyone needs it, and it adds a surface that must follow
the retrieval policy.

This folder is not in the npm package. Nothing runs it unless you do.

## Method

```sh
python3 experiments/dashboard/dashboard.py --vault /path/to/vault --output /absolute/report.html
python3 tests/experiment_dashboard.py            # behaviour checks
python3 tests/experiment_dashboard.py --measure  # timing and size
```

It runs `maintenance --json` (following pagination) and `evidence premises
--json` as subprocesses, then writes one HTML file. It reads no page itself, so
the reports' retrieval policy is the only policy.

- No JavaScript, no links, no external resources, no server. The page has a
  `default-src 'none'` Content Security Policy.
- All values are escaped. Control, bidirectional and other invisible characters
  are shown as `[U+202E]`.
- Rows keep the reports' order. The file shows its generation time and says that
  it is a snapshot.
- At most 1,000 findings and 100 premise pages. It says when it left rows out.
- The output must be a new absolute path outside the vault. Mode is `0600`.
- After both reports it asks `maintenance` to confirm its first snapshot. A page
  edit or policy change in between refuses the run and writes nothing. A change
  after that check, or to the evidence ledger, is not detected by it.

## Results

Checked with hostile file names, page titles, statuses, declared premise paths
and finding fields:

- Script tags, quotes and `javascript:` text stay text. Titles never appear,
  because neither report returns them.
- `no-search`, `withdrawn` and mistyped pages do not appear, also after a policy
  change and a new run. `no-recall` pages do appear.
- **An old HTML file is never updated.** It still names a page that you later
  withdraw. Delete old files yourself.
- Generation uses no socket, in the prototype or in the report processes.

One rule had to be added on top of the reports. `evidence premises` repeats the
declared path of an excluded premise page, which its
[documentation](../../docs/retrieval-policy.md) allows. The dashboard replaces
that path with "a page excluded from retrieval". This is the kind of rule a
second surface has to keep in step.

### Comparison with the CLI

Synthetic vault of 1,000 short pages. Median of 5 runs. macOS 27.3, Apple M4,
Python 3.14.11, load average about 3.7 because other work ran at the same time.
Treat the times as rough.

| | 100 findings | 1,000 findings |
| --- | ---: | ---: |
| `maintenance --limit 100` (first page) | 2.3 s | 2.3 s |
| all `maintenance` pages | 2.3 s | 23.9 s |
| `evidence premises` | 2.3 s | 2.3 s |
| dashboard | 6.9 s | 26.7 s |
| CLI text, first page | 18 KB | 18 KB |
| HTML file | 29 KB | 282 KB |

- The dashboard is not faster. Each report call scans the whole vault again, and
  the final snapshot check is one more scan.
- Steps: the dashboard is one command and opening a file. The CLI is two
  commands up to 100 findings. At 1,000 findings it is ten `maintenance` pages,
  by hand or in a shell loop, and one `premises` command.
- Gain: one table with both reports that can be read and searched in a browser.
- Losses: no `--page`, `--scope`, `--type` or `--severity` filters, and no way to
  open a listed page from the file.
- Cost: a copy of page paths on disk that goes stale. If `evidence premises`
  refuses the vault (for example one invalid dependency declaration), there is no
  dashboard, although `maintenance` alone might still work.

## Evidence of need

Searched on this branch: the 310 comments then on issue #145, issue and pull request
titles and bodies, and the repository text.

- No user asked for a dashboard or an HTML report. All comments on #145 are by
  the maintainer. The only mentions of a dashboard are the plan itself (A33, A40
  and their notes).
- [Issue #73](https://github.com/soulwaxx/obsidian-second-brain/issues/73)
  earlier excluded "a viewer UI (Obsidian is the UI)".
- No real-vault check recorded that the maintenance report was too hard to read.

This search cannot see requests made elsewhere.

## Limits

- Only synthetic vaults. No person tried to work from the file.
- Not opened in a browser by an automated test. The checks parse the HTML.
- The output check compares the vault and `wiki/` directories. It does not know
  about other vaults or synced folders.

## Fallback and what would change the decision

Fallback: `obsidian-second-brain maintenance` with its filters, and
`obsidian-second-brain evidence premises`. No new surface.

Reconsider if a user asks to review findings outside a terminal or an agent, or
if real use shows several hundred findings that are read in full. Then first
compare a plain Markdown or text export of all pages of the report, which needs
no HTML escaping. Any version must keep the policy tests, and shipping would need
a documented warning that old files are not updated.
