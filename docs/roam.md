# Pi Roam plugin

This package is also a plugin for [Pi Roam](https://github.com/earendil-works/pi/tree/main/apps/roam).
Pi Roam does not load Pi extensions or Pi packages, so install it there separately.
It uses the same configuration, vault, index and scripts as the other clients.

Pi Roam calls itself experimental. The plugin is tested with version 1.12.0 and
needs that version or a newer 1.x.

## Install

1. Set up a vault first ([setup](setup.md)). The plugin has no setup of its own.
2. Make sure that `python3` on the Pi Roam server's `PATH` is Python 3.12 or newer
   with the packages of `requirements.txt`, or set `PYTHON` for the server, or
   save an interpreter in the integration config
   ([which Python runs](setup.md#which-python-runs)).
3. Install the plugin:

   ```sh
   pi-roam plugin install npm:@soulwaxx/obsidian-second-brain
   ```

4. Ask an agent to call `wiki_doctor`, and check the vault it names.

A server that starts with a clean environment does not see your shell's
`OBSIDIAN_AGENT_CONFIG` or `OBSIDIAN_VAULT_PATH`. It then uses
`~/.config/obsidian-second-brain/properties.json`. To use a
[profile](setup.md#named-vault-profiles), set `OBSIDIAN_AGENT_PROFILE` for the
server; the plugin has no option for it. A missing or unusable profile, or a
contradiction with one of those two variables, refuses wiki writes. A relative value of either
variable means a path under the directory the server started in, not under a
conversation's directory, and a leading `~/` means the server's home.

Update with `pi-roam plugin update`. `pi-roam plugin off soulwaxx.wiki` turns the
plugin off, and `on` turns it on again.

## What agents get

- **Read tools:** `wiki_search`, `wiki_catalog`, `wiki_outline`, `wiki_read` and
  `wiki_doctor`, called from a code mode script. They answer exactly as in Pi.
- **The wiki's location and the six wiki skills**, in the system prompt.
- **Recall:** with [`features.autoRecall`](setup.md) on, a short block of page
  pointers is added to your message before the model sees it.
- **Checked writes:** before Roam's `write` and `edit` tools change a wiki page, the
  path guard and the secret check run. After the write the page is validated.
- **Navigation, log and search index**, updated when a run ends. If that fails, the
  agent is told once and can repair the page. Pages that a shell command changed are
  found and logged too, as in Claude Code.

If the checks cannot run, for example because Python is missing, `write` and `edit`
are refused.

## Limits

- **A plugin that is off or fails to load protects nothing.** Pi Roam carries on
  without it.
- **Only `write` and `edit` are checked.** Shell commands, terminals, other plugins'
  tools, MCP servers and your own edits are not. A shell command that names the wiki
  adds a warning.
- **The vault must be on the machine of the Pi Roam server.** An agent working on
  another machine can read the wiki and is told that it cannot write to it, but its
  file tools there are not checked or blocked. This matters if that machine can reach
  the vault, for example through a shared folder.
- **Another plugin can change a write after the check.** Pi Roam runs the hooks of
  plugins in the order they were installed.
- **One writer at a time.** After an agent has changed a wiki page, other agents,
  its own subagents included, cannot change wiki pages until its run ends and its
  pages are finalized. This is the same in Claude Code.
- **One vault per server**, the one in the configuration. A workspace cannot choose
  another.
- **The tools cannot be switched off one by one** in Pi Roam's settings.
- **Messages for you** about shell changes or a pending index go to the session
  worker's log, not to the page.
- **If a worker crashes just as a run ends**, that run's pages wait until the same
  conversation runs again.
- **After a worker restart**, pages that a shell command changed earlier in the same
  run may not be logged, and earlier messages lose their recall block.

## How it works

`plugin.json` and `src/worker.ts` are the whole plugin. The worker turns Roam's hooks
into the events that Claude Code sends and passes them to `hooks/wiki-session.sh`:

| Pi Roam | Event |
| --- | --- |
| system prompt section | `start` |
| `beforeRequest`, on a new user message | `recall` |
| `beforeTool` | `prewrite`, `finalize-read`, `bash-pre` |
| `afterTool` | `postwrite` |
| `onYield`, or `onRunEnd` for a run that ended without it | `stop` |

`node tests/roam-plugin.mjs` runs the plugin in a real Pi Roam test server with a
scripted model and a disposable vault. It needs an installed Pi Roam.
