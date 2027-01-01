# Checkpoints and changes

A checkpoint records the SHA-256 of every visible wiki page at one moment.
`changes since` later compares the current pages with it. It works the same
whether pages were edited in Obsidian, another editor, a shell or by a sync
tool, and it needs no Git repository. Nothing creates, updates or removes a
checkpoint except these commands; hooks, finalize and sync never do.

```sh
obsidian-second-brain changes create --name before-review --vault /path/to/vault --json
obsidian-second-brain changes since --name before-review --vault /path/to/vault --json
obsidian-second-brain changes list --vault /path/to/vault --json
obsidian-second-brain changes delete --name before-review --vault /path/to/vault --json
```

Creating and deleting checkpoints is CLI-only. The opt-in MCP tool `wiki_report`
can list them and show changes, without the paths of excluded and deleted pages
(see [the MCP guide](mcp.md#reports)). Pi has no tool for this. It never writes a wiki page and never
writes to Git. **A change says that bytes differ, not that anything is wrong.**

A name is 1–64 characters from `a-z`, `0-9`, `.`, `_` and `-`, starting with a
letter or digit. `create` refuses an existing name: delete it first or use
another one. At most 50 checkpoints are kept per vault.

## What is recorded

For each page: its vault-relative path, the SHA-256 of its raw bytes and, when
valid and unique in the wiki, its [`x-page-id`](page-identity.md). Also the
name, UTC creation time, schema version and the vault's canonical real path.
**No page text** is stored.

The pages are those of the page catalog. `index.md`, `log.md`, `_plan.md`,
hidden files, symlinks, hard-linked files and names that differ only in case or
Unicode form are not included. A page with malformed or non-UTF-8 frontmatter is
hashed and has no ID. IDs hidden this way cannot be checked for uniqueness.

`changes` is an owner audit of bytes, so it ignores
[`x-osb-retrieval`](retrieval-policy.md): every page above is recorded and
reported by path and hash, including `no-search` and `withdrawn` pages. No page
text is output. Adding or removing a declaration is `modified`, never `deleted`,
and a deletion of an excluded page is still reported. Do not give this output to
a reader who must not learn those paths.

Limits are those of the maintenance scan: 1,000 pages, 256 KiB per page, 16 MiB
of pages in total, and the catalog's 10,000 directory entries. A vault over a
limit is refused; there are no partial checkpoints.

## Changes since a checkpoint

The result has `counts` for `added`, `modified`, `deleted` and `moved`,
`total`, the page counts of both sides, `warnings` (normally empty) and a list of
`changes` sorted by path:

| `kind` | Fields |
| --- | --- |
| `added` | `page`, `hash` |
| `modified` | `page`, `previousHash`, `hash` |
| `deleted` | `page`, `previousHash`, and `stillPresent: true` when a file or link of that name is still there but is not a visible page |
| `moved` | `from`, `page`, `previousHash`, `hash`, `evidence`, `contentChanged` |

Pages are matched in this order:

1. `evidence: "page-id"`: the same unique valid `x-page-id` is on another path.
   The ID wins over the path, so two swapped pages are two moves, and a new page
   that takes the old name is `added`. A copied or reassigned ID can mislead.
2. The same path: `modified` when the hash differs, otherwise not listed.
3. `evidence: "content"`: identical bytes are at exactly one removed and one
   new path. This shows byte identity only, not that a person renamed the file.
   With two or more candidates on either side, they stay `deleted` and `added`.

A page renamed and edited without an ID is `deleted` plus `added`. `deleted`
means that the recorded page is no longer visible. That also covers a page that
became a symlink, a hard link or a name collision: those are marked
`stillPresent: true`. A page in a folder that became a symlink is not marked,
because symlinked folders are not opened. An unreadable folder refuses the whole
comparison. When a page with an ID moves
onto another page's path, the page that was there before is `deleted` although
the path is in use. Timestamps are never used as evidence.

`--limit` is 1–100 (default 10). When more remain, `continuation` gives
`offset` and `expectedSnapshot`:

```sh
obsidian-second-brain changes since --name before-review --offset 10 --expected-snapshot SNAPSHOT --json
```

A continuation is refused as stale when the listed changes or the checkpoint
differ; run `since` again. Every call reads every page, and refuses the result
when a page is added, removed or changed while it is being read.

`since` and `list` write nothing: no file, folder or lock.

## Moved and unavailable vaults

A checkpoint belongs to the vault's canonical real path.

- A missing or unmounted vault is refused (`vault-unavailable`), as is a vault
  without a `wiki/` folder (`wiki-unavailable`).
- An empty `wiki/` against a checkpoint with pages is refused (`wiki-empty`),
  not reported as every page deleted. If you did delete every page, delete the
  checkpoint. A partly synced folder cannot be detected: its missing pages are
  reported as deleted.
- Another vault mounted or placed at the same path cannot be told apart by path.
  When no recorded page is visible by path, ID or content, `warnings`
  contains `no-recorded-page-remains`; if the two vaults share a page path, ID or
  content there is no warning.
- On a case-insensitive disk, a vault path typed with different letter case can
  be refused as `checkpoint-other-vault`; use the original spelling.
- `obsidian-git`: the state moves with the folder. After a move, rename or copy,
  `since` refuses it (`checkpoint-other-vault`) and `list` shows
  `recordedVault` with `vaultMatches: false`. It stays until you delete it.
- `external` and `none`: the state stays under an ID derived from the old path.
  The new path is refused until setup creates its layout
  (`state-layout-missing`), and then has no checkpoints (`checkpoint-missing`).
  `doctor` reports the old directory as `orphaned-state`. Moving the vault back
  to the old path makes its checkpoints usable again.

Changing `sync.owner` to or from `obsidian-git` does not copy checkpoints.

## State and safety

One JSON file per checkpoint, at
`.vault-meta/lifecycle/checkpoints/<name>.json` for `obsidian-git`, or
`lifecycle/checkpoints/<name>.json` in the per-vault external state directory for
`external` and `none`. Nothing is stored in `wiki/`. The selected config and the
state layout must agree for every command. In a Git repository, `create` and
`delete` require the lifecycle state to be effectively ignored and untracked, as
for the [review inbox](review-inbox.md); no ignore rule is edited.

Version 1 has exactly `version`, `vault`, `name`, `created` and `pages`, an
object from path to `{"hash", "pageId"?}`. A symlinked folder or file, an
oversized (8 MiB), malformed or unknown-version file is refused and left as it
is. `list` shows an `error` for such a file, and `delete` removes a regular file
even when it cannot be read.

`create` scans, writes a private staged file, scans again and publishes it by
atomic rename while holding a lock on the folder. An interrupted run leaves no
partial checkpoint; a killed process can leave an unused `.checkpoint-*.tmp`
file. Of several
simultaneous `create` commands with one name, one publishes and the others fail,
possibly with a message about a changed scan or an existing folder. The lock
coordinates this command only; it cannot lock pages against other
editors after the last check. `status: published-durability-unconfirmed` (or
`deleted-…`) means the change is visible but the directory sync failed.

## Cost

On an Apple M4, macOS 27.3, Python 3.14.11, a synthetic vault of 1,000 pages
(3.6 MB, all with IDs), median of five warm runs:

| Command | Time | Peak RSS | Output |
| --- | ---: | ---: | ---: |
| `create` | 0.90 s | 43.0 MiB | 138 bytes |
| `since`, unchanged | 0.68 s | 43.4 MiB | 342 bytes |
| `since`, 200 changes, `--limit 100` | 0.64 s | 43.4 MiB | 25,895 bytes |

The checkpoint file is 119,156 bytes. Save this as `bench.py` and run
`python3 bench.py "$PWD"` from the repository root:

```python
import json, os, random, statistics, subprocess, sys, tempfile, time

root = sys.argv[1]
with tempfile.TemporaryDirectory() as d:
    rng = random.Random(145)
    for i in range(1000):
        os.makedirs(f'{d}/vault/wiki/p{i // 50:02}', exist_ok=True)
        with open(f'{d}/vault/wiki/p{i // 50:02}/page-{i:04}.md', 'w') as page:
            page.write(f'---\ntype: concept\nx-page-id: id-{i:04}\n---\n# Page {i}\n' + 'synthetic words ' * rng.randint(50, 400))
    env = dict(os.environ, HOME=d, XDG_STATE_HOME=d + '/state', OBSIDIAN_AGENT_CONFIG=d + '/none.json', PYTHONDONTWRITEBYTECODE='1')
    env.pop('OBSIDIAN_VAULT_PATH', None)
    code = ('import sys\nsys.path.insert(0, sys.argv.pop(1) + "/scripts")\nimport wiki_changes, config_contract\n'
            'from module_loading import load_source\ncli = load_source("cli", sys.path[0] + "/obsidian-second-brain.py")\n'
            'raise SystemExit(wiki_changes.main(sys.argv[1:], config_path=cli.config_path, resolve_vault=cli.resolve_vault,\n'
            '    load_config=config_contract.load_config, state_agreement=config_contract.state_agreement))\n')

    def run(*args):
        with tempfile.TemporaryFile() as out:
            started = time.perf_counter()
            child = subprocess.Popen([sys.executable, '-c', code, root, *args, '--vault', d + '/vault', '--json'], env=env, stdout=out)
            _, status, usage = os.wait4(child.pid, 0)
            elapsed = time.perf_counter() - started
            child.returncode = os.waitstatus_to_exitcode(status)
            out.seek(0)
            output = out.read()
            assert child.returncode == 0, output
            return elapsed, usage.ru_maxrss / (1048576 if sys.platform == 'darwin' else 1024), len(output)

    def measure(label, args, before=lambda: None):
        results = []
        for _ in range(6):  # the first run only warms the file cache
            before()
            results.append(run(*args))
        times, peaks, sizes = zip(*results[1:])
        print(label, f'median {statistics.median(times):.3f} s (range {min(times):.3f}-{max(times):.3f}),',
              f'peak RSS {statistics.median(peaks):.1f} MiB, output {sizes[-1]} bytes')

    state = d + '/vault/.vault-meta/lifecycle/checkpoints/base.json'
    measure('create', ['create', '--name', 'base'], lambda: os.path.exists(state) and os.remove(state))
    size = sum(os.path.getsize(os.path.join(c, f)) for c, _, files in os.walk(d + '/vault/wiki') for f in files)
    print('wiki bytes', size, 'state file bytes', os.path.getsize(state))
    measure('since (unchanged)', ['since', '--name', 'base'])
    for i in range(0, 1000, 10):
        os.rename(f'{d}/vault/wiki/p{i // 50:02}/page-{i:04}.md', f'{d}/vault/wiki/p{i // 50:02}/moved-{i:04}.md')
        with open(f'{d}/vault/wiki/p{i // 50:02}/page-{i + 1:04}.md', 'a') as page:
            page.write('edit\n')
    measure('since (200 changes, limit 100)', ['since', '--name', 'base', '--limit', '100'])
```
