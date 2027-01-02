# What each client can do

The tool list lives in one file, `scripts/wiki-tools.json`. The MCP server, the
Pi extension and the Pi Roam plugin read it, and a test compares it with this page and with the CLI's
commands.

## Tools

| Tool | CLI command | MCP `--tools` | Pi and Pi Roam |
| --- | --- | --- | --- |
| `wiki_search` | `search` | always | yes |
| `wiki_catalog` | `catalog` | always | yes |
| `wiki_outline` | `outline` | always | yes |
| `wiki_read` | `read` | always | yes |
| `wiki_doctor` | `doctor` | always | yes |
| `wiki_recall` | none | `all` or `recall` | no |
| `wiki_report` | `maintenance`, `evidence`, `changes since`, `changes list` | `reports` | no |
| `wiki_batch_inspect` | `batch-inspect` | `all` | no |
| `wiki_batch_apply` | `batch-apply` | `all` | no |
| `wiki_batch_recover` | `batch-recover` | `all` | no |
| `wiki_batch_rollback` | `batch-rollback` | `all` | no |

omp uses the Pi extension; this has not been checked live. The Claude Code plugin
starts the MCP server with `--tools read`. Clients with a shell can run every CLI
command.

## CLI only

These commands are not tools in any client.

| CLI command | Reason |
| --- | --- |
| `setup`, `index-adopt`, `connect` | Changes configuration or files outside the wiki. |
| `build` | Rebuilds package state for the whole vault; the user starts it. |
| `capture-inspect`, `capture-apply` | Reads files outside the vault. |
| `observe-inspect`, `observe-apply`, `baseline-inspect`, `baseline-apply`, `source-record` | Writes or prepares evidence-ledger records, which need their own reviewed plan. |
| `source-history`, `source-check`, `source-review`, `evidence-report` | Source review steps continue in CLI-only commands. |
| `changes create`, `changes delete` | Writes package state that only the user should create or remove. |
| `review` | Keeps an inbox of suggestions that only the user decides on. |
| `okf-upgrade` | Migrates many pages at once under its own plan. |
| `export` | Writes files outside the vault. |

## Vault selection

Every client selects one config with the same rule: a
[named profile](setup.md#named-vault-profiles) (`--profile` in the CLI and
`obsidian-second-brain mcp`, `OBSIDIAN_AGENT_PROFILE` everywhere), else
`OBSIDIAN_AGENT_CONFIG`, else the default config. Contradictory or unusable
selections are refused, and there is one active vault per session.

## What the client has to provide

An MCP server only answers calls. It cannot see a prompt, a file write or the end
of a run in the client. The package's hooks cover those in Claude Code, Pi and
[Pi Roam](roam.md), which has limits of its own:

- **Recall before each prompt:** Claude Code, Pi and Pi Roam can add it automatically
  (`features.autoRecall`). An MCP client has to call `wiki_recall` itself. The
  server's instructions ask for that, but nothing enforces it.
- **Checks on file writes:** Claude Code, Pi and Pi Roam check writes made with their file
  tools. An MCP client's own file tools are not checked. The server's instructions
  tell the agent to change the wiki only with the batch tools. To enforce that, deny
  the client's file and shell tools write access to the vault.
- **Navigation, log and search index after a change:** Claude Code, Pi and Pi Roam do this at
  the end of a run. Over MCP, `wiki_batch_apply` does it for its own pages.
