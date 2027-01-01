# Stdio MCP server for the wiki tools

`obsidian-second-brain mcp` starts a stdio [Model Context Protocol](https://modelcontextprotocol.io) server that gives any MCP-capable agent the same five read-only tools that Pi registers natively: `wiki_search`, `wiki_catalog`, `wiki_outline`, `wiki_read`, and `wiki_doctor`. Tool names, titles, descriptions, input schemas, and read-only annotations match the Pi registrations (a test compares them). `--tools` can add recall on request, read-only reports and reviewed batch write tools (see [Tool profiles](#tool-profiles)). [What each client can do](capabilities.md) lists every tool and every CLI-only command. The server is a subcommand of the package's Node launcher, `scripts/obsidian-second-brain.mjs`; it has no extra dependency, daemon, port, or network listener. The default `read` profile never writes to the vault, configuration, caches, or lifecycle state.

Each `tools/call` runs the existing bounded `--pi-tool` bridge, so validation, the 30-second deadline, and the 256 KiB transport / 64 KiB result caps are the ones described in [the Pi tool contract](pi-tools.md). The call result's `structuredContent` is the bridge's result object, byte-for-byte the client-aware bridge JSON (`operation`, `ok`, `payload`, and on failure `code`/`message`, plus `processStatus`); the same JSON is the single `text` content item. `ok: false` results set `isError: true` and keep their diagnostics. Hybrid search may contact only the bounded loopback Ollama endpoint described there, and only when requested.

`wiki_search` accepts the same optional structured `filters` object as Pi, including inclusive `date_from`/`date_to` bounds on `last_updated`. Invalid filters and source-verification failures are errors, never unfiltered retries. See [the search filter contract](pi-tools.md).

`wiki_catalog` is a bounded scan independent of search and generated indexes that returns paths only; it can locate pages when search misses or has no index. It reads each page's frontmatter to leave out `no-search` and `withdrawn` pages ([retrieval policy](retrieval-policy.md)), and `wiki_read` and `wiki_outline` refuse `withdrawn` pages with `page-withdrawn`. Use an exact directory `prefix` to narrow a scan and pass its `continuation.offset` and `continuation.expectedSnapshot` on the next call with the same prefix. A changed snapshot or scan cap is reported rather than silently returning an incomplete catalog. See [the catalog contract](pi-tools.md).

## Configure a client

Use an absolute path to the installed package and pin the Python interpreter that has [`requirements.txt`](../requirements.txt) installed (Python 3.12 or newer):

```json
{
  "mcpServers": {
    "obsidian-wiki": {
      "command": "node",
      "args": ["<package root>/scripts/obsidian-second-brain.mjs", "mcp"],
      "env": { "PYTHON": "/path/to/python3.12" }
    }
  }
}
```

`<package root>` is the directory that contains `package.json`, for example `…/node_modules/@soulwaxx/obsidian-second-brain` for an npm install, or the Claude plugin/Pi package checkout. The key names above are the common `mcpServers` shape; consult your client's documentation for its own file location and schema.

A version-pinned `npx` form works when no local install exists:

```json
{ "command": "npx", "args": ["-y", "@soulwaxx/obsidian-second-brain@<version>", "mcp"], "env": { "PYTHON": "/path/to/python3.12" } }
```

Do not use an unpinned `npx -y @soulwaxx/obsidian-second-brain mcp`: it contacts npm every time the agent starts and may run a version you have not reviewed. The absolute-path form makes no network call and runs exactly the installed, reviewed version.

`obsidian-second-brain connect` writes this entry (with `--tools all`) for the agents it supports, previews it first, and `doctor` flags it when the package moves; see [Connect agents to the wiki](agents.md). Generic `read` and `all` snippets for other clients are in [the same guide](agents.md#generic-mcp-snippets).

## Claude Code plugin

The Claude Code plugin declares this server inline in `.claude-plugin/plugin.json` (`mcpServers.obsidian-wiki`), with no `.mcp.json`:

```json
{ "command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/scripts/obsidian-second-brain.mjs", "mcp", "--tools", "read"] }
```

Claude Code substitutes `${CLAUDE_PLUGIN_ROOT}` with the installed plugin directory, so the server is the exact reviewed copy the plugin shipped: no `npx`, no `PATH` bin, no network call at agent start. The server inherits Claude's environment, so `OBSIDIAN_AGENT_CONFIG`, `OBSIDIAN_VAULT_PATH`, and `PYTHON` behave as described below. Like the hooks, the server uses a non-blank `PYTHON`, else the integration config's `python`, else `python3` ([which Python runs](setup.md#which-python-runs)). Claude names the tools `mcp__plugin_obsidian-second-brain_obsidian-wiki__wiki_search` (and `_catalog`, `_outline`, `_read`, `_doctor`); the `wiki-vault` agent's `tools` allowlist includes them. The profile is fixed to `read`: the plugin never exposes write tools, because Claude writes through hook-guarded file tools. Skills and the agent fall back to the package-relative CLI when the server is disabled in `/mcp` or unavailable. Pi and omp keep their native tools and do not use MCP.

## Client-neutral skills

The six portable skills (`wiki`, `wiki-query`, `wiki-save`, `wiki-ingest`, `wiki-research`, `wiki-health`) name the tools above by their plain `wiki_*` names; a client may prefix them with the server name (Claude Code shows `mcp__plugin_obsidian-second-brain_obsidian-wiki__wiki_search`), so match the trailing name. The skills branch on client capability, as described in `skills/wiki/references/tool-surface.md`:

- Hook-guarded clients (Claude Code, Pi, omp) read with the `wiki_*` tools (Claude's `read` profile; Pi native) and write with their hook-guarded file tools. Without the tools, they fall back to the package-relative CLI.
- MCP-only clients (no hook) read with the same tools and write only with `--tools all`: `wiki_batch_inspect`, the user's approval of its summary, `wiki_batch_apply`, and `wiki_batch_recover` or `wiki_batch_rollback` after a failure; never with their own file or shell tools. Without the batch tools the session is read-only. They have no package path, so the CLI-only operations (setup, index builds, capture, baselines, evidence ledgers, lint, migration) are reported as not available there.

A copy of the six skill folders (each `SKILL.md` plus `skills/wiki/references/*.md`) is self-contained: no relative link leaves it, and it needs no package root, plugin variable, or `PATH` bin. `tests/test_skill_contracts.py` enforces the copied-set links and `tests/skill-tool-names.mjs` checks every `wiki_*` name against the Pi registration and the MCP `tools/list` of the profiles.

## Vault selection and working directory

The server resolves the vault exactly as the CLI and Pi tools do: an optional absolute `vault` tool input, then `OBSIDIAN_VAULT_PATH`, then the selected configuration's `vaultPath`; `OBSIDIAN_AGENT_CONFIG` selects the configuration file, otherwise `~/.config/obsidian-second-brain/properties.json`. A [profile](setup.md#named-vault-profiles) selects it by name: `mcp --profile NAME` in `args`, or `OBSIDIAN_AGENT_PROFILE`. The server does not start when the two name different profiles or the name is invalid; a missing or unusable profile, or a contradiction with `OBSIDIAN_AGENT_CONFIG` or `OBSIDIAN_VAULT_PATH`, makes every tool call fail with `profile-missing`, `profile-invalid` or `profile-conflict`, also with an explicit `vault`. Put these in the server's `env` when the client does not pass your shell environment. MCP clients may start the server in any working directory, and relative `OBSIDIAN_AGENT_CONFIG`, `OBSIDIAN_VAULT_PATH`, or config `vaultPath` values resolve against that directory, so use absolute values. Call `wiki_doctor` to see which vault, config, and readiness state the server selected. Doctor reports `evidenceReport` and `sourceChecks` as unavailable with reason `cli-only`, and omits `nextActions` in readiness, autoRecall, okfUpgrade, and connect: those suggestions are CLI workflows. Shared diagnostics are retained, but CLI command lists are omitted. `reviewedWrites` is unavailable with reason `cli-only` in the `read` profile; in `all` it describes the available wiki-page batch operations, not the CLI-only capture, observe and baseline operations. Since batch tools have no vault input, an override examining a different vault reports `write-vault-mismatch`; a missing or invalid server-selected write vault reports `write-vault-unavailable`. Other diagnostics still describe the examined vault.

## Tool profiles

The value of `--tools` is a base, optionally followed by additions, separated by commas and without spaces.

| Value | Tools |
| --- | --- |
| `read` (default) | the five read-only tools above; the Claude Code plugin always uses it |
| `all` | those, `wiki_recall` and the four `wiki_batch_*` tools, for agents that have no hooks of their own |
| `read,recall` | the five tools and `wiki_recall` |
| `read,reports` or `all,reports` | the base and `wiki_report` |

Any other value is refused with an error (exit status 2, nothing on stdout). A tool outside the profile is absent from `tools/list`, and a call to it is refused with `-32602` (unknown tool). Only the five read tools are Pi tools. `connect` writes `all`. To use reports there, edit the entry by hand; `doctor` then reports that agent as stale, and `connect` refuses to update or remove an entry that was changed by hand; put back `all` first.

### Recall on request

`wiki_recall` takes the user's request as `prompt` and returns `{ recall, status }`. It runs the prompt hook's code ([`features.autoRecall`](setup.md)), so page selection, page policies, `maxResults`, `tokenBudget`, `compact`, `hybrid` and the 3-second deadline are the same. It works while `enabled` is false, because that setting only controls the automatic recall. An invalid `features.autoRecall` is refused with `invalid-config`.

`recall` is `null` when no page qualified, or when the index is missing or out of date. That is not proof that the wiki has nothing. A server cannot see the user's prompts, so **the agent has to call this tool**; the server's instructions ask for one call at the start of a task that may depend on the user's notes.

### Reports

`wiki_report` runs one of the CLI's read-only reports, chosen by `kind`, and returns `{ kind, report }` with the CLI's own JSON.

| `kind` | CLI command |
| --- | --- |
| `maintenance` | [`maintenance`](maintenance.md) |
| `evidence-identity`, `-impact`, `-trace`, `-explain`, `-neighbors`, `-premises` | `evidence identity`, `impact`, and so on |
| `checkpoints` | [`changes list`](changes.md) |
| `changes` | [`changes since`](changes.md) |

The parameters are the CLI's options in camel case; `edgeKinds` is the `--kind` of `evidence neighbors`. A parameter that a kind does not use is refused. `limit` defaults to 10. A value that the report itself refuses gives the code `report-refused`.

`changes` differs from the CLI. The CLI command is the owner's own audit and names every page, including pages with a [retrieval policy](retrieval-policy.md). The tool leaves out `no-search` and `withdrawn` pages and sets `policyOmitted`. It leaves out the old path of a moved page (`fromOmitted`). It gives deletions only as a count (`counts.deleted`, `deletedPathsOmitted`), because an old path can no longer show whether its page was excluded. `total` counts the listed changes only. `checkpoints` leaves out the page totals. For the same reason, `evidence-trace` leaves out reconciliations of pages that were moved or deleted since and sets `policyOmitted`.

## Reviewed batch writes (`--tools all`)

The four tools wrap the existing reviewed wiki batch flow of `scripts/wiki_batch.py` (the same code and locks as the CLI's `batch-inspect`, `batch-apply`, `batch-recover`, and `batch-rollback`), `wiki-page` authority only. `source-capture` and `wiki-ledger` batches remain CLI-only. Deleting, moving, and renaming pages are unavailable to MCP-only clients; the batch tools only create or replace pages. There is no second write path: the server never writes a file itself, never touches `index.md` or `log.md` (the lifecycle generates the indexes and owns the log), and runs no Git write command and never syncs, commits, pulls or pushes; whatever syncs the vault (Obsidian Git by default, see `sync.owner` in the [setup guide](setup.md#choosing-a-sync-owner)) stays the only owner of that.

| Tool | Batch operation | Annotations |
| --- | --- | --- |
| `wiki_batch_inspect` | `batch-inspect` (review summary) | read-only, idempotent |
| `wiki_batch_apply` | `batch-apply` | **destructive, non-idempotent** |
| `wiki_batch_recover` | `batch-recover` | destructive, idempotent |
| `wiki_batch_rollback` | `batch-rollback` | destructive, idempotent |

Flow:

1. **Inspect.** The agent calls `wiki_batch_inspect` with `operations`: up to 20 entries of `{ path, expectedHash, content }`, the complete new text of each Markdown page under `wiki/`. `expectedHash` is `null` for a new page, otherwise the page's current `sourceHash` from `wiki_outline`. Nothing is written. The server validates the paths (no `index.md`, `log.md`, `_plan.md`, hidden, out-of-`wiki/`, symlinked, or case-colliding destinations), the OKF frontmatter, the write-path secret check (new likely secrets are refused, as in file tools), and the current page hashes. It returns a bounded review summary and the `planHash`: per path the operation (`create`, `update`, `no-change`), byte sizes, before/after hashes, validation status, and a diff excerpt of at most 1,500 characters (dropped last page first if needed to fit). The plan hash is the CLI's: it binds the bundle, the vault, the current page hashes, and the selected config file's identity.
2. **Review.** The agent must show that summary and the `planHash` to the user and wait for explicit approval. If `diffTruncated` is true, show the full proposed content and full changes for that path, or split the change and inspect again before approval. The server's `instructions` say so, and tell the agent never to edit vault files with its own file or shell tools. Annotations are hints: clients may skip prompts (auto-approve modes), and instructions bind only an agent that follows them. Neither is a guard; the server enforces paths, validation, and staleness, not that a human looked.
3. **Apply.** After approval the agent calls `wiki_batch_apply` with the identical `operations` and the `planHash`. The server recomputes the plan and refuses, without writing a page, when the plan hash does not match (changed bundle or config), when a target page changed since inspection (precondition mismatch, with the concurrent edit preserved), or when validation fails. Otherwise it saves a journal, publishes the pages, records them with the lifecycle, regenerates navigation, and runs the configured retrieval refresh, as `batch-apply` does. Repeating a completed apply is a verified no-op. The result payload is `{ batchId, planHash, phase, noop }`.
4. **Recover.** `wiki_batch_recover` takes the `planHash` (or a `batchId` listed by `wiki_doctor`) and resumes the saved journal: it completes only the plan the user approved, refuses and preserves current bytes if a target changed since, and is a no-op once complete. If an apply fails after its journal was saved, the error code is `batch-interrupted` and its payload carries the `planHash`. A timeout or cancellation gives no such reply, so the instructions tell the agent to call `wiki_batch_recover` with the same `planHash` before retrying. If no journal exists, nothing was published and inspecting and applying again is safe. Recover refuses batches that were not created with `wiki-page` authority (for example a CLI `source-capture` journal), by `batchId` as well as by `planHash`, with the error code `authority-cli-only`; recover those with the CLI. Before resuming, recover deletes this batch's leftover `.batch-<batchId>-<hex>.tmp` publication copies and `.batch-stage-<batchId>-<hex>` staging directories from its target directories (exact batch-ID matches only, descriptor-relative, never following symlinks; unexpected entries or replaced directories are refused), so an interrupted publish does not leave hidden files in the vault for the sync owner to pick up. `wiki_doctor` reports `payload.batches` (`unfinished` entries with `batchId`, `planHash`, `phase`, `authority`, `cliOnly`, and paths, plus `unfinishedCount` and `unreadable`) without writing; only entries with `cliOnly: false` are recoverable through `wiki_batch_recover`.

   **Local retention.** An unfinished journal contains page content and rollback bytes.
   Completion or successful rollback atomically replaces it with a [publication receipt](source-baselines.md)
   without those payloads. Keep the receipt for verified replay. Existing terminal
   journals and backups are not scrubbed. A crash before atomic rename can
   leave an unpublished `.state-<pid>-<16 hex digits>` file in the batches
   directory. The next batch writer removes these private temporary files
   under the writer lock, never using them as approvals or recovery records.

   **Recovery conflict.** When a target page was edited after the interruption, `wiki_batch_recover` fails with `batch-refused` ("recovery preflight conflict ... preserving current bytes"), the edit is kept, and the batch stays unfinished: retrying the tool cannot succeed. The agent reports the conflict and stops; the user decides.
5. **Roll back.** After the user explicitly approves undoing the batch, `wiki_batch_rollback` takes the same `planHash` or `batchId`. It restores the original bytes of each page that still has the approved content. A page edited since is kept, and the call fails with `rollback-conflict` and names it in `payload.conflicts`. Rollback only undoes a batch that stopped while it was still writing pages. Once the batch is `finalizing` or `complete` it is refused with `batch-refused`: keep the current pages and resolve a conflict by hand, or propose the reverse change as a new batch. Repeating a finished rollback changes nothing, and repeating an interrupted one continues it; `wiki_batch_recover` cannot continue a rollback. The same authority check as for recover applies.

Failures are tool errors (`isError: true`) with the bridge's bounded `code`/`message`: `invalid-request` (bad arguments or over a size cap), `authority-cli-only` (recover or rollback was asked for a batch that is not a `wiki-page` batch), `batch-refused` (any batch-code refusal, including path, validation, secret, stale-plan and config errors), `batch-interrupted`, `rollback-conflict`, `report-refused`, `invalid-config`, and `no-vault`. A refused inspect, apply or recover writes no page. A failed rollback may already have restored some pages; repeat it after fixing the cause. A refused apply may still create the empty batch journal directory and lock file under `.vault-meta/lifecycle/batches/`.

Limits. Writes always target the configured vault (there is no `vault` input), selected by `OBSIDIAN_VAULT_PATH` or the config as for reads. The serialized `operations` may be at most **48 KiB** (and 20 pages), which sits below the 256 KiB MCP message and bridge-stdin limits; results remain capped at 64 KiB. A bundle over 48 KiB that fits the transport is refused with `invalid-request` before any write, so split big changes into several batches. The parameters travel to the bridge on stdin, never argv. `wiki_batch_inspect` output is bounded to 56 KiB regardless of content.

Deadline. The 30-second deadline applies until the apply's journal is saved, or, for recover and rollback, until the writer lock is held, so waiting for another writer's lock ends in a clean `timeout` error instead of a hang. After that point the launcher stops its deadline timer (the bridge prints `osb-journal-persisted` on stderr and the launcher forwards it) so a slow publication or retrieval refresh is not killed mid-way, and the server's hung-launcher watchdog stands down on the same marker. Cancelling the call (`notifications/cancelled`), closing stdin, or a signal still terminates the process group; that is the interruption `wiki_batch_recover` repairs. An interrupted rollback is continued by calling `wiki_batch_rollback` again.

Accepted limitation (owner decision; revisit if live validation, issue #72, shows hung applies): there is no hard cap after the journal is saved. A hung post-journal apply, recover or rollback keeps holding the writer lock until the client cancels it. Cancelling is safe, because `wiki_batch_recover` can then complete the batch or `wiki_batch_rollback` can undo it if it was still writing pages.

## Protocol behavior

- Transport: newline-delimited JSON-RPC 2.0 on stdin/stdout; stdout carries protocol messages only. Messages over 256 KiB, malformed JSON (`-32700`), JSON-RPC batches, and invalid requests (`-32600`), and unknown methods (`-32601`) get standard errors; an error answering an invalid request echoes its `id` when that is a string or number, otherwise `null`. A malformed `tools/call` (missing `name`, non-object `arguments`) or an unknown tool name gets `-32602`. Unknown or invalid tool *arguments* are not protocol errors: the call returns a tool result with `isError: true` and the bridge's diagnostics.
- `initialize` echoes the requested `protocolVersion` when it is one of `2025-11-25`, `2025-06-18`, or `2024-11-05`; otherwise it answers with `2025-11-25` and the client decides whether to continue. The `2025-03-26` revision is not negotiated because it added batch reception; this server does not support batches. The result advertises only the `tools` capability and includes `instructions`: the wiki locator (`Configured Obsidian wiki: "<vault>/wiki"`, the quoted selected config path, and a pointer to load `wiki/WIKI.md` and the relevant `wiki/index.md` only when a task needs the wiki), a profile-specific policy (for `read`: the tools are read-only and wiki changes follow the client's own wiki skill and reviewed write path; file tools are not forbidden, because Claude's only write path is its hook-guarded file tools; for `all`: the batch tools are the only way to change the wiki, never edit vault files or write `index.md`/`log.md` directly, show the inspect summary, wait for explicit user approval before apply, and recover by plan hash after a failed apply, and roll back only with approval), and a pointer to `wiki_doctor` for readiness state.
- The locator is resolved once, at the first `initialize`, by running the same `scripts/config_contract.py` helper the Pi extension uses (with `PYTHON`, else the saved `python`, else `python3`; `python3` also when the saved one is unusable, so `wiki_doctor` stays reachable) under a 3-second deadline. It reads only the selected config and checks that the vault directory exists (`OBSIDIAN_VAULT_PATH` overrides `vaultPath`); it writes nothing and prints nothing to stdout. The vault path and config path are rendered as JSON-quoted single-line strings, so unusual directory names cannot add instruction text. If the helper fails or times out, the config is invalid, or no vault directory resolves (a missing config file is not an error by itself: with `OBSIDIAN_VAULT_PATH` set to an existing directory the locator is still emitted), `instructions` omit the locator and tell the agent to call `wiki_doctor` to see which vault and readiness state apply. The handshake never waits longer than that deadline, and the locator is not refreshed while the server runs.
- Also handled: `notifications/initialized`, `ping`, `tools/list` (one page, no cursor), `tools/call`, and `notifications/cancelled` for a running call (the call is terminated and not answered). `outputSchema` and `structuredContent` are part of the newer protocol versions; the text content item carries the same JSON. Resources, prompts, and HTTP/SSE transports are not provided, and write tools exist only under `--tools all`.
- Calls may overlap; each runs in its own process tree.
- On stdin EOF, `SIGINT`, or `SIGTERM` the server terminates every running call (the launcher kills its Python process group, with a forced kill after 1.5 s; the hung-launcher watchdog uses the same terminate-then-kill sequence) and exits. After EOF the server still delivers a pending `initialize` reply (waiting at most the 3-second locator deadline) before exiting with status 0; `SIGINT` and `SIGTERM` exit immediately. Process-group termination is verified on macOS/Linux only; Windows is unverified.

## Verification status

Fixture-tested with a scripted stdio client (`tests/mcp-server.mjs` for the read tools and protocol, `tests/mcp-batch.mjs` for the batch tools, both against synthetic disposable vaults; `npm run test:package` also starts the archive-installed server). The batch tests cover inspect → apply, CLI plan-hash parity, stale/wrong-hash/changed-config refusal, secret refusal (fake values assembled at runtime), protected and symlinked paths, the size cap, the lifted deadline, cancellation during publication followed by recovery through MCP only, and that no Git write command runs. The Claude plugin declaration is fixture-tested by `tests/claude-mcp-contract.mjs` (also run against the Claude-installed copy by `tests/install-smoke.sh`): with a temporary Claude config and a loopback model provider, real Claude Code 2.1.322 connected the plugin server, listed exactly the four tools, routed a `wiki_doctor` call, and offered them to the `wiki-vault` agent (skipped and reported unverified when the `claude` CLI is absent). No other live MCP client has been validated.

At most 16 tool calls may run concurrently, including cancelled calls until their child processes exit; additional calls return a structured `busy` error. Messages above the 256 KiB framing budget are rejected; an id is echoed only when a complete oversized message can be parsed within the bounded recovery buffer. This framing limit does not increase the 48 KiB review bundle cap.

A stalled stdout client is disconnected if the next complete response would bring Node’s queued stdout above 1 MiB. The limit is checked for every response, including those from an already-received input chunk and up to 16 completing children. No new partial frame is enqueued; disconnecting may truncate a frame already in transit, so clients must discard an incomplete final line. Running calls are terminated on disconnect. Once stdin closes, queued replies get up to one second to drain before a stalled connection is aborted.

Search results use the same source-bound lifecycle declarations as Pi and CLI;
see **Lifecycle declarations in search** in `docs/pi-tools.md` for field states,
historical-view semantics, and bounded replacement traversal. These declarations
are untrusted leads, not proof of current facts.
