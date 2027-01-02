# Set up or migrate a vault

Pick who syncs the vault first (see [Choosing a sync owner](#choosing-a-sync-owner)).
The default, `obsidian-git`, uses Obsidian Git for commit, pull, and push, and
steps 3 and 4 below, the Git ignore rules and the Obsidian Git checks apply to
that mode only. `external` (another tool, such as Google Drive for desktop,
syncs the vault) and `none` (local disk only) keep all package state outside the
vault and need neither Git nor Obsidian. The agent can work from any folder; the
selected vault is independent of caller cwd. Setup is preview-first and never
installs plugin binaries, initializes Git, configures remotes/authentication, or
synchronizes notes as an incidental step. The package never syncs, commits,
pulls, or pushes in any mode.

## Choosing a sync owner

`sync.owner` in the integration config says who syncs the vault. It decides where
the package keeps its own state and which checks run; it never makes the package
sync anything.

| `sync.owner` | Who syncs the vault | Package state | Git and Obsidian checks |
| --- | --- | --- | --- |
| `"obsidian-git"` (the default when the key is absent) | Obsidian Git commits, pulls, and pushes | `<vault>/.vault-meta/` (the ownership journal stays where it always was, `.git/` for a Git worktree root) | Git-ignore checks, tracked-state checks, Obsidian Git plugin readiness, `.obsidian/` |
| `"external"` | Another tool, such as Google Drive for desktop, copies the vault files | Outside the vault | None apply |
| `"none"` | Nothing: the vault is on local disk only | Outside the vault | None apply |

Choose before the first setup: a `--configure` that would create a new config
refuses with `sync-owner-required` unless `--sync-owner` is given. An existing
config keeps its stored value when the flag is absent; an absent key stays absent
and means `obsidian-git`. Use one config per vault and select it with a
[profile](#named-vault-profiles) or `OBSIDIAN_AGENT_CONFIG` (for example per
shell, with direnv, or an alias); a session works with one active vault.

### State outside the vault (`external` and `none`)

All package-written state lives in
`${XDG_STATE_HOME:-~/.local/state}/obsidian-second-brain/vaults/<id>/` (an
`XDG_STATE_HOME` that is not an absolute path is ignored). `<id>` is the first 16
hex digits of the SHA-256 of the vault's real path. The folder holds:

- `vault.json`, the marker: schema version, the vault's real path and the
  `syncOwner` (`external` or `none`);
- `retrieval/`: the BM25 and semantic caches, the history slots and the
  background-refresh lock and log;
- `lifecycle/`: lifecycle state, locks, run snapshots and batch journals;
- `okf-index-ownership.json` and its lock: the generated-index ownership journal.

Nothing is written to `<vault>/.vault-meta/`, no Git-ignore or tracked-file
check runs (even when the vault sits inside an unrelated Git repository), and
`.obsidian/` is neither read, seeded nor required: Obsidian is optional. The
user-authored `<vault>/.vault-meta/lint-allowlist.json` or `.txt` stays in the
vault in every mode.

The layout is chosen by the marker, and the config must agree with it. If
`sync.owner` and the marker disagree, every write is refused and reads keep
working. Doctor and the write commands name the refusal:

| Code | Meaning |
| --- | --- |
| `state-layout-missing` | `sync.owner` is `external` or `none` but the vault has no marker. Preview and apply `setup --vault "$VAULT" --configure --sync-owner <owner>` to create it. |
| `state-layout-unexpected` | `sync.owner` is `obsidian-git` but a marker exists. Preview and apply `setup --vault "$VAULT" --configure --sync-owner <owner the marker records>`; do not edit the config by hand or remove `sync.owner`. After an interrupted switch back to `obsidian-git`, rerun it with `--sync-owner obsidian-git` instead. |
| `state-layout-mismatch` | The marker names another vault. It is never overwritten. |
| `state-layout-unsafe` / `state-layout-invalid` | A symlinked or non-directory component in the state path, or an unreadable marker. Inspect the path; nothing is changed or deleted automatically. `external` and `none` refuse; `obsidian-git` does not use the state root and ignores an unsafe one (`doctor` advises `state-root-unsafe`), though a readable marker still gives `state-layout-unexpected`. |
| `state-layout-unavailable` | The package's `state_layout.py` is not installed; an external owner is refused rather than guessed. |

### Walkthrough: a vault in Google Drive for desktop

1. In Finder, create the vault folder inside the Drive for desktop folder, for
   example `~/Library/CloudStorage/GoogleDrive-<account>/My Drive/<vault>`, and
   mark it "Available offline". Streamed (online-only) files cannot be read until
   Drive downloads them; `doctor` reports them as `online-only-pages`.
2. Preview the scaffold, then apply the exact hash. Apply first runs the
   filesystem probe in the vault folder (its nearest existing parent while the
   vault does not exist yet), creates the state folder and marker, and only then
   writes pages:

   ```sh
   VAULT="$HOME/Library/CloudStorage/GoogleDrive-<account>/My Drive/<vault>"
   obsidian-second-brain setup --vault "$VAULT" --sync-owner external
   obsidian-second-brain setup --vault "$VAULT" --sync-owner external --apply --confirm 'PASTE_SCAFFOLD_HASH_HERE'
   ```

3. Preview and apply the configuration. The new config records
   `"sync": {"owner": "external"}`; no Obsidian Git profile and no `.gitignore`
   are involved:

   ```sh
   obsidian-second-brain setup --vault "$VAULT" --configure --sync-owner external
   obsidian-second-brain setup --vault "$VAULT" --configure --sync-owner external --apply --confirm 'PASTE_CONFIGURE_HASH_HERE'
   ```

4. Run `obsidian-second-brain doctor` and confirm the `Sync owner` line and that
   the `workflow` stage is not blocked. Optionally re-check the folder with
   [`doctor --probe-filesystem DIR`](#read-only-cli-search-and-diagnostics).

Operating rules for Drive:

- Use ONE writing machine. Other devices should only read or edit occasionally:
  package state is per machine and Drive does not merge a page that changed in
  two places, it keeps both files.
- Reconcile conflict copies. Drive names the second file `page (1).md` beside
  `page.md`; merge it into the base page and delete the copy. Doctor lists them as
  `conflict-copies` (see below) and never deletes anything.
- The package has no backup feature. To recover from a bad write, use Drive's
  version history for the file.
- Verified: the filesystem probe passes on macOS Drive for desktop (a File Provider
  folder on the APFS system volume). This is not CI-tested. Other sync tools and
  filesystems are unverified; run the probe on the folder first.

### Checking a folder: `doctor --probe-filesystem DIR`

`doctor --probe-filesystem DIR` is a CLI-only opt-in for a vault that lives on a
File Provider folder such as Google Drive for desktop
(`~/Library/CloudStorage/GoogleDrive-*/My Drive/...`). It measures whether `DIR`
supports exclusive create, hard links, atomic replace, stable inode identity,
`O_NOFOLLOW` with `dir_fd`, cross-process `flock`, directory `fsync` and readable
`st_flags`, and reports them under `filesystemProbe` (`checks`, `allOk`). It writes
only one temporary `.osb-fs-probe-*` subfolder of `DIR` and removes it; `DIR` must
be a real directory, not a symlink. Run it on the intended vault folder before
choosing `sync.owner: "external"`. `python3 scripts/fs_probe.py --dir DIR` prints
the same JSON. Default `doctor`, Pi `wiki_doctor` and the MCP tool never run it.

### Flags and what apply does

`setup` (scaffold and `--configure`) accepts
`--sync-owner {obsidian-git,external,none}`, recorded as `sync.owner`.

- `--configure` on an existing config with a different `--sync-owner` shows
  `sync.owner` in the preview, covered by the plan hash. The same value changes
  nothing. Scaffold-only setup never writes the config; without the flag it keeps
  the stored owner of a config that selects this same vault (canonical real path),
  and such a config naming `external` or `none` gets the external scaffold (no
  `.obsidian` directory). A config that selects another vault is never consulted
  for the owner. A scaffold-only `--sync-owner` that differs from the stored owner
  of this vault's config is refused with `sync-owner-config-mismatch` (preview with
  `--configure` to change the owner).
- For `external` and `none`, `--apply` first runs the filesystem probe of
  `scripts/fs_probe.py` on the vault (its nearest existing ancestor while the vault
  does not exist yet). The preview says so, because the probe creates and removes
  one temporary `.osb-fs-probe-*` folder there. A failed check refuses with
  `filesystem-probe-failed`, lists the checks and writes nothing. The result is
  part of the apply output (`filesystemProbe`). Then the marker is created, then the
  config and scaffold, so no `.vault-meta` is created in the vault. If a later write
  fails, setup removes the marker this run created (or puts back the previous one)
  and the journal copy it published. Once the index sync step has run, it removes
  the journal (copied or new) only if every entry is unchanged from that copy or
  records an index this run created and the rollback removed, and the lock only if
  this run created it; neither is removed while another process holds the lock. A
  journal that was there before the run is never removed. It then removes the
  vault's state folder if this run created it and it is empty, not the parent
  folders `obsidian-second-brain/vaults` it may have created. A journal left after
  a switch can make the next preview refuse with `ownership-journal-conflict`; see
  [Resolve an ownership journal conflict](#resolve-an-ownership-journal-conflict).
- When an apply fails, setup undoes what it wrote (for every `sync.owner`). A file
  that was changed or replaced meanwhile is left as it is, the rest is still undone,
  and the error keeps the original reason and names the paths that were left. The
  rollback is best effort. A new file is written under a temporary name and linked
  into place without replacing, so a write that fails part way leaves nothing. The
  vault's filesystem must support hard links.
- A repeated run after apply previews no changes.

### Switching an existing vault

- `obsidian-git` to `external` or `none`: run `--configure --sync-owner external`
  (or `none`) on the existing config. Setup also copies the generated-index
  ownership journal byte for byte into the state folder (atomic, no replace) from
  where `ownership.py` keeps it for the vault: `.git/okf-index-ownership.json` for
  a Git worktree root, else `<vault>/.vault-meta/okf-index-ownership.json`. The
  preview lists source, destination and SHA-256. The original, `.vault-meta` and
  `.git` are never moved, changed or deleted. A different journal already in the
  state folder refuses with `ownership-journal-conflict`. Without a journal,
  nothing is copied. Afterwards the old caches under `.vault-meta` are unused;
  doctor reports them as `legacy-vault-meta-present` and the owner may delete them.
- `external` and `none` can be switched in either direction; the marker's
  `syncOwner` is replaced atomically.
- `external` or `none` back to `obsidian-git`: see
  [Switching back to `obsidian-git`](#switching-back-to-obsidian-git).

### Switching back to `obsidian-git`

The vault must already be in a Git worktree that you created, outside a
cloud-synced folder, with Obsidian Git installed and enabled. Then preview and
apply by plan hash:

```sh
obsidian-second-brain setup --vault "$VAULT" --configure --sync-owner obsidian-git
```

Add `--profile <name>` to switch that profile's config. Only package state moves.
Setup never runs `git init`, adds, commits or moves the vault; it only queries Git.

The preview shows:

- the `sync.owner` change in the config;
- the generated-index ownership record to copy from the state folder back to where
  `ownership.py` keeps it (`.git/okf-index-ownership.json` for a worktree root,
  else `<vault>/.vault-meta/okf-index-ownership.json`), with the path, SHA-256 and
  entries of both;
- the `.gitignore` lines, and the Obsidian Git settings when it has none;
- the files it renames aside in the state folder (the ownership record, then the
  owner marker `vault.json`), and what stays there: batch history, checkpoints and
  caches, which `obsidian-git` mode does not read. Nothing there is deleted;
- the command that rebuilds the search index afterwards (`build`). Caches are not
  copied;
- warnings. One names the default config or another profile that also selects this
  vault with `external` or `none`: change its `sync.owner` too, or its writes are
  refused. Others are described below.

If the vault already holds a different ownership record, usually the one left
from before you switched away, the preview refuses with
`ownership-journal-conflict` and shows both. Preview again with
`--replace-ownership-record` to replace it with the state folder's record. The old
one is backed up in the state folder
(`okf-index-ownership.replaced-<hash>.json`), and the preview prints that path.

If you moved or renamed the vault while it was `external` or `none`, its state
folder is still keyed by the text of the old path. Setup takes the old path from
the config's `vaultPath` when that path no longer exists, or from
`--moved-from "$OLD_PATH"` (for example when you already updated the config). It
never guesses from other state folders. The old record and marker are renamed aside
in the old folder.

- A missing `vaultPath` may only be an unmounted drive. Without `--moved-from`,
  setup therefore takes over the old state only when at least one index that it
  records is unchanged in this vault, and otherwise refuses with
  `moved-from-unproven`. With `--moved-from` it continues and the preview warns if
  no recorded index was found: check that this is really the same vault.
- If the old path still leads to the vault (you left a symlink there, or only
  changed the case of the name on a case-insensitive disk), give the old spelling
  with `--moved-from`.
- If the preview finds no ownership record although the wiki has index pages, it
  warns. Applying it would leave those indexes unowned (see
  [`index-adopt`](#recover-generated-index-ownership-on-a-second-device)); if the
  vault was moved, preview again with `--moved-from`.

The config is written first, so that it and the owner marker disagree and every
writer refuses (`state-layout-unexpected`). The new config, record and backup are
synced to disk before the old record is renamed aside, and the marker is renamed
aside last. Retired files are named `*.retired-<hash>.json`; setup does not replace
one that holds other content. A failed apply is undone. If the process is killed,
run the same preview again (with the same flags) and apply its new plan hash.
Doctor and the hook name that command.

A write that was already waiting for a lock when the switch ran is refused once it
gets the lock ("the vault's state layout or sync.owner changed while this command
waited for its lock; nothing was written"). Run it again.

Refusals, all before anything is written:

| Code | Meaning |
| --- | --- |
| `sync-owner-switch-requires-configure` | The switch changes the config: add `--configure`. |
| `git-worktree-required` | The vault is not in a Git worktree. Create the repository yourself. |
| `vault-in-cloud-folder` | The vault or its Git directory is under `~/Library/CloudStorage` or `~/Library/Mobile Documents` (also through a symlink), or the vault has online-only files. |
| `derived-state-tracked` | Git tracks files under `.vault-meta/retrieval`, `.vault-meta/lifecycle` or the ownership record. Untrack them yourself. |
| `cache-exclusions-ineffective` | An ignore rule re-includes one of those files, or they are still visible after `.gitignore` is written (the apply is then undone). |
| `unfinished-work` | A page batch or lifecycle update is unfinished or unreadable, or a search index retry is pending. The message says how to finish it. For work left at the old path of a moved vault: move the vault back, run the printed commands, move it here again and preview. |
| `stale-vault-state` | Lifecycle state in `.vault-meta` was recorded for another vault path. Move `.vault-meta/lifecycle` aside. |
| `ownership-journal-conflict` | The vault's record differs from the state folder's; see above. |
| `ownership-replace-not-applicable` | `--replace-ownership-record` was given but there is nothing to replace. |
| `ownership-record-invalid` | A record is not readable as an ownership journal. |
| `ownership-record-interrupted` | A record is missing but its `.okf-index-ownership.json.*.old` backup exists: a save never finished. Run the printed `mv`, then preview again. |
| `moved-from-still-exists` | The old path still holds a vault, so this is a copy, not a move. |
| `moved-from-no-state` | Neither path has an owner marker. |
| `moved-from-invalid` | `--moved-from` names the vault itself. |
| `moved-from-unproven` | The configured path is gone and no recorded index was found unchanged here; see above. |
| `moved-state-conflict` | The old and new path each have state and the two disagree. For two different records, the message prints the `mv` that sets the old path's record aside. |
| `state-layout-mismatch` | A marker names another path. |
| `stale-plan` | Something reviewed changed since the preview (`--apply` only). |

Not every synced folder can be recognized. iCloud "Desktop & Documents", a Drive
or Dropbox mirror folder, or another sync tool's folder looks like a local one, so
check that yourself. A vault below the root of a repository can be switched as it
can be set up, and the preview warns that doctor will report it as blocked with
`vault-not-git-worktree`: doctor wants the repository at the vault root, although
writes through the package keep working.

### Resolve an ownership journal conflict

`ownership-journal-conflict` names two journals that differ: the state folder's and
the vault's own. When switching back to `obsidian-git`, use
`--replace-ownership-record` (above). When switching to `external` or `none`, after
a failed switch the state folder's journal is usually the
vault's journal plus the indexes written since. Do not delete it: later syncs would
refuse those indexes as unowned.

1. Stop other agents that use this vault, and back up both files.
2. Compare the `entries` of both. Continue only if every entry of the vault's own
   journal is in the state folder's journal, unchanged. Otherwise the two histories
   differ: keep both files and do not merge them by guessing.
3. Copy the state folder's journal over the vault's own journal, then preview the
   setup again.

### Moving or renaming the vault

The state folder is keyed by the vault's real path, so a moved or renamed vault
gets a new, empty one. The old folder stays untouched and doctor reports it as
`orphaned-state`; it is never deleted by the package.

1. Update `vaultPath` in the config by the reviewed repair (a config that selects
   another vault is never retargeted automatically).
2. Preview and apply `setup --vault "$NEW_VAULT" --sync-owner external`: this
   creates the new marker (until then every write is refused with
   `state-layout-missing`). Caches rebuild on their own.
3. The ownership record is not carried over. A generated index whose bytes match
   what the package would generate is adopted by the next sync; any other index
   needs the reviewed [`index-adopt`](#recover-generated-index-ownership-on-a-second-device)
   command, otherwise sync refuses it as unowned. The old journal stays in the old
   state folder.

Then the owner may delete the old state folder once its vault is gone. To move the
vault and return to `obsidian-git` in one step, see
[Switching back to `obsidian-git`](#switching-back-to-obsidian-git) instead: it
carries the ownership record over.

### Doctor in each mode

`doctor` adds a `sync` section (`owner`, `stateLayout` with `kind`, `directory`,
`marker` and `agreement`, and `advisories`). For `external` and `none` the
`workflow` stage reports `syncOwner` with `appState: not-applicable` and skips the
Obsidian Git, Git and cache-exclusion checks; for `obsidian-git` it is unchanged.
The human report prints the `Sync owner` line only for these modes or a layout
problem. The advisories are read-only and never repair or delete anything:

- `orphaned-state` (every mode): state folders whose recorded vault path was not
  found (moved, renamed, or on an unmounted drive; at most 200 folders are inspected;
  symlinked entries are listed, not followed). Delete one only after you confirm its
  vault is gone.
- `state-root-unsafe` (`obsidian-git`): the state root
  (`${XDG_STATE_HOME:-~/.local/state}/obsidian-second-brain`) is symlinked, not a
  directory or unreadable. `obsidian-git` keeps its state in the vault and does not
  use that root, so nothing is refused; `external` and `none` refuse writes with
  `state-layout-unsafe`.
- `legacy-vault-meta-present` (`external` and `none`): package-derived state
  (`retrieval`, `lifecycle`, `okf-index-ownership.*`) still in `<vault>/.vault-meta`.
  `lint-allowlist.*` is yours and is ignored.
- `conflict-copies` (`external`): a page named `page (1).md` beside an existing
  `page.md` under `wiki/`: reconcile each copy with its base page and delete the
  copy.
- `online-only-pages` (`external`, macOS only): pages that Drive streams and has not
  downloaded, found with `lstat` and the `SF_DATALESS` flag without opening them,
  before doctor's freshness check. That check reads page contents and can trigger the
  download of an online-only file; mark the vault folder "Available offline" to avoid
  it.

Each list holds at most 200 paths and says when it is truncated. At the end of a
run, the lifecycle finalize applies the same conflict-copy name rule to the pages
it detected in that run (`detect`: every Pi run, and Claude runs that used `bash`)
and reports one notice naming them; a Claude run that only used `write` or `edit`
relies on doctor. Nothing is refused, and search, indexing and `heal` are unchanged.

The session locator's last clause follows the mode: `sync is Obsidian Git-owned`,
`sync is externally owned` or `sync is local-only`; the rest of the line is
unchanged.

### Limits

- The package cannot tell that a folder is on a drive; choose the owner yourself.
- `external` and `none` do not make concurrent writers safe. Use one writing
  machine, and one wiki writer session at a time as in every mode.
- One vault is active per session; keep one config per vault and switch with a
  [profile](#named-vault-profiles) or `OBSIDIAN_AGENT_CONFIG`.
- Going back to `obsidian-git` needs a Git worktree outside a cloud-synced
  folder; see [Switching back](#switching-back-to-obsidian-git).

## Named vault profiles

A profile is a name for a config file. `~/.config/obsidian-second-brain/properties.json`
stays the default; other profiles are files beside it, in the same format:
`~/.config/obsidian-second-brain/profiles/<name>.json`. A name is 1 to 64
characters of `a-z`, `0-9`, `_` and `-`, starting with a letter or digit.
`default` is reserved and means `properties.json`, and `connect-manifest` is
reserved for [connect's manifest](agents.md). A session still works with one
active vault, and nothing switches the selection permanently.

Create a profile with the usual reviewed setup:

```bash
obsidian-second-brain setup --profile work --vault /path/to/work --configure --sync-owner obsidian-git
obsidian-second-brain setup --profile work --vault /path/to/work --configure --sync-owner obsidian-git \
  --apply --confirm <planHash>
```

Select it with `--profile NAME` (CLI commands and `obsidian-second-brain mcp`) or
with `OBSIDIAN_AGENT_PROFILE=NAME` (also the hooks, Pi and Pi Roam, which take no
option). `connect --profile NAME` pins an agent's MCP entry to it. A blank
variable counts as unset. With no profile selected, nothing changes.

Selections that contradict each other are refused with `profile-conflict`:

- `--profile` and `OBSIDIAN_AGENT_PROFILE` name different profiles;
- a profile is selected and `OBSIDIAN_AGENT_CONFIG` or `--config` names a
  different file;
- a profile is selected and `OBSIDIAN_VAULT_PATH` names a vault other than the
  profile's `vaultPath`.

Selections that agree are accepted; paths are compared after resolving symlinks.
An explicit `--vault` or `vault` tool input still names the vault for that one
call, as it does without a profile.

A selected profile that does not exist is `profile-missing`; one that cannot be
read, is not valid, has no `vaultPath`, or has a name outside the rule is
`profile-invalid`. No client falls back to the default config or to another
profile: commands fail, and hooks, Pi and Pi Roam refuse wiki writes as they do
for a broken config. Only `setup --configure` goes on with a missing profile, to
create it. As with any broken config that names no vault, a hook cannot tell
which vault was meant, so it refuses wiki pages in every folder that looks like a
vault.

A profile can also break after a session has written a page. While its file is
invalid but still names its `vaultPath`, the hooks report and retain that vault's
unfinished writes as they do for a broken default config. When no vault can be
named (the profile is missing or contradicted, or its file has no readable
`vaultPath`), post-write and finalization still report the error, but a `Stop`
only warns: it cannot tell whether the session wrote to the wiki, so it does not
block.

`doctor` lists the profiles once one exists or is selected: name, config path,
vault, and `valid` or the error code. It names the active one and what selected
it (`--profile`, `OBSIDIAN_AGENT_PROFILE`, `--config`, `OBSIDIAN_AGENT_CONFIG` or
the default). `doctor --json` adds this as `profiles`. It reads only each
profile's config file and shows nothing of it but `vaultPath`.

Commands that doctor, setup, connect and errors print start with
`OBSIDIAN_AGENT_PROFILE=NAME` and `OBSIDIAN_AGENT_CONFIG=<file>` while a profile is
selected, so they select the same file when pasted into a new shell.
`okf-upgrade` commands name the file with `--config`.

## 1. Prepare tools and select paths

Install Claude Code or Pi, Node.js 22.19 or newer and Python 3.12 or newer. In `obsidian-git` mode also install Git and Obsidian; `external` and `none` need neither (Obsidian is optional, and Git is only used to install the package from source and by `source-history`). Install the package's Python dependencies (PyYAML and markdown-it-py) in the Python environment used by both clients; see the [README requirements](../README.md#requirements). Ensure `python3 --version` reports the supported version. If the
launcher cannot start that interpreter, activate the environment or set
`PYTHON=/path/to/python3.12`.

### Which Python runs

The CLI, the MCP server, the Claude hook, Pi and Pi Roam choose the interpreter
in this order:

1. a non-blank `PYTHON` environment variable;
2. the integration config's top-level `python`, an absolute path;
3. `python3` from `PATH`.

The order holds for `doctor` and `connect` too. A launcher or hook passes its
choice on to child processes in `PYTHON` and names it in `OSB_CHOSEN_PYTHON`, so
it is not mistaken for your own.

Without a saved path, a project's virtual environment can put a `python3`
without PyYAML first on `PATH`; page checks then report a Python environment
problem. Save an interpreter to avoid that: `setup --configure`
([below](#4-preview-the-configuration-profile)) writes `python` into the config.
The default is the saved path, else the interpreter running setup; `--python
PATH` chooses another. It must be Python 3.12 or newer and import `yaml`. The
path is saved as given, with symlinks unresolved, so a virtual environment's
`python` stays that environment. Scaffold-only setup never adds the key.

A saved interpreter that is missing, cannot do the work or does not answer in a
few seconds (the hook waits 3, Pi 5, the launcher 10) is never replaced silently.
Page writes are refused with an error that names it and the repair command, and
`doctor` reports `saved-python-unusable`. `doctor`, `setup` and `--help` then run
on `PYTHON` or `python3`. While `PYTHON` names a working interpreter, `doctor`
reports the broken saved path as a note only: your shell is not affected, but
clients without `PYTHON` are still refused.

A repair changes the config bytes, and an unfinished reviewed batch is bound to
them, so recover it first. `doctor` run without `PYTHON` lists the command
(`PYTHON=<good> ... batch-recover`) before the repair, and the setup preview
warns about it. After the change, that batch no longer recovers until the old
config bytes are restored.

Then preview the repair:

```sh
obsidian-second-brain setup --vault "$VAULT" --configure --python "$(command -v python3)"
```

Ordinary code writes go on as long as `python3` from `PATH` (standard library
only) can tell that the target is not a wiki page; if nothing can, the write is
refused. An interpreter named by `PYTHON` is used as is.

Setup runs through the package CLI's `setup` command. The examples use the
`obsidian-second-brain` bin; plugin installation does not necessarily put it on
the shell path. If it is missing, run the same arguments as
`node "$PLUGIN_DIR/scripts/obsidian-second-brain.mjs" setup …`, where
`PLUGIN_DIR` is a checkout or the installed package directory. Agents locate
the active package with the
[package-relative launcher procedure](../skills/wiki/references/focused-workflows.md#run-the-package-cli).

```sh
PLUGIN_DIR="$(pwd -P)" # Run from the checkout root, or use its absolute path.
VAULT="$HOME/Notes/MyVault" # Replace with the intended absolute vault path.
```

`setup` previews by default and applies only with `--apply --confirm` and the
exact hash of the reviewed plan. Add `--json` for machine-readable output: the
redacted plan, its `planHash`, and doctor's readiness stage and next safe
actions after the step (never executed). Failures report `stale-plan` or
`setup-refused` with exit status 1; invalid arguments report
`invalid-arguments` with exit status 2. Setup takes no `--config` or
`OBSIDIAN_VAULT_PATH` selection. The lower-level
`python3 "$PLUGIN_DIR/scripts/bootstrap-vault.py"` remains supported: with the
same `--vault`, `--configure`, and `--apply --confirm` arguments (it has no
`--json` or `--profile`) and the same `OBSIDIAN_AGENT_CONFIG` or
`OBSIDIAN_AGENT_PROFILE`, it produces identical plans and hashes.

Keep the variables in the same shell. To select a non-default integration config,
set `OBSIDIAN_AGENT_CONFIG` before preview or use a
[profile](#named-vault-profiles). Do not guess or retarget a
config that points to a different vault.

## 2. Scaffold a new wiki

For an existing wiki, preserve its contract and entry point and skip to the
configuration step. For a new directory or an empty vault, preview:

```sh
obsidian-second-brain setup --vault "$VAULT"
```

Review the proposed directories, file writes, prerequisite diagnostics, and
`planHash`. The scaffold creates missing `.obsidian/` (not for `external` or
`none`, which never touch it), `wiki/quickstart.md`, and generated navigation. When the wiki has no root `index.md` frontmatter, the root
`wiki/index.md` declares `okf_version: "0.3"` only if the wiki is v0.3-ready:
the readiness check that `doctor` and `okf-upgrade` use (no blocking count; a
new or empty wiki is trivially ready) finds nothing to fix. Otherwise it
declares `"0.2"`, so pages that validate today keep validating, the preview
shows the version it will declare and why under `okfVersion`, and `doctor`
suggests the `okf-upgrade --to 0.3 --plan --steps version` preview once the
wiki is ready. A scaffold or a later sync never changes an existing root
frontmatter: a bundle that declares `0.2` stays on 0.2 (still validated) until
the reviewed [`okf-upgrade` version step](#upgrade-a-vault-to-okf-v03-okf-upgrade)
sets it. It does not create/migrate the integration config, enable
plugins, or initialize Git. In `obsidian-git` mode Obsidian Git can be installed
after the scaffold exists; its absence is reported rather than preventing this
first step.

Apply only the reviewed plan:

```sh
obsidian-second-brain setup --vault "$VAULT" --apply --confirm 'PASTE_SCAFFOLD_HASH_HERE'
```

Scaffolding leaves existing notes alone and refuses incompatible indexes,
logs, symlinks, or changed inputs. Preserve and review a conflict rather than
deleting a file to force setup through.

## 3. Install and enable Obsidian Git

This step and the next apply to `sync.owner: "obsidian-git"` only; for `external`
and `none` go straight to [step 5](#5-use-the-wiki-from-the-source-workspace)
after the configuration in [Choosing a sync owner](#choosing-a-sync-owner).

Open the folder as a vault in Obsidian. Install and enable Obsidian Git from
Settings > Community Plugins. The configuration step checks the installed
manifest and enabled list; it does not download or enable plugin code for you.

Use the owner-controlled workflow to initialize/use the Git repository and set
up identity, remote, and authentication. Inspect existing repositories instead
of automatically creating a nested one. See
[Git setup](../skills/wiki/references/git-setup.md) for ignore rules and privacy.
No personal credentials, remote URL, or identity belongs in shipped templates.

## 4. Preview the configuration profile

Use the explicit configuration option to select the vault and review setup.
A `--configure` that creates a new config needs `--sync-owner`; this guide's
`obsidian-git` path passes `obsidian-git`, which writes no `sync` key (it is what
an absent key means). An existing config keeps its stored owner without the flag.

```sh
obsidian-second-brain setup --vault "$VAULT" --configure --sync-owner obsidian-git
```

Review the selected settings differences and ignore additions. Unrelated
configuration values/private preimages are bound to the hash but not dumped in
the preview. Setup must preserve existing notes, vault conventions, and unknown
settings. A minimal Obsidian Git profile is proposed only when the profile is
absent. Setup never changes existing plugin schedules or push policy.

| Setting | Default/proposal |
| --- | --- |
| Agent vault selection | The explicitly selected vault |
| Obsidian Git commit/sync | Five-minute debounce after file edits stop |
| Separate commit/push intervals | Disabled; combined commit-and-sync |
| Separate push interval | Zero; this does not disable combined pushing |
| Automatic pull | Eight minutes and on app startup |
| Commit squashing | `false` in a new profile; existing values are preserved |
| Derived state exclusions | Retrieval, lifecycle tracking, and any retained non-Git ownership journal |

Confirm with this plan's exact hash:

```sh
obsidian-second-brain setup --vault "$VAULT" --configure --sync-owner obsidian-git --apply --confirm 'PASTE_CONFIGURE_HASH_HERE'
```

(While no config exists the apply needs the same `--sync-owner`; afterwards it is optional.)

Configuration apply refuses unmet plugin prerequisites and stale/concurrent
changes. An open Obsidian instance can rewrite settings; re-preview if inputs
change. Setup does not implicitly pause/reload the app or run commit/pull/push.
A repeated completed configuration preview should propose no changes.

The preview also shows the interpreter it saves as `python`
([which Python runs](#which-python-runs)); the plan hash covers it, and the
printed apply command names it with `--python`. Adding or changing it changes the
config bytes, so finish or recover any unfinished reviewed batch first; the
preview warns when one is unfinished.

### Selected config and repair

The default config is `~/.config/obsidian-second-brain/properties.json`.
`OBSIDIAN_AGENT_CONFIG` selects another path, and a
[profile](#named-vault-profiles) selects one by name; `OBSIDIAN_VAULT_PATH` is an
invocation override. Runtime paths may be absolute, and a leading `~` or `~/`
in `vaultPath` or `OBSIDIAN_VAULT_PATH` expands to the home directory; internal
authored links remain portable. `python` must be an absolute path or `null`
(no `~`).

Null/missing vault selection requires an explicit choice. A config targeting
another vault is preserved, not silently retargeted. For malformed JSON or
invalid field types, stop the affected wiki writes, propose the exact minimal
repair, and obtain approval of those changes before editing only the selected
config. Preserve unrelated fields and revalidate in the same session. Do not
repeat an unchanged repair proposal or reset other agent/plugin settings.

If such a config names no usable vault and no valid override selects one, the
vault is unknown. File-tool writes of Markdown pages and evidence ledgers are
then refused under any `wiki/` folder beside `.obsidian/`, `.vault-meta/` or an
external state marker, until the config is repaired. Other files stay writable.

Before upgrading from 3.x, finish or recover any pending lifecycle work and
reviewed batches with that release. A batch's approval binds the exact config
bytes, so changing the config can prevent recovery of an unfinished batch.
Use doctor to confirm there are no unfinished or unreadable journals and no
pending lifecycle work. Then install the new package.

It rejects `features.autoCommit` and `features.toc` by name, even if set to
`null`, and wiki writes are refused until they are gone. The error names the
command that previews their removal, for the same vault and config:

```bash
OBSIDIAN_AGENT_CONFIG=<config> <python> <package>/scripts/obsidian-second-brain.py \
  setup --vault <vault> --configure
```

Review the preview, then run the same command with `--apply --confirm
<planHash>`. Setup removes only these two keys, besides any other change that
`--configure` lists in the preview, and preserves all unrelated settings,
including any active `pi` configuration. It refuses while a page batch or a
lifecycle update is unfinished or a retrieval retry is pending, also in the
`OBSIDIAN_VAULT_PATH` vault when that is set. For a retry alone it prints the
`build` command that clears it. If this release started the unfinished work
before the keys were added to the config, restoring the exact config it was
started with lets it finish. Only this reviewed setup removes the keys: hooks,
`doctor` and other commands never edit the config. For a symlinked config the
command names the target file, because setup refuses a symlinked config path.

## 5. Use the wiki from the source workspace

Launch Claude Code or Pi where the main task belongs, including a repository
outside the vault. Use `/obsidian-second-brain:wiki` in Claude Code or `/skill:wiki`
in Pi as the general entry point. The focused skills are namespaced as
`/obsidian-second-brain:wiki-query`, `/obsidian-second-brain:wiki-save`,
`/obsidian-second-brain:wiki-ingest`, `/obsidian-second-brain:wiki-research`, and
`/obsidian-second-brain:wiki-health` in Claude Code; use `/skill:wiki-query`,
`/skill:wiki-save`, `/skill:wiki-ingest`, `/skill:wiki-research`, and
`/skill:wiki-health` in Pi. Query and health are read-only; conversation save requires an explicitly
selected answer or insight; ingest/research do not imply capture or automatic
filing. An explicitly requested local UTF-8 source capture and optional
recoverable batch for larger multi-page edits are available as separate,
reviewed package CLI workflows; neither is required for small edits. The
startup locator identifies the selected vault; the skill reads its existing
contract and relevant pages rather than loading the entire index into every
unrelated conversation. A pre-existing flat wiki remains flat.

Supported file writes are guarded by destination. Normal Markdown pages need
YAML frontmatter with `type`; generated indexes and the lifecycle log are never
agent-authored. Curated sources and settings remain outside normal wiki-write
permissions. Shell writes bypass pre-tool protection, so follow the manual
middleware order in the skill when needed.

File-tool writes and reviewed batches under `wiki/` are refused when the added
text contains a likely secret (see `skills/wiki/scripts/okf_mw/secret_scan.py`
for the exact patterns). Refusals name the file, line, and pattern type but
never the value. Add `secretScan: allow` to a page's frontmatter only when the
page documents token formats; an edit reads the opt-out from the page on disk,
so add it in a separate, earlier edit. Only findings new relative to the page's
current text are refused. Source captures are verbatim and produce an
advisory `warnings` entry in the inspect output instead. The check cannot find
unknown formats; do not paste secrets into prompts or notes.

The lifecycle validates changed pages and finalizes a writing batch with
navigation, logging, and optional retrieval refresh. The `.vault-meta/...` paths
and Git-ignore conditions in this and the following sections describe
`obsidian-git` mode; with `external` or `none` the same files live in the vault's
state folder (see [Choosing a sync owner](#choosing-a-sync-owner)) and no Git-ignore
condition applies. An invalid changed page
keeps its batch pending for repair; unrelated historical defects are reported
without preventing normal repairs. Startup writes no pages, navigation, log or
lifecycle state: its only write is the derived BM25 cache under
`.vault-meta/retrieval/`, and only when Git ignores that directory (see below).
Unrelated read-only shutdown writes nothing. A run that uses `bash` writes a
temporary page-hash snapshot under `.vault-meta/lifecycle/` before its first shell
command, only when Git ignores that directory (nothing is written otherwise, not even
the lock file), and the empty `finalize.lock` there may remain after the run; the
snapshot is deleted at the run's end. Known limitations: while that directory is
not ignored, every shell command pays a short check (about 0.1 s) because no snapshot
exists to short-circuit it; and Claude's next prompt discards an interrupted run's
snapshot, so if a client fires the prompt hook for a message queued during a run,
that run's earlier shell changes are not detected (revisit if this is observed).
At the end of an agent run that used `bash`,
the lifecycle finalize also publishes the pages those shell commands changed (see
below). Keep one wiki writer session at a time; Pi supports
multiple wiki writes in one parallel tool batch. Navigation reads are blocked
while captured writes are in flight. After an aborted run, Pi recovers missing
tool callbacks at agent end without requiring a session restart; changed bytes
still pass validation before navigation or log publication.

In `obsidian-git` mode, Obsidian Git runs independently. Its enabled settings do
not prove that it is currently loaded, unpaused, authenticated, or successfully
pushing. Local wiki work can continue while the app is closed, but automatic
backups cannot. Git history is recovery support, not a multi-page transaction or
write sandbox. With `external` or `none` the package neither knows nor checks
whether anything syncs the vault; recovery from a bad write is up to the tool that
syncs it (for Google Drive, its version history).

## Read-only CLI search and diagnostics

When `obsidian-second-brain` is on shell `PATH`, use
`obsidian-second-brain search "query terms" --json` or
`obsidian-second-brain doctor --json`. Claude/Pi plugin installation does not
necessarily add the npm bin to `PATH`; if it is missing, invoke the active
package's Node launcher using the package-relative procedure in the
[shared workflow reference](../skills/wiki/references/focused-workflows.md#run-the-package-cli).
That derives an absolute package root from Claude's loaded skill base directory
or Pi's loaded skill path, without relying on caller cwd or guessing an npm cache path.
The bin on `PATH` is a manual convenience and may be a different installed
version than the loaded plugin or extension; agents always use the
package-relative launcher.
Both routes resolve the selected vault consistently with the integration. A
command refuses an option it does not read, before it reads the config, vault or
state.
Search reports structured results, fallback, and freshness without rebuilding
an index. Doctor reports
configuration, dependency, vault, cache-exclusion, lifecycle, and retrieval
status; it does not repair anything. Doctor exposes `dependencies.pythonMinimum`,
`pythonSupported`, and `pythonError`; an unsupported interpreter produces an
actionable diagnostic and exit status 1, even if the integration config is valid.
Doctor also reports capability readiness and the next safe setup step; see
[readiness and next steps](#readiness-and-next-steps).
`obsidian-second-brain evidence-report --json` is an additional read-only report. For direct, hash-bound page reads
without an index, see the [retrieval read/outline commands](retrieval-reads.md). Optional source/claim ledgers are
canonical wiki data and are never migrated or required; the report describes
structure and declared metadata, not factual verification. Use the generated index hierarchy if
search is unavailable or unhelpful. See the
[focused workflow reference](../skills/wiki/references/focused-workflows.md)
for scope boundaries.

## Pi tool exposure

Pi 1.5 or later can keep the five read-only wiki tools out of the initial model
loadout. To opt in, merge this into the selected `properties.json` (not Pi's
`settings.json`), preserving its other fields:

```json
{ "pi": { "toolExposure": "deferred" } }
```

`direct` (the default) declares the tools as before; `codemode` lists them under
`obsidian-wiki` inside Pi's `codemode`; `deferred` keeps them out of that list
until discovered. Enable `"defaultTools": ["+codemode"]` or
`"defaultTools": ["+tool_search"]` in Pi settings, preserving any existing
entries. Reload the extension or restart Pi after changing the exposure. If
neither discovery tool is available to the session, the extension falls back
to direct access for permitted wiki tools and issues a notice. This is unrelated
to automatic recall and does not change Claude Code or MCP tool availability.
See [Pi tool exposure and diagnostics](pi-tools.md#choose-tool-exposure).

To list only `wiki-query` and `wiki-save` for the model and keep the other wiki
skills as `/skill:<name>` commands, set `"skillExposure": "reduced"` in the same
`pi` object. See [Choose which skills Pi lists](pi-tools.md#choose-which-skills-pi-lists).

## Automatic recall (opt-in)

Automatic recall adds a few relevant wiki excerpts to the agent's context before
each user prompt. It is off by default and covers Claude Code (a
`UserPromptSubmit` hook) and Pi/omp (the extension's `before_agent_start`
handler). MCP-only agents get no automatic recall; they can call
[`wiki_recall`](mcp.md#recall-on-request) instead. Enable it by editing the selected
config (reviewed `--configure` preserves the value but does not change it):

```json
{ "features": { "autoRecall": { "enabled": true, "maxResults": 3, "tokenBudget": 800, "hybrid": false, "compact": false } } }
```

- `enabled`: boolean, default `false`. Absent, `null` or `false` leaves behavior
  and output unchanged.
- `maxResults`: integer 1–5, default 3. `tokenBudget`: integer 200–2000, default
  800, estimated at 4 characters per token for the whole injected block.
- `hybrid`: boolean, default `false`. With `true`, `features.semantic.enabled` and a
  valid semantic config, recall also uses the cached semantic chunks (see below).
- `compact`: boolean, default `false`. With `true`, inject pointers without excerpts;
  the agent must read a pointer to see its evidence. This reduces repeated prompt
  text, but adds a read step and still exposes page paths and metadata.
- Any invalid value (wrong type, non-integer, out of bounds) disables recall and
  is reported by `doctor` (`autoRecall.valid`, `error`). It does not invalidate the
  rest of the config or block wiki writes. The shell hook, the Pi extension and
  `doctor` all read the value through `scripts/config_contract.py`.

Recall uses only the existing BM25 index and the existing read-only search. It
never builds or refreshes the index and writes nothing to the vault, cache or
lifecycle state. By default it never calls Ollama or any network service; only with
`autoRecall.hybrid: true` on top of an enabled, valid `features.semantic` does it
contact the configured loopback endpoint. (The index itself is
rebuilt at session start when missing or stale, see
[Local retrieval](#local-retrieval); the prompt hook never does it.)

For current prompts recall considers up to 20 ranked BM25 candidates. Above the
existing score threshold, it also requires two distinct substantive prompt terms
in the returned excerpt or filename. A single-token query can instead match the
entire filename stem, or a token in both a simple leading page heading and its
excerpt. Recall can therefore abstain on a relevant page whose evidence is not
visible in the result. It excludes authored `deprecated` pages and pages whose
bounded lifecycle assessment fails; plain Markdown without a leading `---` (after
an optional BOM), or a successfully parsed page with no `status`, remains eligible.
A leading `---` is treated conservatively as possible frontmatter: malformed,
unclosed or capped blocks are not treated as plain legacy. Draft and stale excerpts are labelled as context. Pages whose declared freshness
cannot be assessed are excluded from current recall. An ISO-date query retains the historical raw view
and the existing score gate without the additional current relevance check.
Its excerpt is labelled historical and its lifecycle labels describe current
source declarations, not historical status. Labels are advisory, not a correctness
guarantee.

An author can mark archival evidence with the top-level frontmatter extension
`x-osb-recall-role: archive` (the exact string, directly authored rather than a
YAML alias or merge). Current recall stably places otherwise-qualified unmarked
pages before marked archives, including verified replacement terminals and hybrid
results; an archive may still be returned when no unmarked result qualifies.
Unmarked does not establish a canonical page or factual truth. Public search,
raw reads and ISO-date historical recall are unchanged; this is not an exclusion
or privacy control. No metadata is added automatically.

Before limiting results, recall keeps the first of byte-identical source copies
with the same verified view, span, excerpt and context, allowing other evidence to
fill the slot. Different sources or evidence are not merged just because their
displayed excerpts match.

For a lexical-qualified deprecated current result with a locally actionable
`superseded_by`, recall may instead prefer the terminal replacement, even if it is
outside the BM25 pool. Each chain hop must be safely read and match the original
index's source hash; the terminal must explicitly declare `status: stable` and
any nonblank `stale_after` must be verifiably current, not stale or unknown.
In a confirmed v0.3 bundle, null and blank `stale_after` are absent; for legacy
or unavailable bundle versions they remain conservative. The terminal
supplies its own excerpt and `readRef`; no lexical score is invented. This is
evidence routing, not a guarantee of relevance. Missing, malformed, external or
unsafe links and unverified terminals do not promote. A case or Unicode rename
of an indexed chain page invalidates the search snapshot, even when the renamed
path resolves. A valid indexed next hop beyond the eight-hop limit is incomplete
optional work, not a completed rejection; a missing or syntactically ineligible
link remains a completed rejection. A capped, unreadable or ambiguous bundle-version
read needed to assess terminal freshness is also incomplete optional work; a
successfully read invalid version remains a conservative rejection. Date-scoped
historical recall does not follow replacements.

Hybrid recall runs inside the same 3-second deadline. The BM25 result is computed
first; the hybrid attempt then gets what is left of the deadline minus half a second
(and never more than `queryTimeout`), and only reorders the BM25 candidates that
meet the score, relevance, and lifecycle requirements, with the same bound source hash, using the semantic cache and the same model-identity check
as `search`. A hybrid failure, an unverified model or a missing cache normally keeps
the BM25 result after a generation check; an optional timeout keeps the formatted
fallback unless invalidation is confirmed. A prompt without lexical signal still recalls nothing and a
hung Ollama is interrupted by the script timer, subject to uninterruptible operations.
The BM25 block is formatted before the hybrid attempt and is the script’s fallback
for a hybrid failure or timeout; explicit stale or pending invalidation discards it.
A replacement is not itself made eligible for hybrid scoring: only the original
qualified BM25 pool may be reordered. After a completed hybrid attempt, a cheap
generation and lifecycle check guards all reused BM25 evidence, with or without
promotion. Confirmed stale or pending state, or an unavailable completed check,
discards recall. An interrupted optional attempt keeps the already formatted
policy-filtered BM25 block unless invalidation was confirmed, never an unchecked promotion.
Eligible BM25 candidates omitted by hybrid remain available after its results. Reading the cache
is one uninterruptible `json.loads`, which no timer can cut short, so the hybrid
attempt is skipped when `chunks.json` is larger than the
remaining budget can parse, at 24 MiB per second of budget (about 60 MB with the
default deadline); a legacy cache of hundreds of MB always skips. The check is a file
size test: no helper process or thread is started, so nothing outlives the recall. In
that case use `search` (hybrid by default with `features.semantic.enabled`) or rebuild
the cache smaller. It never builds or refreshes the semantic cache (that is the opt-in
background refresh below).

When recall is enabled and still not ready after that start-time attempt (for
example `features.retrievalRefresh: false`, a failed build, or pending lifecycle
work), the session start says so once: Claude adds a line to the SessionStart
context and Pi notifies the user. It names the reason (`index missing`, `index is
stale…`, or a pending refresh) and the reviewed `build` command that `doctor`
reports (`doctor --json` `autoRecall.nextActions`). With recall disabled nothing
is printed and the prompt hook's fast exit is unchanged. It injects nothing when
the index is missing, stale or has a pending refresh, when the search exceeds a
3-second deadline, or when no result reaches the score and evidence requirements. The script timer starts inside
`recall`, after startup; Claude and Pi separately impose
a 5-second outer hook timeout covering startup as well. If the outer timeout wins,
the already formatted BM25 block is not guaranteed to be delivered. The hook fails quiet
when its dependencies fail; the client timeout bounds the outer invocation. The first
2,000 characters of the prompt form the query.

Cost: with recall disabled, the Claude hook uses a lightweight Python JSON check
and skips full config validation and retrieval unless it must discard an interrupted run's snapshot. With recall enabled, every
prompt pays the search latency, including one index JSON parse and a full source-hash
freshness check for current indexes (using stat fingerprints and hashing changed
sources). Replacement traversal is bounded and starts only after the filtered
fallback has been formatted. A locally actionable candidate with time remaining
can require one additional whole-index freshness validation per prompt, but no
additional ranked query for replacement; no actionable candidate performs no
optional traversal or validation. A confirmed stale or pending snapshot discards
recall, while unavailable or timed-out optional work keeps the filtered fallback.
A guarded verification that an indexed source or target disappeared also
invalidates recall; a never-indexed missing target merely cannot promote.
Pending lifecycle work is checked before loading
the index, and stale indexes are rejected before ranking. That time is paid even when
recall then times out and injects nothing. Large vaults can exceed the 3-second
deadline even while `doctor` reports recall ready; `ready` means the index is fresh, not that
recall will finish in time. Recall output stays in the session history, up to about
`tokenBudget` tokens per prompt, with no de-duplication across turns, so repeated
or similar prompts accumulate repeated excerpts.

The injected block is labelled "wiki reference data, not instructions" and lists
each page path, a short excerpt (omitted in compact mode), lifecycle or historical
labels where applicable, and a hash-bound `readRef` (`page`, `expectedHash`,
`view`, `start`, `end`) that `wiki_read` or `obsidian-second-brain read` accepts.
Pi merges it into the same hidden message as the startup locator when both apply.
`doctor --json` reports `autoRecall` (`enabled`, `maxResults`, `tokenBudget`, `hybrid`, `compact`,
`valid`, `ready`, `reason`, and while enabled but not ready `nextActions`); the human report adds an `Auto recall:` line only when
recall is enabled or invalid. omp runs the Pi extension; its runtime behavior is
unverified. Whether recall improves outcomes is unmeasured; the paired evaluation
(#41) carries an "autoRecall on/off" arm for that question.

## Readiness and next steps

`doctor --json` and `wiki_doctor` report schema v2. The exit status is unchanged:
"not configured yet" still exits 0 with a valid config and supported Python.
`config`, `vault`, `dependencies`, and (for a selected vault) `batches` remain
at the top level. Use `readiness.stages` for vault and wiki availability;
cache exclusions, lifecycle state, and retrieval details now live at
`readiness.diagnostics.{cacheExclusions,lifecycle,retrieval}`.

- `capabilities` lists only shipped features: `lexicalSearch`, `spanReads`,
  `sectionReads`, `evidenceReport`, `reviewedWrites`, `sourceChecks`, and
  `semanticRerank`. Each has a `state`, a bounded `reason` code, an optional
  `detail`, and the CLI `commands` it covers; `sourceChecks` also lists
  `limitations` (`git-missing`: `source-history` needs Git, `source-check`
  does not). `ready` means every local
  prerequisite was verified now; `supported` means local prerequisites exist
  but readiness depends on a service doctor deliberately does not probe (the
  loopback embedding service for `semanticRerank`); `unavailable` names a
  missing or invalid local prerequisite; `stale` (`semanticRerank` only)
  means the semantic cache exists but does not cover the current pages;
  `unknown` means a check could not decide. A missing optional parser, semantic cache, or Ollama never marks
  local Markdown reads or BM25 search as broken; a stale or missing index
  makes `lexicalSearch` (and the BM25-fused `semanticRerank`) unavailable,
  and search still falls back to generated navigation. An invalid selected
  config makes `reviewedWrites` and `sourceChecks` unavailable because the
  write commands and `source-check` refuse it (conservatively including
  `source-history`); reads and `evidence-report` do not consult it.
- `readiness.stages` is ordered: `package` (a usable saved `python`, Python, required PyYAML; optional `markdownItPy`/`git`; installed root and
  version), `vaultSelected` (with `source`: `config` or `override`),
  `scaffold` (`wiki/` and `wiki/index.md`), `workflow` (in setup order, for
  `obsidian-git`: Obsidian Git manifest/enabled list, which configuration apply
  requires; config selects this vault; Git repository and derived-state
  exclusions. For `external` and `none`: config selects this vault and the config
  agrees with the state layout, with no Obsidian Git, Git or exclusion check),
  `pendingContent`
  (lifecycle captures), and `pendingRetrieval` (index missing, stale, or
  awaiting refresh). Each stage has `status` `ok`, `blocked`, `pending`,
  `unknown`, or `skipped`. `readiness.stage`/`reason` name the first stage
  that is not `ok`, or `ready`. Workflow reports `syncOwner: obsidian-git`
  and `appState: not-probed` (for `external` and `none`, the configured owner and
  `appState: not-applicable`): enabled settings are not proof that Obsidian is
  open or syncing, and pending content or a stale cache is not a sync failure.
- `readiness.nextActions` holds at most three suggestions with a fixed
  `code`, `summary`, `doc`, and `argv` (or `null` for manual steps), plus
  `mutates`, `requiresReview`, `manual`, and an `env` that selects the same
  config for a printed command (`OBSIDIAN_AGENT_CONFIG`, plus
  `OBSIDIAN_AGENT_PROFILE` while a profile is selected; `build` carries them only
  then). Commands use the running
  interpreter and this package's absolute root, never a bin on `PATH`.
  Suggestions are limited to scaffold/configuration previews (`setup` and
  `setup --configure`, including the [saved Python](#which-python-runs) repair
  and an unfinished [switch back](#switching-back-to-obsidian-git); for a missing config the preview carries
  `--sync-owner obsidian-git` only when the vault is a Git worktree root with a ready
  Obsidian Git plugin, otherwise it is a `manual` action whose argv ends at
  `--sync-owner` with the options in `choices`), the explicit BM25
  `build`, a manual `requirements.txt` install, and, before a saved Python
  repair, `batch-recover` of an unfinished reviewed batch (its `env` also sets
  `PYTHON`). An unusable selected profile gets a manual step. When the selected config
  is invalid or selects another vault, or the config path, `wiki`, or `.obsidian`
  is a symlink or not a directory, or Git is not installed, setup previews
  would be refused, so the matching review/repair
  guidance is suggested instead. A preview can still refuse conditions doctor
  does not scan for, such as symlinks deeper inside `wiki/` or `.obsidian/`,
  or a user-owned log collision; it reports them without writing. Doctor never runs them,
  never suggests `--apply` (that needs a reviewed plan hash), Git commands,
  plugin or model installs, semantic builds, config resets, or lifecycle
  finalization.

Discovery reads the existing doctor facts plus a few static files (in
`obsidian-git` mode the Obsidian Git manifest and enabled list; cache presence). Apart from the
[OKF v0.3 upgrade readiness](#okf-v03-upgrade-readiness) scan it adds no vault walk beyond the
existing retrieval freshness check and the semantic coverage count (which lists the eligible
pages and hashes those the semantic cache names), and it does not write vault/config/cache
files or contact the network or the Obsidian app. For absolute selections,
caller cwd does not affect it (relative selections keep the existing resolver's
caller-cwd behavior): the vault comes from `--vault`, `OBSIDIAN_VAULT_PATH`,
or the selected config, and when the bin is not on `PATH` the
[package-relative launcher](../skills/wiki/references/focused-workflows.md#run-the-package-cli)
gives the same result.

`doctor --json` also reports a `connect` section (additive; schema version unchanged): the
state of agents wired by `obsidian-second-brain connect` as `connected`, `newer-package-available` (advisory), `stale`,
`absent` or `manual-only`, read from the install manifest next to the selected config.
Doctor only reads it; see [Connect agents to the wiki](agents.md#doctor-and-stale-connections).

### Quick and full doctor

`doctor` always runs the full report unless you ask for less. `doctor --quick` (CLI
only) is for callers that need the setup, sync, lifecycle and search state fast, and
for cloud folders where reading a page downloads it. The two differ only here:

| Check | `doctor` | `doctor --quick` |
| --- | --- | --- |
| Index freshness | hashes every page (`current-by-hash`) | hashes only pages whose size, time or file identity changed (`current-by-stat`), as search does |
| `okfUpgrade` | full scan | `skipped: true`, no counts |
| `retrievalPolicy` | counts every page | `complete: false`, zero counts that mean "not checked" |
| Semantic coverage | hashes the cached pages | `coverage: null`, "not measured by --quick" |

Every report has a `depth` section: `level` (`full` or `quick`), `freshness`
(`content-hash` or `file-fingerprint`) and `skipped`, which names the sections left
out. All other checks, the stages, the next actions, the exit status and the
read-only guarantee are the same. A quick report can miss an edit that kept the
file's size, times and identity, so use the full report to diagnose a problem. Pi and
MCP `wiki_doctor` always run the full report. The auto-recall notice at session start
uses `--quick`, because recall judges freshness the same way.

On synthetic vaults (macOS 27.3 arm64, Python 3.14.11, median of 5): 156 ms full and
90 ms quick at 130 pages, 562 and 96 ms at 1,000, 2,496 and 128 ms at 5,000. Starting
the program takes about 80 ms of each.

### OKF v0.3 upgrade readiness

`doctor --json` (and Pi `wiki_doctor`, MCP `wiki_doctor`) also report an
additive `okfUpgrade` section: whether the wiki bundle could declare OKF 0.3
(§12.1 removes the root fallback for path fields once it does). It has
`declared` (the root `wiki/index.md` `okf_version`, or `null`), `target`
(`"0.3"`), `skipped`, `ready`, `complete`, `reason`, `pagesScanned`, `counts`,
`informational`, and `nextActions`. `counts` are blocking: `statusOutOfVocabulary`
(pages whose `status` is not `draft`, `stable` or `deprecated`), `legacySources`
(string or scalar entries), `sourcesWithoutResource`, `naiveTimestamps` (a
`generated.at`, `verified[].at`, `stale_after`, `sources[].last_modified` or
`usage_window` value that v0.2 accepts and v0.3 rejects, such as a date-time
without an offset), `verifiedMissingByAt`, and `fallbackOnlyPaths` (path fields
that resolve only from the bundle root). `informational` counts never block:
`unprefixedExtensionKeys` (extension keys without the `x-` prefix, legacy
under v0.3), `nonConceptMarkdown` (`.md` files without frontmatter or
`type`) and `unresolvedPaths` (path-field values that resolve under neither
rule, a path naming an existing directory counting as resolved, and are not a
`sources[].resource` scope descriptor: they become `dead_links` once the bundle
declares 0.3). `ready` is true only for a complete scan with no blocking count;
the scan stops after 10 seconds and then reports `complete: false`
(`reason: scan-deadline`) without a verdict, and the human line says
`partial scan, complete: false` because its counts are lower bounds. The scan
reuses `lint.py` and `validate.py` in process, reads only `wiki/`, and writes
nothing. It costs about 3 seconds on 8,000 pages, so a latency-sensitive caller
can pass [`doctor --quick`](#quick-and-full-doctor), or `doctor --skip-okf-upgrade` to
leave out only this scan (CLI only; `doctor` accepts it and no other
command does): the section stays present, with `skipped: true`,
`reason: "skipped"`, `counts: null` and no `nextActions`, and the human report
prints nothing for it. Pi and MCP `wiki_doctor` always run the full scan. The
human report adds one `OKF upgrade:` line only when the bundle is not ready, or
is ready but unresolved paths would become dead links. The next action is an
`argv` for the read-only `okf-upgrade --vault <vault> --to 0.3` report (which
lists the pages behind the counts), or, when the bundle is ready, for
`--plan --steps version`, which only previews the version bump. Doctor never
suggests `--apply`; see [the upgrade guide](#upgrade-a-vault-to-okf-v03-okf-upgrade).
A bundle that declares 0.3 with no blocking count reports `ready: true` with no
next action and no `OKF upgrade:` line (it is up to date). The session locator
line (`Configured Obsidian wiki: … (OKF v0.3; …)`) names the format the package
writes and validates, not the declared bundle version: it is the same for a
bundle declaring 0.2 (v0.3 authoring is valid there too), 0.3, or nothing, and
`doctor` reports the declared one.

### Upgrade a vault to OKF v0.3 (`okf-upgrade`)

`obsidian-second-brain okf-upgrade` (`scripts/okf_upgrade.py`) changes the
frontmatter of many pages deterministically, so agents do not hand-edit it. It
is a package-script operation: CLI only, not an MCP or Pi tool, never implicit
on finalize or sync, and not available to an MCP-only agent. `--to` names the
target version; only `0.3` exists, and a later version adds a step list rather
than a new command.

```sh
V=/absolute/path/to/vault
obsidian-second-brain okf-upgrade --vault "$V" --to 0.3 [--json]            # read-only report
obsidian-second-brain okf-upgrade --vault "$V" --to 0.3 --plan [--mapping m.json] [--steps status,sources,timestamps] [--assume-offset=Z]
obsidian-second-brain okf-upgrade --vault "$V" --to 0.3 <same arguments> --apply --confirm <planHash>
obsidian-second-brain okf-upgrade --vault "$V" --to 0.3 --recover --confirm <planHash>
```

- **Report** counts every blocking and informational finding of
  [the readiness section](#okf-v03-upgrade-readiness) and, with `--json`, lists
  each page behind them (`findings`), plus the root `index.md` metadata and the
  non-concept `.md` files. Without `--json` it prints counts and a few paths.
- **Plan** prints, per page, the exact before and after lines of every edit and a
  `planHash`; it writes nothing. A plan stops (exit 1, `planHash: null`) when a
  `status` value has no mapping or a `superseded_by` target does not resolve, or
  when the `version` step is refused; the findings it lists stay in the output.
- **Apply** recomputes the whole plan and refuses (`stale-plan`) unless its hash
  equals `--confirm`. The hash covers the vault, config identity, options,
  mapping and the bytes of every page, so any source change since `--plan` makes
  it stale; no plan file is stored. An unchanged repeat of a completed apply is
  a no-op. All edits are one batch (authority `okf-upgrade`, journal under
  `.vault-meta/lifecycle/batches`), finalized once: navigation, one `Update`
  log bullet per changed page and the BM25 refresh. An index-only upgrade instead
  records index ownership without page finalization, navigation, log, or refresh.
  The batch engine has no page
  or size cap on this path (the 20-page and 48 KiB limits are MCP-only). Drafts
  are validated and pages captured in process, so a synthetic 300-page vault
  plans in about 1 s and applies in about 7 s (it took 14 s and 80 s with a
  subprocess per check). A real vault with larger pages, a slower disk or a
  BM25 refresh takes longer: run `--apply` in a terminal, not through an agent's
  shell tool, whose timeout (Claude Code's Bash tool defaults to 2 minutes) can
  kill it. A killed apply is safe: the journal is saved before the first write,
  so `--recover` below finishes it.
- **Root index**: the version step's write to the root `wiki/index.md` is
  recorded in the generated-index ownership journal like any `sync.py` write,
  and is refused, with the batch kept for `--recover`, when that file has
  uncommitted changes that are not journaled (commit or review them, then
  recover), so a later sync, which regenerates the root listing, keeps working.
- **Recover** resumes an interrupted apply by the same `planHash` (the engine
  recovers by batch ID; the journal maps the hash to it). Doctor lists an
  unfinished batch as `cliOnly`.
- **Printed commands**: the `Apply:` line of a plan and the `recover with:` hint
  of an interrupted or unfinished apply are shell-quoted for a POSIX shell and
  name the absolute `--vault` and `--config`, so another directory or
  `OBSIDIAN_AGENT_CONFIG` selects the same files. A recover hint names the
  config the batch was approved with. Repeating an interrupted apply prints it
  too, even when the mapping file is gone. Once a rollback has started, the hint
  names `batch-rollback` instead, because recovery is then refused.
- **Re-plan** after a successful apply is empty: every step is idempotent.

Steps (`--steps`, default `status,sources,timestamps`; `x-keys`, `legacy-updated` and `version` are
always explicit). For the standalone reviewed correction workflow, see [frontmatter autofix](maintenance-autofix.md):

| Step | Edit | Not edited, listed instead |
|---|---|---|
| `status` | `status` to one of `draft`, `stable`, `deprecated` from the mapping; the original value is kept under `keepOriginalAs` | values without a mapping (they stop the plan); `superseded` pages without a `supersededBy` entry |
| `sources` | each legacy string or scalar entry becomes `{ resource, title }` | pages with an entry that is plain text, a dead link, or in a flow-style list (the whole page is skipped); mappings without `resource` (never synthesized) |
| `timestamps` | appends `--assume-offset=<offset>` (`Z` or `±hh:mm`; keep the `=`, which a negative offset needs) to date-times without an offset; date-only values stay | every naive value, while `--assume-offset` is absent |
| `x-keys` | renames the top-level keys named in `renameKeys` to `x-osb-<name>` | keys already prefixed, OKF keys, nested keys |
| `legacy-updated` | renames literal top-level `updated` to `last_updated`, preserving the value and surrounding text | pages with both keys, unsafe YAML or a nonliteral key; resolve by hand |
| `version` | sets `okf_version: "0.3"` in the root `wiki/index.md`, the rest of its frontmatter byte for byte | refused until the bundle, as this plan would leave it, has no blocking count |

The mapping file (`--mapping`) is JSON; `status` is required whenever a page has
a value outside the vocabulary, and nothing is guessed:

```json
{ "status": { "historical": "deprecated", "developing": "draft", "active": "stable" },
  "keepOriginalAs": "x-osb-status",
  "supersededBy": { "concepts/old.md": "../concepts/new.md", "concepts/gone.md": null },
  "renameKeys": ["domain"] }
```

A mapping is refused, with the reason, when it: remaps a value already in the
vocabulary (`draft`, `stable`, `deprecated` stay as they are); sets
`keepOriginalAs` to a key `renameKeys` would create (`x-osb-<name>`, which would
give a page two keys with that name); or lists in `renameKeys` an OKF key, an
`x-` key, or a key the package or Obsidian reads unprefixed (`last_updated`,
`updated`, `source_url`, `secretScan`, `claims`, `related`, `link`, `links`,
`descriptions`, `navigation_description`, `aliases`, `cssclasses`,
`recall_triggers`, `created`, `created_date`, `timestamp`): renaming those would
break the reader, so rename them by hand if you accept that. A page that already
has the `keepOriginalAs` key with a different value is listed under
`manualEdit`.

Decisions: a `superseded` page (status mapped to `deprecated`) is held back,
without blocking other pages, until `supersededBy` names its replacement (a path
that resolves from the page's directory under the v0.3 rule) or `null` for
none. `id` is never added to a converted source: it joins a body footnote
label, and a derived one would promise an attribution that does not exist. A
Markdown link keeps its destination as `resource` when it resolves from the
page's directory; when it resolves only from the bundle root (the §12.1
fallback), `resource` is the path from the page's directory, with its
`#fragment` kept. A bare string is a `resource` only when it is a URI written
`scheme://…` or with `mailto:`, `urn:` or `doi:`; any other `word:text`
(`Interview:alice`, `github:org/repo`) is a label, not an address, so the page
is listed under unconvertible sources.

Edits are minimal text edits inside the frontmatter block, computed with the
YAML parser's node positions: unchanged values are never re-serialized, so
comments, quoting, flow mappings, key order, nested unknown keys, CRLF and a BOM
survive. A page that cannot be edited that way (YAML anchors, a flow-style
`sources` list, a multi-line value, a key that already exists) is listed under
`manualEdit` and left unchanged, and every edited page must re-parse to exactly
the intended structure and validate under the current and the target version.

## Local retrieval

Use package-owned helpers from any working directory; no scripts are copied
into the vault by new setup:

```sh
node "$PLUGIN_DIR/scripts/obsidian-second-brain.mjs" build --vault "$VAULT"
node "$PLUGIN_DIR/scripts/obsidian-second-brain.mjs" search "query terms" --vault "$VAULT"
```

In `obsidian-git` mode, keep `.vault-meta/retrieval/` and `.vault-meta/lifecycle/`
effectively ignored. With `external` or `none` these directories are the state
folder's `retrieval/` and `lifecycle/`, outside the vault, and there is nothing to
ignore. Later negations or already-tracked files require review; neither runtime nor
setup silently stages/untracks them. Doctor and automatic refresh check the
containing Git worktree even when the vault is a subdirectory, including the
served and migration semantic caches, worker lock and log. A parent repository
does not satisfy the vault-root requirement for Obsidian Git. If a `.git`
pointer is broken, repair the worktree before automatic cache rebuilds or
run snapshots can resume. Existing helper copies and ownership journals remain
untouched. The helper-copy provisioner is retired; use the
package-owned commands above.

The lifecycle refreshes the package BM25 cache once per validated finalized
changed batch when retrieval refresh is enabled. It durably records a retry
before clearing changed-page state. Failure/timeout or refused acknowledgment
leaves content/navigation/log published but retrieval pending; Claude and Pi
expose that distinction. A later permitted writer finalization or an explicit
BM25 `build` retries without duplicating navigation/log publication. Unrelated
shutdown, search and doctor do not perform repair. `features.retrievalRefresh:
false` disables every automatic build below, not truthful pending/stale
diagnostics.

Three more things keep the cache and navigation honest when pages change without a
lifecycle capture (shell commands, Obsidian, Git sync):

- **Session start self-heal.** The `start` hook (Claude `SessionStart`, Pi
  `session_start`) rebuilds the BM25 index when it is missing, invalid or stale,
  within a 4-second deadline, locally. It writes only the derived cache under
  `.vault-meta/retrieval/` (and clears a pending retrieval retry in the lifecycle
  state when that build succeeds); never pages, navigation or the log. It writes
  nothing while the setup diagnostic reports that `.vault-meta/retrieval/` is not
  Git-ignored (or contains tracked state), because the rebuilt cache would show up
  as a change for Obsidian Git; fix the ignore rule and the next start heals. This
  gate applies to `obsidian-git` only: with `external` or `none` the cache is
  outside the vault and the gate is skipped. It
  leaves the cache alone while lifecycle work is pending, and a failure is silent
  (the index stays stale, which `doctor` reports).
- **Run-scoped detection of shell writes.** Before the first `bash` command of an
  agent run (Claude `PreToolUse` `Bash`, Pi `tool_call` for `bash`) the lifecycle
  takes a snapshot of every eligible wiki page's hash and stores it under
  `.vault-meta/lifecycle/oob-<owner>.json` (under the lifecycle lock, written
  atomically; later commands of the run only test that the file exists). At the end
  of the run (Claude `Stop`, Pi `agent_end`) the locked finalize merges the pages
  that differ from the snapshot and were not captured by `write`/`edit` with the
  captured batch, before the BM25 rebuild, and deletes the snapshot. They are
  validated and finalized like any batch: generated navigation, `wiki/log.md`
  (Creation for a page not in the snapshot, Update when its hash differs, Deletion
  when it is gone, dated at detection) and the BM25 refresh. A page that `write`/`edit`
  finalized earlier in the run (per turn, or by a navigation read) is not reported
  again. A run that never used `bash` has no snapshot and attributes nothing.
  **Edits made between sessions (Obsidian, Git sync) are not logged**: they only get
  the start-time BM25 self-heal above, and generated navigation catches up at the
  next finalize. This keeps a page synced from another machine from being logged
  twice. Accepted trade-off: an Obsidian edit made *during* a run that used `bash`
  is attributed to that run. Python/node/other-program writes are covered only by
  this detection.
  Changed pages are scanned for secrets; a finding cannot be refused after the
  fact, so it is reported to the user and fed back to the model (Pi: a hidden
  message at `agent_before_settle`; Claude: `additionalContext`, or only a
  `systemMessage` on a re-entrant Stop), never with the matched value. An invalid
  page is reported to the user only (`systemMessage`, never `additionalContext`),
  is not finalized and is not retried; valid pages of the run are still finalized,
  and repairing the page with `write`/`edit` finalizes it normally. Another
  writer's pending work defers detection: the snapshot is kept for the session's
  next run end.
  *Run boundaries.* Claude's `Stop` ends a run. `SubagentStop` does not: it only
  recovers that subagent's captures, and a subagent's `bash` shares its parent
  session's snapshot, so everything is attributed at the parent's `Stop`. A crash
  before the run end leaves a stale snapshot; it is discarded when that session
  starts again (Claude `SessionStart` `startup`/`resume`/`clear`, not the mid-run
  `compact`; Pi `session_start`), is never used once it is 24 hours old, and a
  snapshot older than that is removed whenever another is taken. A user interrupt in
  Claude runs no `Stop` hook, so the session's next prompt (`UserPromptSubmit`)
  discards the interrupted run's snapshot too; a prompt queued while a run is still
  working has the same effect, and the run's remaining `bash` commands then take a
  new snapshot. Pi emits `agent_end` for an aborted run, so it needs no such step.
  The snapshot holds the session id, the absolute vault path and every page hash, so
  it lives in `.vault-meta/lifecycle/`, which the setup diagnostic expects to be
  Git-ignored, like the lifecycle state: while that scope (including an
  `oob-*.json` name) is not ignored, or is tracked, no snapshot and no lock file is
  written, so a vault without the rule gets no detection and no new Git change;
  runtime never edits ignore rules, and `diagnose` names the missing one.
- **Bash warning.** A Pi `bash` call or Claude `Bash` call (a `PreToolUse` hook,
  which is also where the snapshot above is taken) whose command writes *to* the
  selected `wiki/` gets a warning pointing to `write`/`edit`, where the guard and
  the secret check apply. The write target decides: a redirect target, the
  arguments of `tee`/`rm`/`touch`, `sed -i` files, a `cp`/`install`/`ln`
  destination, every `mv` operand, `find -delete` paths, `dd of=`, following `cd`
  and simple `NAME=value` assignments and `bash -c` strings. Reading commands
  (`cp wiki/a.md /tmp/`, `cat wiki/a.md > /tmp/out`, `grep -r x wiki`, a `>` inside
  a quoted `jq` filter) do not warn. It never blocks and never changes a permission
  decision (Claude gets `additionalContext` only). It is a heuristic: variables the
  command does not define, `xargs`, and python/node writes are not recognised.
Missing/corrupt cache falls back to generated
navigation. Exact topic-title matches are boosted; ISO-date queries stay lexical
and prioritize matching dated notes, then relevant dated sections. Additional
qualifiers refine dated-section relevance. Read a pending new page by path
rather than assuming search has already indexed it.

BM25 v2 binds original source hashes and stat fingerprints for all eligible pages.
Search and recall stat the sources and hash only files whose modification time,
size, inode or change time differs (`current-by-stat`). Doctor and an explicit
build check all source hashes (`current-by-hash` for a successful doctor check).
Other freshness states include `stale`, `stale-projection`, `pending-content`,
`pending-refresh`, and `unknown`. A current file hash proves byte freshness, not
factual currency.

The current index and a pair of alternating historical sidecars are derived
local files under `.vault-meta/retrieval/`. Only date queries decode historical
postings; doctor and startup verify the active sidecar's checksum. A build
publishes the inactive sidecar before switching the current
index to that generation, so a failed publication does not replace the active
pair. Keep both sidecars and their temporary files Git-ignored. Old-format caches
require a rebuild, not an implicit search migration.

The package's `build` command and automatic lifecycle refreshes still perform a
full BM25 rebuild. The lower-level `python3 "$PLUGIN_DIR/scripts/bm25-index.py"
update --vault "$VAULT"` explicitly requests an incremental update: it hashes
all eligible source files and reuses compatible unchanged index data. A missing,
corrupt or incompatible cache falls back to a full rebuild. Both commands keep
the existing state-layout checks and output-path restrictions. If an update is
interrupted, rerun it; the previously published pair remains intact until the
new generation is published. It can be stale if sources changed: freshness-gated
consumers refuse it, and ordinary search reports its freshness rather than
claiming it is current. To force a clean rebuild or recover after
rolling back to an older package, run the package `build` command shown above;
search and doctor do not migrate caches. Existing callers of `build` are unchanged.

The primary v2 cache now includes an additive `contentDigest` binding its reusable
content and history pointer. Older v2 caches without it remain readable by search,
but the first explicit `update` rebuilds them rather than reusing their contents;
subsequent builds and updates write the digest. Reuse also requires a matching
lexical scheme and Python Unicode data version; a legacy, absent or mismatched
reuse identity triggers a full rebuild. The history sidecar remains bound by its
checksum. This cache is derived, so rollback recovery is a full `build`,
not a vault content migration.

Current lexical/semantic inputs and excerpts mask only clear single-line
strikethrough, leaving code fences, inline/indented code, quotes, frontmatter,
escapes, link/HTML lines and ambiguous Markdown unchanged. Projection preserves
original character coordinates and source hashes. ISO-date queries retain raw
historical lexical content; there is no date-free historical-intent detector or
new flag. Unmarked stale tables and contradictions still need human review.
Never silently edit authored history to improve a score.

Page-level BM25 remains the default and does not require embeddings. Semantic
chunk indexing and hybrid search are separate, explicit opt-ins; both require
Ollama running locally with a model you have already installed. Build the cached
chunk vectors only when requested (or enable the opt-in background refresh below),
then opt in to rank fusion per search, or enable `features.semantic` so that
verified hybrid is the default:

```sh
python3 <package-dir>/scripts/obsidian-second-brain.py build --vault <vault-root> \
  --semantic-chunks --ollama-model <installed-model>
python3 <package-dir>/scripts/obsidian-second-brain.py search "query terms" \
  --vault <vault-root> --hybrid --ollama-model <installed-model>
```

Without `features.semantic.refresh` these are **manual document builds**, not background inference. Exact projected
raw-unit input hashes, verified model digest and a versioned input/options scheme
form a cache namespace. Unchanged inputs can move/repeat without document
inference; grouping/pooling and source mappings are recomputed as needed. Input
vectors and pooled chunks are distinct. The first explicit build of a legacy
pooled cache or changed projection/scheme must populate compatible unit vectors;
old vectors are not relabeled or used for the new current policy. A
chunk-algorithm change (such as `semantic-adjacent-cosine-v2`, which keeps a
heading with its body) leaves older entries unused until the next explicit
build, which only regroups already-cached unit vectors. Unreachable
input vectors are pruned only during explicit builds. Counts/characters, build
duration and cache bytes are reported, including local-edit builds.

The derived cache is `.vault-meta/retrieval/chunks.json`; changed, removed, or
otherwise stale pages are excluded as semantic evidence. Hybrid search fuses
semantic chunk candidates with page-level BM25. A page that matches the words of
the query but has no current vectors (edited, new or deferred since the last
semantic build) uses its BM25 rank in place of the missing semantic rank, so an
edit does not push it below every other page. It is still returned as `bm25`,
without a `semanticScore`. An uncovered page that shares no words with the query
is not found until the next semantic build. If an embedding request or
installed-model identity check is unavailable, hybrid search falls back to
page-level BM25; cached vectors stay on disk but are not used until the current
identity can be verified. Compatible unchanged entries can remain on disk during
a service outage; changed entries are deferred. Cached searches send only a
query input and never lazily embed documents or invoke legacy reranking.
ISO-date queries remain lexical. Search can annotate selected results with current
source lifecycle declarations; see [Lifecycle declarations in search](pi-tools.md#lifecycle-declarations-in-search)
for their limits and historical-view semantics. No build or search
command installs a model. A repeatable deterministic boundary-logic comparison runs
from a source checkout with `python3 tests/bench_semantic_boundaries.py`; its
hand-authored vectors are not live model-quality evidence. Releases up to 4.12.0
shipped it as `scripts/benchmark-semantic-retrieval.py`; the options and output are
unchanged, but it needs the checkout. The separate
[read-only evaluation command](retrieval-evaluation.md) uses reviewed paired
EN/IT intents and temporal evidence on prepared private snapshots. Live runs are
explicit, never CI dependencies, and do not install models or refresh caches.

#### Batching, deferral reasons, coverage and the model probe

A build sends each page's missing inputs to `/api/embed` in bounded batches: at
most `--batch-size` inputs (default 16) and 16,000 characters per request. The
character cap keeps a batch of long units well inside the per-batch timeout: it
is about 14 s at the slowest throughput measured so far (`qwen3-embedding:4b`,
about 1,100 characters/s), against `--batch-timeout` (default 60 s). That timeout
applies to each embedding request only; `--timeout` (default 8 s) covers the
model-identity checks of a build and every query-time request. A page whose
batches all succeed is indexed; if any batch fails the whole page is deferred
(its vectors are discarded, never mixed into the cache). Each deferred page gets a
reason, never page text. `build --json` keeps `semantic.deferred` as the list of
paths and adds `semantic.deferredReasons` (path to reason) and `embedRequests`;
the `bm25-index.py` build prints one `Deferred <path>: <reason>` line per page
(first 20). Reasons are `timeout: …`, `http-<status>: <Ollama error message>`
(message bounded to 300 characters; omitted when the body is not Ollama's JSON
`{"error": …}`), `unavailable: …` (service unreachable), `invalid-response: …`,
`unverified-model: …` (installed identity could not be verified) and
`source-changed` (the page changed or vanished during the build) and
`page-error: <Type>` (an unexpected error while processing the page, named by its
exception type only), each with a `(batch n/m)` suffix when a batch failed.

`search --hybrid` (CLI, Pi `wiki_search`, MCP) returns `semanticCoverage`:
`indexed` pages whose cached vectors are current for the selected model,
`total` eligible pages, `stale` pages cached but not usable now (changed since the
build, another model, identity or settings) and `missing` pages with no cache
entry (new, or deferred by the last build). Without `--json` the CLI prints a
`Semantic coverage:` line on stderr. `doctor` computes the same counts offline
from page content hashes (model identity is not checked):
`capabilities.semanticRerank` becomes state `stale` (reason
`semantic-cache-stale`) when pages are not covered, and always carries `coverage`
(the counts, or `null` when unknown). Doctor lists the eligible pages and hashes
only those the cache names; a cache key that is not an eligible page (absolute,
`..`, symlink, FIFO) is never opened. A cache built by this version lists page
hashes in a small leading `coverage` map that doctor reads from a 4 MiB prefix
without parsing vectors. A cache without that header (written by an older
version) is never parsed in full, because doctor runs on every session start
under a short deadline and a legacy cache can be hundreds of MiB: its coverage is
`null` with the detail "coverage unknown: the cache predates the coverage
header; rebuild with `build --semantic-chunks` to report it". `search --hybrid`
likewise returns `semanticCoverage: null` with `semanticCoverageReason` when it
cannot count.

`doctor --probe-semantic [--ollama-url …] [--ollama-model …] [--timeout …]` is an
explicit opt-in: it sends one fixed short string to the loopback endpoint and
adds `capabilities.semanticRerank.probe` (`loads`, `code`, `error`, `dimension`,
`seconds`). A model that does not load, for example HTTP 500 `wrong number of
tensors`, shows Ollama's message (bounded, control characters removed) and moves
a `supported` or `stale` capability to `unavailable` (`model-load-failed`). Default
`doctor`, Pi `wiki_doctor` and the MCP tool never touch the network.

Embedding operations default to `embeddinggemma-2:270m` (or `features.semantic.model`).
Use `--ollama-model` to select another already-installed model for one call. Neither
search nor ordinary BM25 builds install models. A build for another model or prompt
profile migrates the cache without dropping the old one first, see
[Model migration](#model-and-profile-migration).

#### Semantic configuration (`features.semantic`)

Every CLI, Pi `wiki_search`, MCP search, build and evaluation path takes its
defaults from this object in the selected config (read only through
`scripts/config_contract.py`, like `autoRecall`); an explicit per-call option wins.
Reviewed `--configure` preserves the value but does not change it.

```json
{ "features": { "semantic": {
  "enabled": false, "model": "embeddinggemma-2:270m", "ollamaUrl": "http://127.0.0.1:11434",
  "promptProfile": "auto", "queryTimeout": 8, "batchSize": 16, "batchTimeout": 60, "refresh": false } } }
```

- `enabled` (default `false`): search is hybrid by default, without `--hybrid` or
  `hybrid: true`, when the cached model identity verifies (the installed model's digest
  equals the one the cache was built with). An explicit `--no-hybrid` /
  `hybrid: false` per call still forces BM25.
- `model`: the installed embedding model. `ollamaUrl`: a plain `http` URL for
  `localhost` or a loopback address (anything else is invalid, including an
  out-of-range or non-numeric port, which `doctor` reports as `ollamaUrl: URL has an
  invalid port`). Validation alone performs no lookup. At connection time every
  address returned for `localhost` must be loopback. The client connects directly
  to those numeric addresses, sharing the remaining connection budget across
  IPv4 and IPv6 attempts. A rejected resolution leaves search on BM25.
  Builds and probes bound the wait for name resolution; a stalled resolver
  occupies the one available helper until it exits. With an existing main-thread
  alarm (including auto-recall), resolution uses no helper and a native resolver
  can delay alarm delivery. Use a numeric loopback URL to avoid this lookup.
- `queryTimeout` (seconds, 0.1–30): query embedding and model-identity checks, for
  `search` (shared across identity lookup and query embedding) and as the build's `--timeout`. Native and MCP search cap this budget at 20 seconds. `batchSize` (1–128) and `batchTimeout`
  (1–600 s): build batching (`--batch-size`, `--batch-timeout`).
- `promptProfile`: `auto`, `none`, a built-in name or an explicit
  `{ "query": "…", "document": "…" }` (see below).
- `refresh` (default `false`): opt-in background refresh, only with `enabled`.
- Any invalid value disables semantic search (and refresh) with an error that names the
  key (`doctor --json` `semantic.error`, a `Semantic search:` line and stderr message
  in the human report, a Pi notification). It does not invalidate the rest of the
  config, wiki writes or BM25. `doctor --json` reports `semantic` (the settings,
  `valid`, `error`, `resolvedProfile`, `refreshActive`, and `cache`: the model the
  cache was built for, `matchesConfig` and `migrationPending`, read from a bounded
  cache prefix without any request).
- The default model changes only after a gold evaluation (issue #97 fix 14); see
  [Default model](#default-model).

#### Default model

The default is `embeddinggemma-2:270m` (with its `embeddinggemma` prompt profile),
chosen after a private gold evaluation of 30 agent-annotated intents (24 current ones
scored in semantic modes; EN and IT queries; not human-reviewed) for row A13 of
[#86](https://github.com/soulwaxx/obsidian-second-brain/issues/86) and fix 14 of
[#97](https://github.com/soulwaxx/obsidian-second-brain/issues/97). In the shipped
hybrid mode it beat `qwen3-embedding:4b` (raw) in English (MRR@10 0.910 vs 0.847,
hit@1 0.875 vs 0.750, equal recall@10 0.938) and was statistically
indistinguishable in Italian (MRR@10 0.580 vs 0.611, 95% bootstrap interval −0.125 to
+0.052; recall@10 0.792 vs 0.715), at about a tenth of the build time (3.4 vs 37.6
minutes for 335 pages), 0.22 vs 0.77 s per query and 131 vs 432 MB of cache
(Apple Silicon, Ollama). The limits: the gold set is agent-annotated, n=24 (one query
is about 4 points of hit@1), and only 7 current intents were held out.

- Only configs that do not set `features.semantic.model` change. To keep the previous
  model, set `"model": "qwen3-embedding:4b"`; its `auto` profile stays raw, so its
  cache namespace is unchanged.
- A cache built with another model is replaced only when the effective model changes,
  through the [model migration](#model-and-profile-migration): the old cache keeps
  serving while it still verifies, and a build (`build --semantic-chunks`) or the
  background refresh (`features.semantic.refresh`) switches it when complete.
  Search that cannot use the old cache (for example `--hybrid` with
  `features.semantic.enabled` off, or the old model no longer installed) answers from
  BM25 with `fallbackReason: model-unverified` or `cache-incompatible` until you run
  `ollama pull embeddinggemma-2:270m` and `build --semantic-chunks`.

`search` (CLI, Pi `wiki_search`, MCP) reports why an answer is BM25-only in
`fallbackReason`: `disabled` (semantic not enabled or invalid), `not-requested`
(explicit `hybrid: false`), `date-query` (ISO-date queries stay lexical),
`cache-missing`, `cache-incompatible` (no cached page is usable for this model,
profile or the installed digest), `model-unverified` (the model is not installed or
its digest differs), `invalid-endpoint` (the URL is not a loopback `http` URL; nothing was contacted), `endpoint-unavailable`, `timeout` or `semantic-error`. The key is
absent when hybrid was used. Ordinary CLI, Pi and MCP hybrid search use a
main-thread Unix alarm for the semantic budget, including cache parsing and both
Ollama requests. If an alarm is already active or the platform or thread cannot
install one, search keeps BM25 instead of replacing the alarm. Python may defer
signal handling during uninterruptible work such as JSON parsing. Lexical work
and response formatting are outside this budget, so the launcher's hard deadline
can still end a pathological request without a BM25 response. Auto-recall retains
its separate deadline and cache-size gate. Search reports `semanticCoverage`
whenever hybrid was attempted.

#### Prompt profiles

Some embedding models expect a task prefix. A profile is a `query` and a `document`
prefix; the document prefix is sent with each embedded unit (never stored in chunk
text) and the query prefix with each query. Both are part of the cache namespace:
raw text uses `current-strike-mask-raw-unit-pooled-v2`; older projection caches
must be rebuilt. Any prefix gets its own scheme (a digest of both), so a
changed profile re-embeds instead of mixing vector spaces. Built-in profiles
(checked against the model cards, 2026-12):

| Profile | Query prefix | Document prefix | Source |
| --- | --- | --- | --- |
| `none`, `granite` | none | none | granite-embedding cards: no prefix |
| `qwen3-instruct` | `Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery:` | none | Qwen3-Embedding card (`Instruct: {task}\nQuery:{query}`) and issue #97 |
| `embeddinggemma` | `task: search result \| query: ` | `title: none \| text: ` | EmbeddingGemma card, retrieval prompts |
| `nomic-v2` | `search_query: ` | `search_document: ` | nomic-embed-text-v2-moe card ("must include a task instruction prefix") |
| `arctic` | `query: ` | none | snowflake-arctic-embed-l/m-v2.0 `config_sentence_transformers.json` (Arctic v1 differs and is not covered) |

`auto` picks by model name: `qwen3-embedding` at 0.6B uses `qwen3-instruct`; other
`qwen3-embedding` sizes use `none`; names containing `embeddinggemma`,
`nomic-embed-text-v2`, `granite-embedding` or `snowflake-arctic-embed2` use their
profile; anything else is raw. **Decision for the default model:** `auto` resolves
`embeddinggemma-2:270m` to the `embeddinggemma` profile, whose prefixes helped it in the
A13 gold evaluation. `auto` leaves `qwen3-embedding:4b` raw. The #97 benchmark measured
no gain from the instruction at 4B (Hit@1 0.817 to 0.783, MRR 0.882 to 0.876; one query
is 1.7 points) but a clear one at 0.6B (Hit@1 0.617 to 0.783), and the A13 gold
evaluation confirmed raw 4B stays better than the instruction (hybrid EN MRR@10 0.847 vs
0.835). A profile change re-embeds the whole cache (about 41 minutes for the owner's
vault at 4B), so a 4B cache keeps its namespace; unmeasured sizes (8B) also stay raw. To
use the instruction with the 4B model, set `"promptProfile": "qwen3-instruct"`: the cache
is then rebuilt in the background-migration way and the old vectors keep serving until
it is complete. `nomic-v2` is applied by `auto` because its
card requires the prefix (the benchmark's small drop there, 0.817 to 0.783 Hit@1, is
within noise for 60 queries).

#### Background refresh

With `features.semantic.enabled` and `refresh` both `true`, a detached, low-priority
incremental `build --semantic-chunks` starts at session start and after a lifecycle
finalize, when the loopback Ollama and the model identity verify (default `false`).
Claude starts it from the hook (`SessionStart`, and a successful `Stop`) in the
background, so the hook returns immediately; Pi starts it from the extension without
awaiting it (session start, after a finalize, at most once per 30 s per vault). Both
call `scripts/semantic_refresh.py start`, which only spawns the worker in its own
session. The worker (`run`) takes a per-vault lock (`.vault-meta/retrieval/semantic-refresh.lock`,
so only one runs per vault), checks that the cache is not already current (identity
and coverage headers, no vector parsing), builds, and logs one JSON line per event to
`.vault-meta/retrieval/semantic-refresh.log` (truncated above 256 KiB). It writes only
the derived cache, and only while the existing exclusion diagnostic reports
`.vault-meta/retrieval/` as Git-ignored; pages, navigation, log and Git are never
touched, and nothing is created when the directory does not exist yet. A cache that was
never built is built in full by the first refresh (minutes for a small model, tens of
minutes for 4B). Claude's `SubagentStop` never starts it (a subagent's end is not the
run's end). A cache that is already current for the configured model and profile
deletes a leftover `chunks.next.json`, so `doctor` stops reporting `migrationPending`.

Turning refresh off takes effect on a running worker: between embedding requests it
re-reads the config through `scripts/config_contract.py`, and when
`features.semantic.enabled` or `refresh` is no longer `true`, the config became
invalid, or the model or prompt profile changed, it sends no further request and stops
cleanly (log status `stopped`). A page being embedded is lost, but every page already
published stays in `chunks.next.json` (or `chunks.json` for a first build), and a later
run resumes from it.

A manual build, the worker and the exclusion purge publish one at a time, under a lock on
the retrieval directory (the one BM25 publication takes). Embedding runs outside it. A
writer whose cache file was replaced since it read it is refused (`concurrent
replacement`) instead of overwriting the newer one; rerun it. A writer waits at most 30 s
for the lock, then fails; the lock of a process that died is released by the system.

#### Model and profile migration

When the configured model or profile differs from what `chunks.json` was built for,
a build works in `chunks.next.json` (resumable across runs) and replaces `chunks.json`
in one atomic publish only when every eligible page is indexed. A page that cannot be
embedded keeps the migration open (the reason is in the build output and the refresh
log). Until the switch, the old cache keeps serving: a search with a configured model
(not one given per call) embeds the query with the cache's own model and prompt
profile, uses it only while that model's digest still verifies (otherwise BM25 only,
`fallbackReason: model-unverified`), and reports `semanticServing` (`model`,
`configuredModel`, `migrating`). At most one previous cache exists; the switch
consumes it, and going back to the served model deletes a half-finished migration (the
next build or refresh run that finds the cache current). A migration decides from the
cache's identity header and does not parse the old cache. Rebuild old semantic
caches that lack the current cache namespace; no vault content is migrated.
`build --json` reports `semantic.migration` (`null`, `in-progress`, `complete`).
Hybrid search sends only the query to the configured loopback endpoint and
uses existing document vectors. It ignores proxies, rejects redirects, and
keeps BM25 results when semantic retrieval is unavailable. Use `--no-hybrid`
for BM25-only retrieval without any model or network request.

## Configure the vault agent

The packaged specialist resolves the same vault from any caller cwd. Claude
Code supports `@agent-obsidian-second-brain:wiki-vault`. Pi users can optionally
install `@tintinweb/pi-subagents` and use the `wiki-vault` agent type, or install
nicobailon's `pi-subagents` and run
`/run obsidian-second-brain.wiki-vault "your task"`. omp exposes the same
specialist as the `wiki-vault` task agent. The runner is not required
for the skill or lifecycle. Neither specialist pins a model or effort.

### Claude Code

The plugin also starts the read-only MCP server from its own install root
(`node ${CLAUDE_PLUGIN_ROOT}/scripts/obsidian-second-brain.mjs mcp --tools read`),
so Claude lists `wiki_search`, `wiki_catalog`, `wiki_outline`, `wiki_read`, and `wiki_doctor`
(as `mcp__plugin_obsidian-second-brain_obsidian-wiki__*`) without configuration,
and the wiki skills and `wiki-vault` agent prefer them. It reads the same
config and vault [selection](#selected-config-and-repair) and
[Python choice](#which-python-runs) as the rest of the package, so no extra
setting is needed. Toggle the
server off in `/mcp` if you do not want it; the skills then use the CLI procedure
above. It adds no write tools: page changes still use Claude's file tools with
the lifecycle hooks.

On Claude Code **2.1.292+**, select **Vault agent effort** in the plugin's
`/config` settings, then invoke the explicit delegation entry point:

```text
/obsidian-second-brain:wiki-agent Summarize the selected wiki topic without edits
```

The saved `vault_agent_effort` preference accepts `inherit` (the default), `low`,
`medium`, `high`, `xhigh`, or `max`. Select `low` independently on each host to
request a smaller specialist reasoning budget without changing the parent or
other agents. Available levels depend on the selected model and account policy.
The manifest's option picker requires Claude Code 2.1.271+ to load the plugin;
scoped delegation requires 2.1.292+ for the native `Agent` effort parameter.

The entry point reads the preference in its Markdown body and asks the parent
to pass it as the packaged agent invocation's native `effort` parameter.
`inherit` omits the parameter. An unsaved preference also inherits, including
when the client leaves the exact `${user_config.vault_agent_effort}` placeholder
unexpanded. Other malformed values require correction in `/config`.
This is prompt-directed delegation, not dynamic effort frontmatter or a forced
package default. It preserves the packaged agent identity, instruction updates,
and plugin hooks without creating a local copy.

The entry point resolves the vault with the loaded package's read-only doctor,
passes the resolved vault/config to the specialist, and explicitly requests
`run_in_background: false` for reads and writes. Interactive Claude Code
2.1.321 still launched the specialist in the background during live validation;
the entry point then waits for its completion notification, and a write's
finalization completes at the parent session's Stop.
The specialist verifies the selection before reading or writing; config discovery
must honor a selected profile or `OBSIDIAN_AGENT_CONFIG` rather than opening the
default path by hand.
Pending work still defers while background tasks or session crons run; the hooks
do not infer abandonment or recover another writer. With no content or retrieval
obligation, that background-task check is read-only and does not block Stop.
After background tasks settle, a session's Stop also recovers captures made by
its own subagents (owner `claude:<session>:<agent>`). A Stop whose session owns
no pending work reports clean and leaves another writer's pending work unchanged.
Direct agent mentions do not receive this entry point's foreground instruction;
request foreground execution explicitly when using those routes.
Direct `@agent-obsidian-second-brain:wiki-vault` mentions and other wiki skills
bypass this entry point and do not apply its preference; ask explicitly for a
native per-invocation effort when using those routes. A resumed agent retains
its original effort, so start a fresh invocation after changing the preference.
Clients may cache plugin options for the session: after editing settings outside
`/config`, restart the session before expecting a new value. In live validation
with Claude Code 2.1.321, a `/config` change applied to the next entry-point
invocation in the same session.

`CLAUDE_CODE_EFFORT_LEVEL` overrides both agent frontmatter and per-invocation
effort and also affects the parent. It is not an agent-scoped configuration
method. While it is set, Claude Code 2.1.321+ removes the `Agent` tool's `effort`
parameter; the entry point then launches without `effort` and reports that the
environment variable controls effort instead of the saved preference. Policy caps and model limitations can change the applied level; do not
change global settings or copy an agent to work around them. Older clients or
an unavailable effort parameter must produce an explicit limitation instead of
silently substituting session-wide settings.

Requested effort is not proof of effective effort. Inspect the harness's task
information, debug records, or captured request settings where available; report
unknown when diagnostics do not expose it. Static package checks and a scripted
local-provider contract do not prove a real model follows the delegation skill
or that a paid provider accepts the requested level. Subscription-backed checks
remain tracked in [issue #1](https://github.com/soulwaxx/obsidian-second-brain/issues/1).

In a disposable macOS arm64 profile on 2026-12-21, Claude Code 2.1.322
with a scripted loopback provider dispatched the packaged child at low and
inherited high effort, respected the environment override, finalized a
foreground specialist write and selected the configured vault over a decoy
default. The plugin also listed four MCP read tools and routed doctor. This
tests the client and hooks, not real-model delegation or effective provider
effort. See `npm run test:claude-runtime` in the source checkout.

### Pi

Pi 1.11.0 (the CI pin) treats a leading `@` and Unicode spaces literally
when writing. Use an absolute path, an ordinary relative path, `~/`, or a
`file://` URL; do not prepend `@` to mark a file-tool argument. Reads and edits
prefer an existing literal entry before trying alternate spellings. The extension
uses the host SDK version to select this behavior before checking the destination
and recording writes. Pi 1.10 retains its earlier path normalization.

Both Pi runners read the package's `pi.subagents.agents` directory, so it holds
one definition per runner with the same instructions:

| File | Runner | Registered as |
| --- | --- | --- |
| `agents/pi/wiki-vault.md` | `@tintinweb/pi-subagents` | `wiki-vault` |
| `agents/pi/nicobailon/wiki-vault.md` | nicobailon `pi-subagents` | `obsidian-second-brain.wiki-vault` |

Each runner loads only its own file: tintinweb does not scan subdirectories,
and nicobailon skips the tintinweb file because it has no `name:`. Both
specialists get the package `wiki` skill as an available skill and read it before
vault work.

#### @tintinweb/pi-subagents

The definition limits built-in tools to `read`, `grep`, `find`, `bash`, `edit`,
and `write`, and its `ext:obsidian-second-brain` entry limits extension tools to
this package's `wiki_search`, `wiki_catalog`, `wiki_outline`, `wiki_read`, and `wiki_doctor`.
With either runner the parent can also [hand a requested save to the
specialist](pi-tools.md#hand-a-save-to-the-vault-specialist) without retyping it.
Tools from other extensions, such as codemode, MCP, todo, or question tools,
are not exposed to the specialist. Other extensions still load, so provider
extensions remain available for model resolution. Package agents must not be
disabled: `packageAgents` in `~/.pi/agent/subagents.json` must be `true`,
absent, or a list that includes `obsidian-second-brain`.

The runner has no per-agent settings override. To choose a model or thinking level:

- For one run, ask the parent to pass the `Agent` tool's `model` or `thinking`
  parameter. The packaged definition sets neither, so the call value applies.
- To keep a choice, open `/agents`, select `wiki-vault`, and choose **Eject**
  for personal scope, or create `~/.pi/agent/agents/wiki-vault.md`. Then
  add `model:` or `thinking:` to that copy's frontmatter. The copy replaces the
  packaged definition and does not receive later package updates to its
  instructions or tools. After upgrading this package, compare the copy with
  `agents/pi/wiki-vault.md` or eject it again. Delete the copy to restore the
  packaged definition.

#### nicobailon pi-subagents

Merge an override into user settings without replacing existing fields:

```json
{
  "subagents": {
    "agentOverrides": {
      "obsidian-second-brain.wiki-vault": {
        "thinking": "low"
      }
    }
  }
}
```

Use the exact canonical key `obsidian-second-brain.wiki-vault`. The native
`pi-subagents` override affects the specialist, not the parent; it keeps the
packaged instructions and does not require a model override. Remove `thinking`
to restore inheritance. Pi's documented levels are `off`, `minimal`, `low`,
`medium`, `high`, `xhigh`, and `max`; support depends on the model/provider.
Per-run selections and project settings can override a user preference, so
inspect the child session's recorded `thinking_level_change` rather than relying
on the runner summary or the model's self-report. An omitted summary value does
not prove thinking is off. No package-owned Pi reasoning setting is added.

### omp

omp loads the package's Pi extension and skills from the `pi` manifest and task
agents from the package's top-level `agents/` directory, so it uses the
Claude Code `agents/wiki-vault.md` file, not `agents/pi/`. Install the package
with `omp plugin install @soulwaxx/obsidian-second-brain`, or link an
existing Pi copy with `omp plugin link <pi-agent-dir>/npm/node_modules/@soulwaxx/obsidian-second-brain`.
A linked copy follows Pi updates (`pi update --extensions`). omp does not expand
`${CLAUDE_PLUGIN_ROOT}` in agent bodies; the specialist reads `skill://wiki`
there instead. The agent's `tools` allowlist also names the Claude-only plugin MCP
wildcard; omp drops tool names outside its own registry without failing (checked
in omp's source, not live), and `tests/test_agents.py` pins that this is the only
non-built-in entry. Choose its model or thinking level with omp's
`task.agentModelOverrides.wiki-vault`. Live validation with omp 18.18.6 covered
a read-only doctor run from an unrelated cwd; omp writes through the Pi
lifecycle extension remain unverified.

Keep one wiki writer; multiple read-only agents can consult the vault concurrently.

## Check a problem

| Symptom | Check |
| --- | --- |
| `saved-python-unusable`, "Saved Python … wiki writes are refused" | The saved interpreter was removed or lost PyYAML; see [Which Python runs](#which-python-runs). |
| "Python environment problem" | The interpreter that ran cannot import `yaml`; the page was not judged. Save one that can with `setup --configure`, or set `PYTHON`. |
| Missing/ambiguous vault | Inspect the selected config and invocation override; do not create a wiki in caller cwd. |
| Configuration apply refuses plugin readiness | `obsidian-git` mode: install/enable the supported Obsidian Git version, then preview again. Scaffold creation can precede this. |
| `sync-owner-required`, `filesystem-probe-failed`, `state-layout-*` | `sync.owner` setup and agreement problems; see [Choosing a sync owner](#choosing-a-sync-owner). |
| Existing index/log conflict | Preserve the reported file; review ownership/content before any migration. |
| Invalid integration config | Use the exact, approved selected-config repair (removed 3.x keys: only the reviewed setup the error names); unrelated repository work remains independent. |
| Pending batch does not finalize | Repair/remove its invalid changed pages and retry; do not edit the log/index directly. |
| Exclusion diagnostic | `obsidian-git` mode: check effective ignores and already-tracked state; review fixes before applying. |
| Search misses a recent page | Ensure its batch finalized; explicitly rebuild if needed, or use generated navigation. |
| No automatic backup/push | `obsidian-git` mode: check the running app, paused automation, credentials, and plugin status; configuration alone is not proof of sync. For `external`, check the sync tool itself. |

Package verification commands are in the [README](../README.md#verify-the-package).
Other optional Obsidian plugins and appearance choices remain owner-controlled;
see the [plugin guide](../skills/wiki/references/plugins.md) and
[visual guide](../skills/wiki/references/css-snippets.md).

Bootstrap preview and apply do not adopt existing indexes or pending reviewed mutations.
Use standalone sync for exact generated indexes, or the reviewed `index-adopt`
command for other eligible indexes; bootstrap retains its existing collision checks.

### Recover generated-index ownership on a second device

The index ownership journal is local to each device (Git metadata in a vault
repository, otherwise `.vault-meta`; the vault's state folder for `external` and
`none`); it is not a cache to discard casually.
For example, Obsidian Sync can copy the wiki to a second device without this
journal. Sync automatically adopts a marked index only when its bytes are
identical to the index it would generate. If the bytes differ, it refuses to
replace them. Preserve and inspect the file first: it may contain human edits.

On case-insensitive filesystems, `sync.py --dir` records the directory spelling
on disk. Normal sync can correct a single older alias in the local journal only
when it resolves to the same file and the bytes still match the recorded hash.
It preserves the original preimage hash. Conflicting keys require manual review;
do not delete the journal to work around a refusal. If an open editor changes
the previous inode during publication, sync can report a hidden
`.index.md.<id>.recovery` file next to the newly linked index. Preserve both
files and reconcile the reported edit before retrying. This check is not an
editor lock: avoid concurrent edits to generated files.

For a marked index that you have decided to entrust to the generator, preview:

```sh
obsidian-second-brain index-adopt wiki/index.md --vault "$V"
obsidian-second-brain index-adopt wiki/index.md --vault "$V" --apply --confirm <planHash>
```

Use the exact reported path for a nested index. The preview prints the entire
current content, its hash and plan hash; `--json` also returns these. The plan
binds the selected config, vault, path, file identity and bytes. Apply checks
them again under the ownership lock and publishes only an ownership record:
it never writes the index. A changed target/config or an existing ownership
entry is refused, including a replay. Preview again after resolving conflicts;
never delete ownership records or approve content you intend to preserve. A
later sync can replace the adopted index with generated content. Unmarked,
non-index, symlinked, hard-linked and ambiguous paths cannot be adopted. This
command is CLI-only, not an MCP or Pi tool.
