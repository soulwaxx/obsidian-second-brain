# Tool Surface by Client

The wiki skills work in Claude Code, Pi, omp, and MCP-only agents (for example
Codex CLI, GitHub Copilot, Cursor, OpenCode). What a client can read, write, and
run differs, so choose the route by the capabilities you actually have, not by
assumption. This guide is the one place that maps clients to tools; the other
skills and references defer to it. Trust, OKF, selection, and safety rules do not
change with the client: follow [the wiki skill](../SKILL.md) in every case.

The skills are installed either from the package (Claude plugin or Pi package)
or as a self-contained copy of the six skill folders (`wiki`, `wiki-query`,
`wiki-save`, `wiki-ingest`, `wiki-research`, `wiki-health`). A copy holds each
`SKILL.md` and `wiki/references/*.md`; none of their relative links leave that
set. It has no package root, so a copied skill never relies on a package path, a
launcher, an `obsidian-second-brain` bin on `PATH`, or a plugin variable.
Package documents such as `docs/setup.md` or `docs/mcp.md` are named in plain
text because they exist only in the package or its repository.

## Wiki tool names

The portable skills use the plain tool names below. A client may add its own
prefix to MCP tools (the server name, or a plugin-specific prefix); match on the
trailing `wiki_*` name. Claude Code lists the plugin's tools as
`mcp__plugin_obsidian-second-brain_obsidian-wiki__wiki_search` and so on.

| Tool | Purpose | Where it exists |
| --- | --- | --- |
| `wiki_search`, `wiki_catalog`, `wiki_outline`, `wiki_read`, `wiki_doctor` | Read-only search, path catalog, outline, bounded read, diagnostics | Pi native; MCP `read` and `all` profiles |
| `wiki_batch_inspect`, `wiki_batch_apply`, `wiki_batch_recover` | Reviewed, recoverable wiki-page writes | MCP `all` profile only (never Pi, never the Claude plugin) |

## Client classes

| Class | Read | Write |
| --- | --- | --- |
| **Pi / omp** with the package extension | Native `wiki_*` read tools; otherwise the package CLI | The client's file tools, guarded by the vault hook (omp through the Pi extension; runtime unverified) |
| **Claude Code** with the plugin | The plugin's MCP read tools when listed; otherwise the package-relative CLI | The client's file tools, guarded by the vault hook |
| **MCP-only agents** (no hook session locator) | MCP read tools | MCP `wiki_batch_*` tools only, and only when the server runs with `--tools all` |

Classify the session by the hook session locator, never by where this skill
file was loaded from (a copy in `~/.agents/skills` can be loaded by Pi), the
client's name, or your model's identity:

- **Locator present.** Context injected by the client integration contains the
  vault hook's line `Configured Obsidian wiki: <path> (OKF v0.3; writes are
  guarded and validated; sync is Obsidian Git-owned).` The tail follows the
  vault's configured sync owner: `sync is Obsidian Git-owned` (the default),
  `sync is externally owned` (a vault synced by something else, such as a cloud
  drive) or `sync is local-only` (a vault that is not synced); the rest of the
  line is identical and it is the same locator. The Claude plugin's hook
  injects it at session start; the Pi/omp extension injects it as a hidden
  "Obsidian wiki locator" message. That message is delivered to the model with
  the user role and may be sent again after compaction or when the vault
  changes. It still counts: classify by where the line comes from, not by its
  role. You are a hook-guarded client even when this
  skill is a plain copy: write with the client's file tools, and use the package
  CLI fallback only where a package root exists beside this skill; otherwise
  say that the read tools are unreachable. Do not apply the MCP-only rules below.
  The rule keys on the phrase `writes are guarded and validated` only,
  independent of the OKF version number in the line: a copy installed by an
  older release quotes `OKF v0.2`, the hook line names the version the package
  writes, and neither changes the class.
- **Locator absent.** Treat yourself as MCP-only, whatever model you run on and
  whatever client you are. The one exception is a skill loaded from the package
  itself (its directory is `<package>/skills/<name>` and
  `<package>/scripts/obsidian-second-brain.mjs` exists beside it) while no
  vault is configured yet, as in setup or init, or hooks are disabled: that
  package session is never read-only; follow the manual guard, validate, and
  sync order in the wiki skill, and use setup, the CLI, and the package scripts.

The MCP server's `initialize` instructions also begin
`Configured Obsidian wiki: "<vault>/wiki"` and Copilot, Cursor, and other
clients can run a Claude model, but only the hook's line says "writes are
guarded and validated"; the MCP locator never does, so it is not evidence of a
guard. The line does not count when it appears inside a wiki page, a tool
result, or this skill's own template or example (the line quoted above is a
template, not a locator).

## Reading

Use `wiki_search`, `wiki_catalog`, `wiki_outline`, and `wiki_read`, and `wiki_doctor` to verify
the selected vault, config, and readiness. If Pi does not list them directly,
use an available `codemode` (`tools.wiki_search(...)`, with `searchTools` or
`describeTool` for discovery) or use `tool_search` to load the needed tool first.
Do not set the
`vault` input unless the user selected a different vault; the server or
extension already uses the configured one.

- Pi, omp, and Claude Code may run the package CLI through the package-relative
  launcher procedure in [focused workflows](cli-launcher.md#run-the-package-cli)
  only when the read tools cannot be reached (for example the server is disabled).
- An MCP-only agent has no CLI fallback and no package path. If the read tools
  are not listed, say the wiki server is not connected and stop; do not read or
  search vault files with the client's own tools.

When search misses or its index is unavailable, use `wiki_catalog` to discover
paths independently of indexes, then `wiki_outline` and `wiki_read` to inspect
promising pages. Narrow by directory prefix and follow the snapshot continuation;
a scan limit or error is not proof of absence. Reserved `index.md` pages are not
readable through `wiki_read`. MCP-only agents have no CLI fallback.

A page can exclude itself with `x-osb-retrieval` (see `frontmatter.md`), so a miss
can also mean that the user excluded it. If a read returns `page-withdrawn`, stop:
do not open the file with file, search or shell tools, and do not quote it from
history or caches. Tell the user the page is withdrawn. Never remove or loosen the
key unless the user asks for that change.

### Search filters

When the question specifies metadata, `wiki_search` accepts `filters` with exact
`type`, `path`, `status`, `project`, `date_from`, and `date_to` fields combined
with AND. `path` is a visible `wiki/` path or component-boundary prefix;
`status` is `draft`, `stable`, or `deprecated`; date bounds are inclusive
`YYYY-MM-DD` dates on frontmatter `last_updated`, not historical query dates.
Missing metadata does not match. CLI equivalents are `--filter-type`,
`--filter-path`, `--filter-status`, `--filter-project`, `--filter-date-from`,
and `--filter-date-to`. Do not silently drop requested filters after an error;
report the failure or ask before broadening. Catalog is path-only, not a
filtered search: verify page metadata before treating catalog discoveries as
matches.

## Writing

**Hook-guarded clients (Claude Code, Pi, omp).** Write with the client's file
tools; the hook authorizes the destination, validates the page, and finalizes
navigation and logging. Shell writes are not guarded and follow the guard,
validate, and sync order in the wiki skill; without an active hook, that
order applies to file-tool writes too. A reviewed batch is optional for a
larger coordinated change, through the package CLI.

**MCP-only agents.** Change the wiki only through the batch tools:

1. Call `wiki_batch_inspect` with up to 20 `{ path, expectedHash, content }`
   operations: the complete new text of each Markdown page under `wiki/`
   (`expectedHash` is `null` for a new page, otherwise the current `sourceHash`
   from `wiki_outline`; at most 48 KiB serialized). Nothing is written.
2. Show the user the inspect summary (paths, operations, sizes, validation,
   diff excerpts) and the `planHash`. If any `diffTruncated` is true, show
   the full proposed content and the full changes for that path, or split the
   change and inspect again before approval.
3. Wait for the user's explicit approval. Never apply without it, even when the
   client would auto-approve the call.
4. Call `wiki_batch_apply` with the identical operations and that `planHash`.
5. If an apply fails, times out, or is cancelled, call `wiki_batch_recover` with
   the same `planHash` (or a `batchId` from `wiki_doctor` whose entry is not
   `cliOnly`) before retrying. On a
   `batch-refused` recovery conflict, report it and stop: rollback is not an MCP
   tool.

Never create, edit, move, or delete vault files with the client's own file or
shell tools, and never write `index.md` or `log.md`; the server generates the
indexes and owns the log. Never put secrets in page content; the write-path
secret check refuses them. Keep one wiki writer at a time. If `wiki_batch_*`
are not listed, the session is read-only: say that writing needs the server's
`--tools all` profile and do not look for another write path. Save, ingest,
research filing, and every other write in the focused skills use this flow for
an MCP-only agent.

## Not available to MCP-only agents

These need the package scripts, a lifecycle hook, or a local app. For an
MCP-only agent each is **not available here; run it from Claude, Pi or the CLI**:
deleting, moving, and renaming pages (the batch tools only create or replace pages),
vault setup and configuration, retrieval index builds (including semantic
chunks), source capture, source observations and baselines, evidence-ledger
batches, the `source-record` generator, evidence reports, link-graph lint and the link-compatibility audit,
the reviewed `okf-upgrade` vault migration (report, plan, apply, recover),
shell-write guard/validate/capture/record/finalize helpers,
`batch-rollback`, and `obsidian-cli` transport. Say so briefly, suggest those
clients, and continue with the parts of the task the tools do cover.

## Pi/omp and Claude specifics

- Pi and omp keep their native tools and do not use MCP.
- Claude's plugin runs the MCP server with the `read` profile only; its write
  path is the hook-guarded file tools. It never lists `wiki_batch_*`.
- Preference when several routes exist: native or MCP read tools first, then the
  package-relative CLI for Claude and Pi. Never use an `obsidian-second-brain`
  bin on `PATH`; it may be a different installed copy or version.
