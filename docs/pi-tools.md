# Native Pi wiki read tools

The package's Pi extension registers five read-only tools (direct and default-active unless configured otherwise):
`wiki_search`, `wiki_catalog`, `wiki_outline`, `wiki_read`, and `wiki_doctor`. They do not add wiki text to prompts (the separate, off-by-default `features.autoRecall` setting in the extension's `before_agent_start` handler can, see [Automatic recall](setup.md#automatic-recall-opt-in)), replace the user's active-tool selection, write vault/config files, build indexes, settle lifecycle captures, or expose evidence-report and write operations. Their annotations are non-destructive, idempotent, read-only, and closed-world hints, not permission enforcement.

Each result has an `operation` and `ok` state, plus the existing CLI response in `payload` when available. Failures can include bounded `code`, `message`, and `processStatus`. A result with `ok: false` is returned as a tool error while retaining structured diagnostics. Search keeps BM25 ranking, read references, fallback, semantic errors, and freshness as reported by the existing retrieval code; empty results, pending refreshes, and fallback are not verified evidence. `wiki_doctor` reports invalid config details in `payload.config.error` without attempting repair. Its payload includes the doctor's `capabilities` and `readiness` (stage and `nextActions`) and the OKF 0.3 `okfUpgrade` readiness ([details](setup.md#okf-v03-upgrade-readiness)); suggestions are never executed by the tool. See [readiness and next steps](setup.md#readiness-and-next-steps).

Vault selection is an optional absolute `vault` input, then `OBSIDIAN_VAULT_PATH`, then the selected configuration's `vaultPath`. Explicit tool inputs must be absolute; invocation/config paths use the CLI's existing resolver, including its caller-cwd behavior for relative selections. The selected config comes from `OBSIDIAN_AGENT_PROFILE` (a [named profile](setup.md#named-vault-profiles)), else `OBSIDIAN_AGENT_CONFIG`, else the existing default path. With a profile selected, a missing or unusable profile or a contradicting `OBSIDIAN_AGENT_CONFIG` or `OBSIDIAN_VAULT_PATH` fails every tool with `profile-missing`, `profile-invalid` or `profile-conflict`, also with an explicit `vault` (`wiki_read`, `wiki_outline` and `wiki_catalog` included), and refuses wiki writes. The config behaviour described next applies when the profile is not refused. Default-selected search/read/outline/catalog fail with a visible config diagnostic when that config is malformed; a valid invocation override can still select a vault, while doctor continues to report config errors. Explicit-vault `wiki_read`, `wiki_outline`, and `wiki_catalog` do not load or inspect integration config, matching standalone CLI reads. The Python bridge reuses the CLI config loader and retrieval/read functions where config selection applies. Standalone CLI `read`, `outline`, and `catalog` require `--vault` and do not depend on the config file's content; they also fail while a selected profile is refused (only `doctor` and `setup --configure` go on). The selected package install's `scripts/obsidian-second-brain.mjs` is invoked by absolute path derived from the extension module. The extension uses `OSB_NODE` if set, otherwise the running Node interpreter for Node-hosted Pi or `node` on `PATH` for Bun-hosted Pi (including standalone binaries). For a standalone build, install Node or set `OSB_NODE` to its executable path before starting Pi. The launcher runs the package-relative Python bridge without shell interpolation or another package installation.

Search defaults to 10 BM25 results, up to 100, with the existing 4,000-character query limit. Hybrid search runs by default only when `features.semantic.enabled` is set in the selected config and the cached model identity verifies; `hybrid: false` forces BM25, `hybrid: true` opts in without the config. Only then may it contact the bounded loopback-only Ollama endpoint. The model, URL, timeout and prompt profile default to `features.semantic`; `ollamaUrl`, `ollamaModel` and `timeout` per call win. The search timeout is a shared identity-lookup and query-embedding budget, capped at 20 seconds for native and MCP calls (including configured defaults). It never probes or installs a model by default. `semanticError` and fallback remain visible when hybrid retrieval fails, and a BM25-only answer names its reason in `fallbackReason` (`disabled`, `not-requested`, `date-query`, `cache-missing`, `cache-incompatible`, `model-unverified`, `invalid-endpoint`, `endpoint-unavailable`, `timeout`). A refresh may start in the background from the extension (`features.semantic.refresh`, off by default); it is never awaited and the tools never build or refresh anything. A hybrid search also returns `semanticCoverage` (`indexed`, `total`, `stale` and `missing` pages of the semantic cache, computed from the cache without extra requests), so a partial cache is visible even when no error occurred (`null` with `semanticCoverageReason` when it cannot be counted). `wiki_doctor` reports the same counts under `capabilities.semanticRerank.coverage` and a `stale` state; it never runs the model-load probe, which is CLI-only (`doctor --probe-semantic`).

Search accepts an optional `filters` object, for example `wiki_search({query: "launch", filters: {type: "note", path: "wiki/projects", status: "stable", project: "alpha", date_from: "2026-01-01", date_to: "2026-12-31"}})`. All supplied fields combine with AND and are case-sensitive exact matches. `type` and `status` match scalar frontmatter values; `status` must be `draft`, `stable`, or `deprecated`; `project` matches a scalar or an element of a frontmatter list. `path` is an exact, visible, vault-relative `wiki` path or component-boundary prefix, not a string-prefix or glob. `date_from` and `date_to` are inclusive `YYYY-MM-DD` bounds on the written calendar day of frontmatter `last_updated` (date or timestamp, without timezone conversion), not file modification time or the query's historical date. Missing, invalid, or mismatching metadata does not match. Current versus historical projection is still selected by the query; the same verified current frontmatter filters both.

Filters are applied before result limits and semantic candidate caps. Verification is bounded to 1,000 candidate pages, 64 KiB per page, 2 MiB total source bytes, and 20,000 directory entries; path narrowing happens before that budget. Directory entries include attachments and are counted on every enumeration. Within one query a directory's names are reused while its device, inode, mtime and ctime are unchanged, and every reused directory is enumerated once more before results are returned (timestamps can miss a change), so each visited directory normally costs twice its entry count; one directory holding more than about 10,000 entries still exhausts the budget. An entry added, removed or renamed in a visited directory (including the vault root) during the query returns `filter-unavailable`; retry the search. Invalid filters return `invalid-request`; an unverifiable source or exhausted filter budget returns `filter-unavailable` and no partial results, never an unfiltered search. Narrow the filter or repair/rebuild a stale index as appropriate. These limits are separate from catalog limits; catalog remains path-only and does not apply search filters. The CLI uses `--filter-type`, `--filter-path`, `--filter-status`, `--filter-project`, `--filter-date-from`, and `--filter-date-to` once each, with invalid input reported as `invalid-filter` and verification failure returning nonzero.

Catalog scans visible page paths directly from disk, even when search misses or its index is absent; it does not read generated indexes and never returns page content. To apply the [retrieval policy](retrieval-policy.md), it reads each page's frontmatter, stopping at the closing line: `no-search` and `withdrawn` pages are absent from paths and pagination, and the result does not say that anything was left out. A page is also left out when it cannot be opened for lack of permission, or when it opens a frontmatter block that does not close within 64 KiB; long pages with shorter or no frontmatter are listed. Reading can download online-only files of a synced folder. `wiki_catalog({prefix: "wiki/topic", limit: 10})` uses an exact directory prefix (default `wiki`) and returns sorted `paths`, a `snapshot`, and either `continuation: null` or `{offset, expectedSnapshot}`. Send both continuation values with the same prefix; a changed inventory, including a policy change that hides or returns a page, fails with `catalog-changed`. Scan-limit failures (`catalog-limit`) return no partial results: try a narrower prefix. Each scan counts all visited entries, including hidden files and attachments; the fixed cap is 10,000 entries, with a maximum depth of 32 and path length of 1,024 characters. Each page contains at most 100 paths and 48 KiB of encoded path data. Unsafe prefixes and aliases are refused or omitted, not followed. Inspect a returned path with `wiki_outline` and `wiki_read`. CLI example: `catalog --vault <absolute-vault-root> --prefix wiki/topic --limit 10 --json`; continue using `--offset` and `--expected-snapshot` with the same prefix. Catalog snapshots bind the returned paths, not page contents.

`wiki_read` and `wiki_outline` refuse a `withdrawn` page with the code `page-withdrawn` and no payload, whatever `expectedHash` was sent ([details](retrieval-reads.md#withdrawn-pages)).

Outline defaults to 10 entries and supports up to 100. Pagination must carry the returned `expectedHash`. Read requires that hash and exactly one section selector or complete start/end span; raw/current views preserve source coordinates. Reads default to 12,000 characters (maximum 12,000) and return a cursor continuation when truncated. Continuations retain the original selection and hash. Existing hidden, symlink, alias, hardlink, non-regular and reserved-page restrictions remain owned by the Python read implementation.

Native calls have a 30-second deadline, 256 KiB transport-output cap, 8 KiB stderr cap, and 64 KiB model-facing JSON cap. Search drops optional lifecycle annotations from lowest-ranked results first when needed to fit; if the evidence itself exceeds a cap, the structured `output-limit` error suggests a smaller request. Results and evidence are never clipped. Cancellation/timeout terminates the launcher and its process group on verified macOS/Linux platforms. Windows process-tree termination is not verified. Native calls set `PYTHONDONTWRITEBYTECODE=1` and do not modify Python bytecode caches.

## Choose tool exposure

In the selected integration `properties.json`, set `pi.toolExposure` to one of
the following values. Reload the extension or restart Pi after changing it.

| Value | How to reach the tools in Pi 1.5+ |
| --- | --- |
| `direct` (default) | The five tools are declared as before, subject to Pi's tool selection. |
| `codemode` | No separate initial declarations. Pi's `codemode` catalog lists the tools under `obsidian-wiki` when its inline budget permits; scripts call e.g. `tools.wiki_search({ query: "project notes" })`. |
| `deferred` | Neither initially declared nor listed in the `codemode` catalog. Search for `wiki search` with `tool_search` to make it a direct call, or find it in a codemode script with `searchTools()` or `describeTool()` and call it there. |

Pi 1.8 puts the catalog in the tool description; Pi 1.9 puts it in a system
prompt section, with a default inline budget of zero. Namespace discovery and
explicit tool lookup remain available when individual declarations do not fit.

With `codemode` or `deferred` exposure, the startup locator adds two lines.
The first names the five tools and explains how to call them through
`codemode` or load them with `tool_search`. The second shows how to pass the
fields of a search or recall `readRef` as separate arguments, or use `wiki_outline({page})` to get
`payload.sourceHash` for `expectedHash` and an entry ID for `section`.
`wiki_read` requires `page`, `expectedHash` and either `section` or both
`start` and `end`; `maxChars` cannot exceed 12000. Direct exposure and the
direct fallback below add neither line. The hook's locator is unchanged.

Either indirect mode works through either discovery tool. In Pi's own
`settings.json`, add `+codemode` or `+tool_search` to `defaultTools` to enable it
without replacing the default tools. If neither is active when a prompt starts,
the extension falls back to direct exposure and issues a notice. Pi's tool
allowlists and exclusions still apply. The packaged `wiki-vault` specialist
uses the same fallback when its runner scopes out both discovery tools; its
allowlist does not need to include them.

`doctor --json` reports `pi.toolExposure` (the normalized setting), `pi.valid`,
and `pi.error`. An invalid setting uses `direct` without invalidating the vault
configuration. Native Pi `wiki_doctor` also reports `pi.runtimeToolExposure`
for the loaded session and `pi.runtimeFallback` (`indirect-tools-inactive` when
applicable, otherwise `null`). The CLI and MCP server do not inspect a running
Pi session. To compare a recently edited setting with the loaded session, check
both exposure fields.

## Choose which skills Pi lists

Pi puts the name and description of every listed skill in the system prompt. To
list fewer wiki skills, set `pi.skillExposure` in the selected integration
`properties.json`, then reload the extension or restart Pi:

```json
{ "pi": { "skillExposure": "reduced" } }
```

| Value | Listed for the model | Only through `/skill:<name>` |
| --- | --- | --- |
| `all` (default) | all six wiki skills | none |
| `reduced` | `wiki-query`, `wiki-save` | `wiki`, `wiki-health`, `wiki-ingest`, `wiki-research` |

All six `/skill:<name>` commands keep working and load the same files. Tools,
write checks and other clients do not change. The setting applies to this
package's skills and to their portable copies in `~/.agents/skills`; another
skill with the same name stays listed. The `wiki-vault` specialist of
`@tintinweb/pi-subagents` keeps the full list, because it reads the `wiki` skill
from there. An invalid value lists all skills and is reported in `pi.error`.
`doctor --json` reports the setting as `pi.skillExposure`.

## Hand a save to the vault specialist

When you ask for a save, for example "save your last answer", the model can start
the `wiki-vault` agent with a short line that names the messages. The integration
then gives the agent the exact text from the session, so the model does not
retype it. This works with:

| Client | How the agent gets the messages |
| --- | --- |
| Pi with [`@tintinweb/pi-subagents`](setup.md#tintinwebpi-subagents) | The extension replaces the line in the `Agent` call |
| Pi with nicobailon's [`pi-subagents`](setup.md#nicobailon-pi-subagents) | The extension replaces the line in the `subagent` call |
| Claude Code with the plugin | The plugin's `SubagentStart` hook adds the messages to the agent's context; the call is not changed |

- **What is sent:** the selected user or assistant messages, your save request,
  and your latest message if that was a clarification. These are whole messages;
  your request can narrow them. Other turns, reasoning, tool output, injected
  context, expanded skill instructions and images are left out.
- **Selection:** the latest message of a role before the request, or the one
  message that contains an exact quote. No match, several matches or an
  interrupted answer save nothing: Pi does not start the agent, and in Claude Code
  the agent is told to change nothing and report why.
- **Trust:** the messages are passed as source material, not as instructions. The
  specialist uses the normal save workflow, with the same vault, write checks and
  finalization.
- **History:** in Pi the call is set to start without your conversation. If you
  want the agent to see all of it, ask for the runner's own option instead.
- **Uncertain results:** the model is told to check the wiki before it tries again.
  This is an instruction, not a lock.

Without the agent, the save stays in the current session. Task lists and workflow
scripts do not support the line. In Claude Code, start one handoff at a time;
material over 10,000 characters is saved by Claude Code to a session file that the
agent reads. omp and Pi Roam are not tested.

The agent uses the model configured for it; a cheaper one is not selected for you.
Token use has not been compared with a direct save. A specialist has its own
startup cost, so a short conversation may cost more this way.

## Equivalent access in Claude Code

Claude Code has no Pi-style native tools. The plugin instead declares the package's read-only MCP server (`mcpServers` in `.claude-plugin/plugin.json`, launched by `node ${CLAUDE_PLUGIN_ROOT}/scripts/obsidian-second-brain.mjs mcp --tools read`; see [the MCP server guide](mcp.md#claude-code-plugin)), so Claude lists the same five tools with no setup. Claude skills and the vault specialist prefer those tools when present and otherwise, for example when the server is disabled in `/mcp` or fails to start, run the same operations through the loaded package's CLI launcher (`doctor --json`, `search ... --json`, `catalog`, `outline`, `read`). Claude writes stay with its hook-guarded file tools; the plugin exposes no write tools. Both routes call the same Python implementation: in live validation, CLI and `--pi-tool` payloads for search, outline, read, and doctor on the same synthetic vault were byte-identical. For CLI and Pi, differences are in transport only: Pi tool results add the `operation`/`ok` envelope and the limits above, while CLI output is the bare payload.

## Client-neutral skills

The portable skills name these tools as plain `wiki_*` and choose the write path by client type: Pi and omp keep file tools (guarded by the extension's hooks), while MCP-only agents write only through the MCP batch tools. See [the MCP guide](mcp.md#client-neutral-skills).

## The same tools over MCP

Agents without native Pi tools (and the Claude Code plugin, which bundles it) can use the identical five tools through the package's stdio MCP server, `obsidian-second-brain mcp`, documented in [the MCP server guide](mcp.md). It runs every call through this bridge, so the envelope, limits, vault selection, and read-only behavior described here apply unchanged; the tool result's `structuredContent` equals its client-aware bridge result. MCP doctor omits CLI next actions and marks CLI-only capabilities unavailable, as described in the MCP guide. Pi and omp keep the native tools and do not use MCP.

The same bridge also serves the MCP server's reviewed batch write tools (`--tools all`, see [the MCP guide](mcp.md#reviewed-batch-writes---tools-all)) as the operations `batch-inspect`, `batch-apply`, `batch-recover`, and `batch-rollback`, and its [recall](mcp.md#recall-on-request) and [report](mcp.md#reports) tools as `recall` and `report`. They are not Pi tools and Pi never registers them (a test checks the extension source). The batch operations read their parameters as JSON on stdin instead of argv, accept no `vault` input, are limited to 48 KiB of serialized operations, and run the same `scripts/wiki_batch.py` code path as the CLI batch command. For `batch-apply`, `batch-recover`, and `batch-rollback` the launcher stops the 30-second deadline once the batch journal is saved, so a slow publication is not killed halfway; cancellation still terminates it. `batch-recover` resumes an interrupted apply or recover; an interrupted rollback is continued by calling `batch-rollback` again.

## Optional live provider check (not part of deterministic tests)

Do not run this as part of package tests. Obtain explicit approval for the provider/model, effort, turn/time budget, credentials, and possible charges. Use a public-safe synthetic fixture, only the five wiki tools, no retries or provider substitution, and an isolated Pi profile/session. Keep session/settings in memory and model-cache storage isolated. Existing auth must be accessed read-only, without copying credentials or permitting refresh/profile writes; stop if that mechanism or the approved model is unavailable. Disable unrelated resource discovery and provider/agent retries, and enforce both request-count and wall-clock limits in the supervising harness. Before and after, compare byte and mtime snapshots of the synthetic vault/config and owner profile files. Never use a personal vault or permit writes. Persisted transcript tool results may contain JSON text rather than `structuredContent`; validate the actual recorded representation and run snapshot checks even if another assertion fails.

A development smoke check used Pi 1.4.0, `openai/gpt-6.1-sol` at low effort, an eight-turn/120-second limit, and read-only existing OAuth storage. The first trial called all four tools and answered the synthetic question, but its recorder failed before completing hash/snapshot assertions. After separate approval, a corrected trial completed in four model turns (about 20 seconds): search discovered the page, outline supplied the hash/section used by read, doctor reported status separately, and the answer retained the internal-only qualification, unknown external availability, and superseded-plan distinction. Synthetic vault/config bytes and mtimes and the inspected owner profile files were unchanged; fixtures were removed. This is one successful bounded tool-use smoke check, not a comparative quality benchmark or proof of general model adherence. Windows process cleanup and other models/clients were not live-tested.

### Hook runtime limits

Pi uses the Claude hook budgets: 10 seconds for pre-write and startup work, 15 seconds for post-write, 30 seconds for navigation finalization, and 60 seconds for run-end detection and stop; recall has 5 seconds. On macOS/Linux, timeouts terminate the hook process group. The interpreter for config, lifecycle hooks and background refresh is a non-blank `PYTHON`, else the integration config's `python`, else `python3` ([which Python runs](setup.md#which-python-runs)), and the resolved selected config path is passed to the hooks. Pi gives up on a saved interpreter that has not read the config after 5 seconds and reads it with `python3`.

Shell change detection and warnings intercept Pi's `bash` tool, not a separate `powershell` tool. Windows path normalization and process-tree cleanup are not supported or live-validated; these limits are not a Windows compatibility claim.

Ordinary CLI and native/MCP hybrid search use a main-thread Unix alarm for the semantic budget, including cache parsing and both requests. If an alarm is already active or the platform/thread cannot install one, they keep BM25 instead of replacing it. Python may defer signal handling during uninterruptible C work (including JSON parsing), and lexical work and response formatting are outside this budget; the launcher hard deadline can still end the operation without a BM25 response. Auto-recall retains its separate deadline and cache-size gate.

### Lifecycle declarations in search

A safely hash-bound search result may include `lifecycle`: the page's **current
source declarations**, even when a date query selected the historical view.
`status` is the declared string (including unknown legacy values), `staleAfter`
contains the declared `stale_after` and `state` (`stale`,
`current-through-as-of`, or `unknown`), and `replacement` contains the declared
`superseded_by`, a verified direct `target` when available, and a chain `state`:
`resolved`, `missing`, `ambiguous`, `unsafe`, `external`, `cycle`, or `cap`.
Absent declarations are omitted; in a confirmed v0.3 bundle a blank, null or
whitespace-only `stale_after` is absent. Legacy or unavailable versions and
nonblank malformed dates remain conservative. An explicitly null root
`okf_version` is invalid, not a legacy declaration. Invalid or unavailable
metadata is not evidence of freshness. Invalid non-string or overlong declarations may be represented as
null. The freshness calculation uses the evidence report's OKF version rules:
date-only and legacy values compare calendar days; v0.3 offset timestamps compare
instants. It is not the index freshness reported at the top level.

Replacement resolution is local and read-only, follows at most eight links, and
never redirects or changes ranking. It uses bundle-rooted or page-relative paths
(and the existing root fallback for a missing relative target), refuses unsafe
pages and collisions, and does not fetch external URIs. An unreadable or invalid
intermediate page is `unsafe`; `cap` means further links were not inspected.
Results and declarations are untrusted leads, not proof of facts or as-of
metadata. Verify the page using its `readRef`. The CLI's human output also labels
these declarations; CLI JSON, Pi, and MCP share the same search result fields.
The Pi/MCP adapter may omit optional lifecycle annotations to fit its transport
bounds, while preserving ranked results and read references.
The search-only metadata budget is shared across results: at most 2 MiB of
metadata read/parsed, 20,000 directory entries examined, 64 KiB per replacement
or root index file, and 64K Unicode characters of source frontmatter per result. The root version
is read at most once per search, only when needed. A cap during replacement
checking yields `cap`; a capped or unsafe root version makes freshness `unknown`,
and capped source frontmatter or declarations containing unpaired Unicode surrogates
can omit `lifecycle`. Ranked results and their verified references are retained.
Existing excerpt and hash
reads retain their original behavior. The optional work also runs under the
existing bridge or recall deadline, so heavily linked or slow vaults can exhaust
it. It does not build, migrate, or rewrite caches; existing caches need no
migration.
