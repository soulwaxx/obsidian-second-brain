# obsidian-second-brain

Maintain an [Open Knowledge Format (OKF) v0.3](https://github.com/open-knowledge-format/open-knowledge-format/blob/dfef2d1572aba0f9a1b7d305f6cf02836b62cce1/SPEC.md) wiki in an
Obsidian vault from Claude Code or Pi, without moving the agent out of its
current repository. The package supplies a [wiki skill](skills/wiki/SKILL.md), destination-based file
protection, lifecycle maintenance, and local retrieval tools.

**The package never commits, pulls, pushes, or syncs.** Who does is the vault's
`sync.owner`: `obsidian-git` (the default; Obsidian Git owns commits, pulls, and
pushes, so install and enable it), `external` (another tool, such as Google Drive
for desktop, syncs the vault files), or `none` (local disk only). See
[Sync modes](#sync-modes). Markdown, local retrieval, and page maintenance remain
usable while Obsidian is closed; with `obsidian-git`, automatic sync requires the
running app and plugin.

The vault remains yours. Setup previews proposed changes before confirmation,
preserves existing notes and unrelated settings, and refuses conflicts.

## Requirements

Supported platforms: macOS and Linux.

- Claude Code or Pi; Python 3.12 or newer with PyYAML; markdown-it-py for maintenance and evidence reports, outlines, and section-selected reads.
  `setup --configure` saves the interpreter's path, so a project's virtual
  environment does not change which Python runs
  ([which Python runs](docs/setup.md#which-python-runs)).
- Node.js 22.19 or newer. Earlier 22.x releases are not supported: Pi requires
  22.19, and before 22.18 Node.js cannot load TypeScript files without a flag.
  Pi Roam has its own, higher requirement: Pi Roam 1.12.0 declares Node.js
  26.15.1 or newer.
- For `sync.owner: "obsidian-git"` (the default): Obsidian with the
  owner-installed Obsidian Git plugin for version control. Setup validates its
  installed manifest and enabled-plugin list before applying the configuration
  profile; it does not download plugin binaries. `external` and `none` need
  neither; Obsidian is optional there.
- Git for package installation and, in `obsidian-git` mode, the vault repository.
  Repository creation, remote selection, identity, and authentication remain
  owner-controlled.
- A repository checkout or installed package directory when the
  `obsidian-second-brain` bin is not on the shell path. Installing the agent
  package does not necessarily add that bin to the path.

Ensure `python3 --version` reports Python 3.12 or newer. Install the Python runtime dependencies from the active package checkout (or unpacked package):

```sh
python3 -m venv "$HOME/.venvs/obsidian-second-brain"
. "$HOME/.venvs/obsidian-second-brain/bin/activate"
python3 -m pip install -r requirements.txt
```

`markdown-it-py` is used by `maintenance`, `evidence-report`, `evidence`, `outline`, and section-selected
`read` commands. Doctor, search, and explicit-span reads do not require it. If a
parser-dependent command cannot import it, the CLI prints an installation
instruction instead of silently using incomplete Markdown scanning.

On Linux, install your distribution's `python3-venv` package if necessary. Keep
the environment active when running Python commands.

## Install the agent package

For Pi, install the published npm release:

```sh
pi install npm:@soulwaxx/obsidian-second-brain
```

To track unreleased source instead, use
`pi install git:github.com/soulwaxx/obsidian-second-brain`.

For [Pi Roam](docs/roam.md), which does not load Pi packages:

```sh
pi-roam plugin install npm:@soulwaxx/obsidian-second-brain
```

For Claude Code:

```sh
claude plugin marketplace add soulwaxx/obsidian-second-brain
claude plugin install obsidian-second-brain@obsidian-second-brain --scope user
```

The GitHub marketplace is a catalog; Claude fetches the plugin from the same
versioned npm artifact as Pi. The catalog deliberately does not pin a plugin
version. Claude Code and npm must support npm plugin sources.
Existing Git-backed installations retain the same plugin identity. Refresh the
catalog and update the plugin once to migrate:

```sh
claude plugin marketplace update obsidian-second-brain
claude plugin update obsidian-second-brain@obsidian-second-brain --scope user
```

Restart Claude Code after updating. For unpublished local development, load the
checkout with `claude --plugin-dir /absolute/path/to/obsidian-second-brain`;
adding its marketplace still selects the published npm plugin.

Setup runs through the package CLI's `setup` command. The examples use the
`obsidian-second-brain` bin. If it is not on `PATH`, run the same arguments as
`node "$PLUGIN_DIR/scripts/obsidian-second-brain.mjs" setup …`, where
`PLUGIN_DIR` is a checkout or the installed package directory; agents locate
the active package with the
[package-relative launcher procedure](skills/wiki/references/focused-workflows.md#run-the-package-cli).
Later examples also use a checkout:

```sh
git clone https://github.com/soulwaxx/obsidian-second-brain.git
cd obsidian-second-brain
PLUGIN_DIR="$(pwd -P)"
VAULT="$HOME/Notes/MyVault" # Replace with the selected absolute vault path.
```

## Scaffold, then configure

First preview the minimal wiki scaffold:

```sh
obsidian-second-brain setup --vault "$VAULT"
```

Review the plan, then use its exact hash:

```sh
obsidian-second-brain setup --vault "$VAULT" --apply --confirm 'PASTE_SCAFFOLD_HASH_HERE'
```

This creates missing `.obsidian/`, `wiki/quickstart.md`, and generated navigation.
It preserves existing notes, logs, and settings. Scaffolding can precede plugin
installation; it does not yet create or migrate the agent integration config.
The steps below are for the default `obsidian-git` owner; for a vault synced by
another tool or kept local, pass `--sync-owner external` or `none` (see
[Sync modes](#sync-modes)).

Open the directory as an Obsidian vault, deliberately create/use its Git
repository, and install/enable Obsidian Git. Review
[Git setup](skills/wiki/references/git-setup.md) before the first backup. Then
preview the supported configuration profile. A new config needs an explicit
owner (`sync-owner-required` otherwise); `obsidian-git` is the default and adds no
`sync` key:

```sh
obsidian-second-brain setup --vault "$VAULT" --configure --sync-owner obsidian-git
```

Review the selected configuration/plugin differences and ignore additions,
then confirm this separate plan:

```sh
obsidian-second-brain setup --vault "$VAULT" --configure --sync-owner obsidian-git --apply --confirm 'PASTE_CONFIGURE_HASH_HERE'
```

The reviewed configuration selects the vault and adds derived-state exclusions.
It proposes defaults only when the Obsidian Git profile is missing; existing
profiles, including schedules and push policy, are left unchanged. Private
settings and preimages are bound to the plan hash but not printed. An existing
config keeps its stored owner when `--sync-owner` is omitted.

**Upgrading from 3.x:** [finish pending work first](docs/setup.md#selected-config-and-repair).
The new package rejects `features.autoCommit` and `features.toc` by name, and
the error prints the `setup --configure` command that previews their removal
from the selected integration config. Review it, then apply it with
`--apply --confirm <planHash>`. All unrelated fields, including any active `pi`
settings, are preserved. In `obsidian-git` mode Obsidian Git remains the sole
version-control owner.

The default config is `~/.config/obsidian-second-brain/properties.json`.
`OBSIDIAN_AGENT_CONFIG` selects another file; `OBSIDIAN_VAULT_PATH` selects a
vault for other invocations. Setup always uses its explicit `--vault`, selects
the config only through `OBSIDIAN_AGENT_CONFIG` or a profile (below), and never
silently retargets a config pointing to a different vault. Re-preview when
inspected files change. Add `--json` for machine-readable plans; each result
also reports the readiness stage and next safe step without running it.

For more than one vault, name each config as a profile: `profiles/<name>.json`
beside the default, created with `setup --profile <name> ... --configure` and
selected with `--profile <name>` or `OBSIDIAN_AGENT_PROFILE`. Contradictory or
unusable selections are refused, never replaced by the default. See
[Named vault profiles](docs/setup.md#named-vault-profiles). See
[the setup guide](docs/setup.md) for migration and prerequisite diagnostics.

## Sync modes

`sync.owner` in the integration config says who syncs the vault. The package never
syncs in any mode; the value only decides where its own state lives and which checks
run.

| `sync.owner` | Vault synced by | Package state | Git and Obsidian checks |
| --- | --- | --- | --- |
| `obsidian-git` (default when absent) | Obsidian Git | `<vault>/.vault-meta/` | Git-ignore and plugin checks apply |
| `external` | Another tool, such as Google Drive for desktop | `${XDG_STATE_HOME:-~/.local/state}/obsidian-second-brain/vaults/<id>/`, outside the vault | None; Obsidian optional |
| `none` | Nothing (local disk only) | Same as `external` | None; Obsidian optional |

For `external` and `none`, setup runs a filesystem probe in the vault first,
records a state marker, and never writes `.vault-meta`, `.gitignore` or
`.obsidian`. `doctor` adds a `sync` section and advisories (orphaned state,
Drive conflict copies, online-only pages). You can switch between all three;
[going back to `obsidian-git`](docs/setup.md#switching-back-to-obsidian-git) needs
a Git worktree outside a cloud-synced folder. Use one config per vault, selected
with a [profile](docs/setup.md#named-vault-profiles) or
`OBSIDIAN_AGENT_CONFIG`. The walkthrough, recovery and limitations are in
[Choosing a sync owner](docs/setup.md#choosing-a-sync-owner).

| Environment | Status |
| --- | --- |
| `obsidian-git` on macOS or Linux | fixture-tested in CI (the plugin itself is not run) |
| `external` or `none` on a local macOS or Linux filesystem | fixture-tested in CI |
| `external` with Google Drive for desktop on macOS | probe-verified (not CI-tested) |
| `external` with other sync tools or filesystems | unverified; run `doctor --probe-filesystem DIR` first |

"Probe-verified" means the filesystem probe passes on a macOS Drive for desktop
folder (a File Provider folder on the APFS system volume); no CI job runs there.
Use one writing machine for a Drive vault. The package has no backup feature:
recover a bad write with Drive's version history.

## Work from any folder

Start the agent in the repository or folder where the main task belongs.
Use `/obsidian-second-brain:wiki` in Claude Code or `/skill:wiki` in Pi as the
general entry point. Focused intents are available as
`/obsidian-second-brain:wiki-query`, `/obsidian-second-brain:wiki-save`,
`/obsidian-second-brain:wiki-ingest`, `/obsidian-second-brain:wiki-research`,
and `/obsidian-second-brain:wiki-health` in Claude Code, or `/skill:wiki-query`,
`/skill:wiki-save`, `/skill:wiki-ingest`, `/skill:wiki-research`, and
`/skill:wiki-health` in Pi. Pi can [list fewer of them for the
model](docs/pi-tools.md#choose-which-skills-pi-lists) and keep every command.
Query and health are read-only; save only files an
explicitly selected conversation insight; ingest/research do not imply raw
source capture or automatic filing. Every intent follows the shared wiki
write rules. The skill resolves the configured vault and uses absolute runtime
paths when necessary. Ordinary relative coding paths keep their
current-directory meaning. Larger coordinated wiki edits may optionally use the
reviewed recoverable batch CLI; small edits retain the normal lifecycle. An
explicitly selected local UTF-8 text source may also be preserved through a
separate reviewed, immutable capture into `.raw/agent-captures/`; selected
sources can optionally use reviewed byte observations and page reconciliation
baselines without archiving source content. Neither is mandatory, and capture
does not provide web/media extraction or authorize wiki filing. See the
[focused workflow reference](skills/wiki/references/focused-workflows.md) and
[baseline contract](docs/source-baselines.md) for approval and recovery details.

The six portable skills (`wiki`, `wiki-query`, `wiki-save`, `wiki-ingest`,
`wiki-research`, `wiki-health`) are client-neutral and choose tools by client
type; the shared mapping is
[tool surface by client](skills/wiki/references/tool-surface.md). Claude Code,
Pi, and omp read with the `wiki_*` tools (native in Pi, MCP in Claude, otherwise
the package-relative CLI) and write with their hook-guarded file tools. Agents
without those hooks (Codex CLI, Copilot, Cursor, OpenCode, other MCP clients)
read with the MCP `wiki_*` tools and write only through the MCP batch tools
(`wiki_batch_inspect`, your approval of its summary, then `wiki_batch_apply`),
never with their own file or shell tools. Operations that need the package
scripts (setup, index builds, capture, lint, evidence reports, migration) are
not available to those agents; run them from Claude, Pi, or the CLI. The skills
are also valid as plain copies of those six folders: their links stay inside the
copied set, and they never assume a package path, plugin variable, or `PATH`
bin.

Startup supplies a small vault locator rather than injecting the entire
personal index into unrelated work. Automatic recall that adds a few relevant
wiki excerpts before each prompt is available for Claude Code and Pi/omp but is
off by default; see [Automatic recall](docs/setup.md#automatic-recall-opt-in). The skill searches and reads relevant
pages when a task needs them. An approved ingest or research pass may update
relevant canonical pages; ordinary questions remain read-only unless filing
was requested. Keep one wiki writer at a time.

File-tool guards apply to selected-vault destinations regardless of agent cwd.
They protect generated `index.md` and lifecycle-owned `log.md` at every wiki
depth, curated sources, settings, and unsafe paths. Shell writes are not
sandboxed; follow the skill's explicit guard/validation workflow if the file
tool lifecycle is unavailable.

Agent writes under `wiki/` (pages and evidence-ledger JSON) are refused before
they happen when the added text contains a likely secret: private key blocks,
well-known token formats (`sk-`, `sk-ant-`, `ghp_`/`gho_`/`ghu_`/`ghs_`/`ghr_`,
`github_pat_`, `xox*`, `AKIA`/`ASIA`, `AIza`, `glpat-`, `npm_`, Stripe live keys),
JWTs, credentials in URLs, and `api_key`/`secret`/`password`/`token`-style
assignments with a non-placeholder value (placeholders such as `<your-key>`,
`${VAR}`, or `your-api-key` pass). The check runs in the file-tool guard (Claude
`PreToolUse`, Pi `tool_call`) and in the reviewed batch inspect/apply/recover
path, so every client that uses them inherits it. It reports file, line, and
pattern type, never the value, and never redacts. A page that documents token
formats can opt out with `secretScan: allow` in its frontmatter; there is no
global switch. An edit reads the opt-out from the page already on disk, so add it
in a separate, earlier edit (an accepted limitation of the per-page design). Only
findings new relative to the page's current text are refused: edits are applied to
the current text first, so replacing a placeholder with a real value is refused,
while a legacy page that already contains a match can still be edited or
re-baselined. Source captures under `.raw/agent-captures/` are verbatim, so
`capture-inspect` and batch inspect only return a `warnings` entry. Existing
untouched pages are never blocked. Pattern matching misses unknown formats and
shell writes are unguarded; it is not a substitute for keeping secrets out of
prompts and notes.

The lifecycle validates changed pages and finalizes writing batches with
navigation, logging, and one optional BM25 refresh per validated changed batch.
A failed refresh leaves a durable retrieval-only retry; content/navigation/log
publication and search freshness are reported separately. A permitted writer
finalization or explicit BM25 build can settle it without duplicating the log.
With `features.retrievalRefresh: false`, no automatic build occurs. Pages a shell
command changes during an agent run (one that used `bash`) are detected at its end by
comparing source hashes with a snapshot taken before its first `bash` command, then
finalized (navigation, log, index) and secret-scanned; a bash command that writes
under `wiki/` gets a non-blocking warning pointing to `write`/`edit`. Edits made
between sessions (Obsidian, Git sync, a cloud drive) are not logged: session start rebuilds a missing
or stale BM25 index (derived cache only; in `obsidian-git` mode only when Git ignores it), and navigation
catches up at the next finalize. With `features.autoRecall` on but not ready, session
start says why once. With the opt-in `features.autoRecall.hybrid`, recall also reorders
its BM25 candidates with the semantic cache inside the same deadline. See [docs/setup.md](docs/setup.md#local-retrieval).
Failed changed pages are retained for repair; an unrelated historical defect is not a vault-wide veto.
Unrelated startup/read-only shutdown does not regenerate navigation, the log or pages. Whatever
syncs the vault (Obsidian Git by default) does so independently. The integration never commits,
pulls, or pushes.

## Query and diagnose

An explicit offline `obsidian-second-brain review scan --vault "$VAULT" --json` suggests passage pairs for human review; suggestions are not factual findings and never authorize edits. See [review](docs/review.md). `review ideas scan` lists pages that may be worth combining, and `review ideas check` mechanically checks a proposal that you or an agent wrote; it does not judge the conclusion. See [ideas and syntheses](docs/review-ideas.md).

The `evidence identity|impact|trace|explain|neighbors|premises` reports (CLI, or the opt-in MCP tool `wiki_report`) inspect explicit page IDs, dependencies and ledger claims without editing the vault. For example, `obsidian-second-brain evidence identity --page wiki/example.md --vault "$VAULT" --json`, `evidence impact --page-id example --vault "$VAULT" --json`, `evidence trace --claim claim-example --vault "$VAULT" --json`, and `evidence explain --page wiki/example.md --vault "$VAULT" --json`. These bounded reports describe recorded relationships, not factual truth; malformed metadata or changing inputs refuse the report. See [page identity](docs/page-identity.md), [dependencies](docs/evidence-dependencies.md), [impact](docs/evidence-impact.md), [trace](docs/evidence-trace.md), and [explain](docs/evidence-explain.md).

`evidence neighbors --page wiki/example.md` lists nearby pages over links, dependencies, supersession and shared evidence; proximity is not support. `evidence premises` lists pages whose declared dependencies changed, went missing or were retired, so that someone can review them; it edits nothing and does not judge their conclusions. See [neighbors](docs/evidence-neighbors.md) and [premises](docs/evidence-premises.md).

`obsidian-second-brain changes create --name before-review --vault "$VAULT" --json` records content hashes of the wiki pages, and `changes since --name before-review` later lists added, modified, deleted and moved pages, however they were edited. Creating and deleting checkpoints is CLI-only; the opt-in MCP tool `wiki_report` can show the changes. It needs no Git repository and stores no page text. See [checkpoints and changes](docs/changes.md).

`obsidian-second-brain export` copies selected pages into a new directory outside the vault. It shows a preview with dependency and retrieval-policy warnings first, and writes only the plan you confirm. See [export selected pages](docs/export.md).

`capture-inspect` says whether a selected source is new, already captured, or changed since the last capture. `--adapter eml|chat|structured` stores a selected email, chat JSON or CSV/JSON file as bounded plain text. See [source capture and adapters](docs/source-adapters.md).

`source-review` shows the next step when you compare a wiki page with a local source file, and prints its inspect command. It applies nothing; each step keeps its own approval. See [guided source review](docs/source-review.md).

To keep a page out of retrieval, add `x-osb-retrieval: no-recall`, `no-search` or `withdrawn` to its frontmatter. This controls what the package returns; it is not access control and does not erase anything. See [retrieval policy](docs/retrieval-policy.md).

For a read-only advisory structural report, run `obsidian-second-brain maintenance --vault "$VAULT" --json` through the CLI, or use the opt-in MCP tool `wiki_report` (`--tools read,reports`). Review findings rather than treating them as automatic edits. Prefer consolidating current knowledge in canonical pages over appending unbounded dated updates. Explicit, reviewed opt-in frontmatter corrections are part of the existing `okf-upgrade` workflow, never automatic. See [maintenance](docs/maintenance.md) and [frontmatter corrections](docs/maintenance-autofix.md).

When search misses or has no index, `wiki_catalog` lists visible page paths directly from disk, independently of generated indexes. Narrow by directory prefix and follow its snapshot-bound continuation; a scan-limit error is not proof of absence. The CLI equivalent is `catalog --vault <absolute-vault-root> --json`. See [the catalog contract](docs/pi-tools.md).

Pi also registers five direct, read-only `wiki_search`, `wiki_catalog`, `wiki_outline`,
`wiki_read`, and `wiki_doctor` tools. They invoke the currently installed
package's Python retrieval/read operations and do not inject wiki content into
prompts unless the opt-in automatic recall setting is enabled; see
[the Pi tool contract](docs/pi-tools.md). Any MCP-capable agent can
use the same five read-only tools through `obsidian-second-brain mcp`, a stdio
server with no extra dependency; see [the MCP server guide](docs/mcp.md). The
Claude Code plugin declares that server itself (read-only profile, launched from
the plugin's own root with no `npx` or `PATH` lookup), so Claude lists the five
tools with no extra setup; Pi and omp keep their native tools. For agents
without lifecycle hooks, `obsidian-second-brain mcp --tools all` adds
`wiki_recall` and four reviewed write tools, `wiki_batch_inspect`, `wiki_batch_apply`,
`wiki_batch_recover`, and `wiki_batch_rollback`. The write tools wrap the existing plan-hash batch flow: the agent
shows you the inspect summary, you approve, and only then does apply publish
the pages (never `index.md` or `log.md`, never a Git write). Interrupted
applies are recovered with the plan hash. See
[the MCP guide](docs/mcp.md#reviewed-batch-writes---tools-all), and
[what each client can do](docs/capabilities.md) for every tool and CLI-only command.

When the `obsidian-second-brain` bin is on `PATH`, use the package-owned CLI
for read-only structured search and doctor commands from any folder:

```sh
obsidian-second-brain search "query terms" --json
obsidian-second-brain doctor --json          # add --quick to skip the checks that read every page
obsidian-second-brain evidence-report --json
obsidian-second-brain source-check --root-id research-notes --source-root "/absolute/path/to/selected sources" --json
obsidian-second-brain source-record --locator https://example.test/report --source /absolute/path/to/report.pdf
obsidian-second-brain okf-upgrade --vault "/absolute/path/to/vault" --to 0.3 --json
```

Search can narrow results before ranking limits, for example `obsidian-second-brain search "launch" --filter-path wiki/projects --filter-status stable --filter-date-from 2026-01-01 --json`. The equivalent Pi/MCP `wiki_search` input is `filters: {path: "wiki/projects", status: "stable", date_from: "2026-01-01"}`. Filters combine with AND; date bounds apply inclusively to frontmatter `last_updated`. Invalid or unverifiable filters never silently fall back to unfiltered search. See [the filter contract](docs/pi-tools.md).

For semantic results, the CLI's optional [`search --answer-window`](docs/retrieval-evaluation.md#opt-in-answer-windows-26)
can show a later passage within the same chunk. It neither enables semantic
search nor changes ranking. The prefix remains the default.

`source-record` prints a valid source record (its ID is derived from the locator
and content hash; see [source record identity](docs/source-baselines.md#source-record-identity)).
`okf-upgrade` is the reviewed way to move a vault to OKF 0.3: that command is a
read-only readiness report, and `--plan`, `--apply --confirm <planHash>` and
`--recover --confirm <planHash>` follow the usual preview, confirm and recover
flow through the batch engine. It is CLI-only (no MCP or Pi tool) and never runs
implicitly; see [the upgrade guide](docs/setup.md#upgrade-a-vault-to-okf-v03-okf-upgrade).

Pi and Claude plugin installation does not necessarily put that npm bin on
shell `PATH`. If `command -v obsidian-second-brain` fails, do not install a
second copy: invoke the active package's Node launcher using its package-relative
path. The [shared workflow reference](skills/wiki/references/focused-workflows.md#run-the-package-cli)
shows how to derive an absolute package root from Claude's loaded skill base
directory or Pi's loaded skill location; this works from any caller cwd and selects the
version already loaded by that client. A bin on `PATH` is a manual convenience
and may be a different installed version than the loaded plugin or extension;
agents always use the package-relative launcher.

Search uses the selected vault and does not rebuild the index; doctor reports
configuration, dependencies, vault, cache-exclusion, lifecycle, and retrieval
status without repairing them. It also reports which shipped capabilities are
ready, the first unmet setup stage, and up to three safe next-step suggestions
that it never runs; see [readiness and next steps](docs/setup.md#readiness-and-next-steps). `evidence-report` is also read-only; optional
source/claim records are not migrated or required, and its structural,
freshness, and relationship output does not establish factual truth or source
verification. `source-check` is a separate, explicitly selected, read-only
comparison of recorded local sources; it reports review signals, not truth or
reconciliation. See the [source-check contract](docs/source-drift.md). Citation
scanning follows markdown-it-py's CommonMark parsing; it does not enable
Obsidian-specific Markdown extensions. Use the wiki's generated
index hierarchy when search is unavailable or has no useful result. Focused workflow limits and
selected-conversation save rules are documented in
[the shared workflow reference](skills/wiki/references/focused-workflows.md).

For an explicitly requested Obsidian compatibility audit, run the separate
read-only `scripts/obsidian_compat.py` report. It keeps OKF resolution unchanged
and labels filesystem results separately from native resolver evidence. See
[Obsidian link compatibility](docs/link-compatibility.md). Diagnostics and normal
finalization do not rewrite old history.

## Connect other agents

Claude Code and Pi load the package directly. Other MCP-capable agents are wired
with the reviewed `connect` command: it previews the exact changes and a plan hash,
applies only a confirmed plan (`--apply --confirm <planHash>`), and undoes them
(`--remove`). Per agent it merges one `obsidian-wiki` MCP entry that runs the
installed package by absolute path with the node and Python interpreters pinned (no `npx`, no
network call at agent start), upserts a marked rules block, and copies the six
portable skills, recording everything in a manifest next to the selected config.
It writes user-level files only, never into the vault or a project repository, and
`doctor` reports connected, stale (after an upgrade or move), absent and
manual-only agents, advises when a newer package is installed elsewhere, and reports `skillsShadowed` when a copy in `~/.agents/skills` (for example from `connect codex`) is the one Pi loads instead of the package's skills, without repairing anything. The skills decide the client class from the hook session locator, so such a copy keeps Pi writable once a vault is configured; before first-time setup in Pi, remove the copies. See [the agent guide](docs/agents.md).

| Agent | Mechanism | Status |
| --- | --- | --- |
| Claude Code | Plugin: hooks, skills, read-only MCP server | live-validated |
| Pi | Package: extension, hooks, skills | live-validated |
| Pi Roam | [Plugin](docs/roam.md): hooks, skills and native read tools; install it with `pi-roam plugin install npm:@soulwaxx/obsidian-second-brain` | tested in a real Pi Roam 1.12.0 server with a scripted model |
| Codex CLI | `connect` adapter `codex`: MCP entry in `~/.codex/config.toml`, rules in `~/.codex/AGENTS.md`, skills in `~/.agents/skills`, which Pi also reads and ranks above its package skills (preview note and doctor `skillsShadowed` when the Pi package is installed) ([details](docs/agents.md#codex-cli)) | fixture-tested (live-unverified) |
| GitHub Copilot CLI and VS Code's Copilot harness | `connect` adapter `copilot-cli`: MCP entry in `~/.copilot/mcp-config.json`, rules in `~/.copilot/copilot-instructions.md`, skills; one connection covers both ([details](docs/agents.md#github-copilot)) | fixture-tested (live-unverified) |
| Cursor | `connect` adapter `cursor`: MCP entry in `~/.cursor/mcp.json`, skill copies in `~/.cursor/skills`; no user rules file (Cursor keeps them in its settings), project rule printed as a snippet | fixture-tested (live-unverified) |
| OpenCode | `connect` adapter `opencode`: MCP entry in `~/.config/opencode/opencode.json` (or an existing `opencode.jsonc`), rules block in `~/.config/opencode/AGENTS.md`, skill copies in `~/.config/opencode/skills` (names already in `~/.claude/skills` or `~/.agents/skills` are skipped); OpenCode runs MCP tools without asking by default, so `connect` writes `ask` rules for the wiki write tools into the config | fixture-tested (live-unverified) |
| Gemini CLI, Cline, Zed, Kiro, Continue, Claude Desktop, Windsurf, other MCP clients | [Generic MCP snippets](docs/agents.md#generic-mcp-snippets) (`read` and `all`) | snippet-only |

The statuses are live-validated, fixture-tested (live-unverified) and
snippet-only. An adapter row is "fixture-tested (live-unverified)" when its tests
pass in a temporary home but the full live workflow has not been verified.
The [live validation record](docs/agents.md#live-validation-record-72) distinguishes
partial client checks from end-to-end runs.
"Snippet-only" agents are untested.

## Local retrieval

Retrieval ships with the package; no vault-local helper installation, Ollama,
or network service is required. From any folder:

```sh
node "$PLUGIN_DIR/scripts/obsidian-second-brain.mjs" build --vault "$VAULT"
node "$PLUGIN_DIR/scripts/obsidian-second-brain.mjs" search "query terms" --vault "$VAULT"
```

The derived cache lives under `.vault-meta/retrieval/` (in the state folder outside
the vault for `external` and `none`). In `obsidian-git` mode keep it and
`.vault-meta/lifecycle/` effectively ignored in Git. Lifecycle refresh uses
package-owned scripts; a missing/corrupt cache falls back to generated index
navigation. Vault-local helper copying is no longer supported; use the active package's
scripts instead. Package updates never delete existing vault-local files. Automatic
refresh and the package `build` command remain full rebuilds. An explicit
`python3 "$PLUGIN_DIR/scripts/bm25-index.py" update --vault "$VAULT"` can reuse
compatible unchanged BM25 data; missing, corrupt or incompatible caches trigger
a full rebuild. If an update is interrupted, retry it or run `build` to recover;
after rolling back the package, use `build` to regenerate the derived cache.

Current retrieval conservatively masks clear single-line Markdown strikethrough
outside literal/code/link contexts; authored history and original source offsets
remain unchanged. ISO-date queries use the historical lexical view. Unmarked
contradictions still require human consolidation. Search/doctor never rebuild
old caches: explicitly rebuild BM25 and optional semantic chunks for the new
projection/input scheme before assuming current coverage.

Document embedding builds are **manual and input-incremental**: compatible exact
raw-unit inputs reuse verified vectors across edits/moves/duplicates; only missing
inputs are sent to the installed model. Chunk algorithm
`semantic-adjacent-cosine-v2` never ends a chunk on a heading whose body can
fit beside it; older-algorithm entries are not used until an explicit
`build --semantic-chunks`, which regroups cached unit vectors without new
document inference. Pooling and RRF are unchanged. Legacy pooled caches cannot recover individual unit vectors; their
first explicit compatible build populates the input cache. Builds report real
input/character counts, duration and cache size. Cached semantic searches embed
only the query, never missing documents or the legacy page-head shortlist.

Builds send missing inputs in bounded `/api/embed` batches (default 16 inputs and
16,000 characters; `--batch-size`) with a per-batch timeout (default 60 s;
`--batch-timeout`) that is separate from the 8 s query/identity `--timeout`. A
page is indexed only when every batch succeeds; otherwise it is deferred and the
build names a reason for it (`deferredReasons`). `search --hybrid` reports
`semanticCoverage` (indexed, total, stale and missing pages), `doctor` reports the
same for the cache with a `stale` `semanticRerank` state, and `doctor
--probe-semantic` (opt-in, loopback only) checks that the model loads and shows
Ollama's error if it does not. See [the setup guide](docs/setup.md#local-retrieval).

The [read-only evaluator](docs/retrieval-evaluation.md) uses privately reviewed
paired EN/IT gold and prepared disposable snapshots. Its live quality results
are separate from deterministic CI and do not authorize a model/fusion change.

The opt-in `features.semantic` config (`enabled`, `model`, `ollamaUrl`,
`promptProfile`, `queryTimeout`, `batchSize`, `batchTimeout`, `refresh`) supplies the
defaults of every search, build and evaluation path, and an explicit option wins. With
`enabled`, `search`, `wiki_search` and the MCP search are hybrid by default when the
cached model identity verifies (`--no-hybrid` / `hybrid: false` forces BM25) and name
a `fallbackReason` when they answer from BM25 alone. Per-model prompt profiles
(qwen3, embeddinggemma, nomic-v2, granite, arctic) are part of the cache namespace, so
changing the profile or model re-embeds; with `refresh`, a detached low-priority
background build keeps the cache current and a model change migrates to a new cache
while the old vectors keep serving until it is complete. Everything is off by
default; see [the setup guide](docs/setup.md#semantic-configuration-featuressemantic).
`embeddinggemma-2:270m` is the default model, and `--ollama-model` selects another
already-installed model for one call. To opt in for a query, start Ollama and
explicitly download the model beforehand:

```sh
ollama pull embeddinggemma-2:270m
node "$PLUGIN_DIR/scripts/obsidian-second-brain.mjs" search "query terms" --vault "$VAULT" --hybrid
```

BM25-only retrieval makes no Ollama request. Hybrid search accepts loopback
endpoints, ignores proxies, rejects redirects, and falls back to BM25 on failure. Exact
topic-title matches receive a ranking boost; ISO-date queries stay lexical and
prefer matching dated notes/relevant dated sections. See
[retrieval details](docs/setup.md#local-retrieval).

## Optional specialist

Claude Code supports `@agent-obsidian-second-brain:wiki-vault`. Pi needs an
optional subagent runner; the package ships a definition for each supported one:

| Pi runner | Install | Agent name |
| --- | --- | --- |
| [`@tintinweb/pi-subagents`](https://github.com/tintinweb/pi-subagents) | `pi install npm:@tintinweb/pi-subagents` | `wiki-vault` (`Agent` tool `subagent_type`) |
| [`pi-subagents`](https://github.com/nicobailon/pi-subagents) (nicobailon) | `pi install npm:pi-subagents` | `obsidian-second-brain.wiki-vault`, or `/run obsidian-second-brain.wiki-vault "your task"` |

Claude Code, and Pi with either runner, can [hand a requested save to the
specialist](docs/pi-tools.md#hand-a-save-to-the-vault-specialist) without
retyping the selected messages.

omp lists it as the `wiki-vault` task agent. The specialist resolves the
same configured vault; it does not require the parent to start there.

Neither packaged specialist pins a model or effort. Claude Code 2.1.292+ adds
`/obsidian-second-brain:wiki-agent "your task"`: select **Vault agent effort**
in the plugin's `/config` settings to request `low` for that explicit delegation
without changing parent effort. The default is `inherit`; direct agent mentions
bypass the preference. The plugin's option picker requires Claude Code 2.1.271+.
Pi runners use their own controls instead of a package setting: with tintinweb,
pass the `Agent` tool's `model` or `thinking` for one run, or add them to an
ejected personal copy of `wiki-vault`; with nicobailon, set
`subagents.agentOverrides` for `obsidian-second-brain.wiki-vault`. See
[Pi agent configuration](docs/setup.md#pi).
See [agent configuration](docs/setup.md#configure-the-vault-agent) for precedence,
model restrictions, and unverified live-client checks. Pi without the subagent
runner still supports the skill and lifecycle.

## Benchmark experiments

These synthetic, offline experiments run from a **source checkout only**; their
scripts under `tests/` are not included in the npm package. Their findings do
not change or authorize adoption in the runtime. Each guide describes its method,
limitations and commands; the large scale run is opt-in, not part of CI.

- [Retrieval scale baseline](docs/bench-scale.md)
- [Semantic source verification](docs/bench-verification.md)
- [Shared document metadata](docs/bench-metadata.md)
- [Shell snapshots](docs/bench-snapshots.md)

## Verify the package

Before marking a PR ready, run these checks locally from the repository checkout.
Report your OS, Node and Python versions, results and any untested checks in the PR.
For macOS-sensitive changes, test on a Mac or use the [manual cross-platform
workflow](docs/ci-cd.md).

On a clean checkout, install the TypeBox test dependency as CI does: `npm install --ignore-scripts --no-package-lock --no-fund`.

```sh
npm run release:check
npm test
npm run test:release
npm run test:package
npm run test:pi-runtime -- --require-runtime
node tests/roam-plugin.mjs --require-runtime
claude plugin validate .
bash tests/install-smoke.sh
bash -n hooks/wiki-session.sh tests/install-smoke.sh
shellcheck tests/install-smoke.sh
```

Installation tests use temporary agent settings and a disposable vault, not the
real profile, and do not send a model prompt. Required CI checks Linux with Python 3.12
on Node 22 and Python 3.15 on Node 26; manual runs also check macOS. Use Conventional Commit PR titles: `feat:` releases a minor
version, a breaking change a major version, and other types a patch. Full code
checks run before merge; title/body edits run only metadata validation. After a
squash merge, publishing verifies that the merged tree passed PR CI, smoke-tests
the prepared release, and uses npm OIDC to publish with provenance. There is no
repeated main test matrix or manual client-verification gate.

Require **CI passed** and **PR title passed** in the main ruleset. Publishing
refuses direct pushes and mismatched or expired verification evidence. See
[CI/CD maintenance](docs/ci-cd.md) for rollout, locked release tools, the temporary
critical-blocking audit policy, and recovery of partially published tags.

## License and attribution

[MIT](LICENSE). The wiki skill, references and middleware include adaptations
of [AgriciDaniel/claude-obsidian](https://github.com/AgriciDaniel/claude-obsidian).
See [NOTICE.md](NOTICE.md) for source credits and redistribution guidance.
