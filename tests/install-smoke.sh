#!/usr/bin/env bash
set -euo pipefail

harness=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
repo=$(cd "${OSB_SMOKE_SOURCE:-$harness}" && pwd -P)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work/home"
export XDG_CONFIG_HOME="$work/xdg"
export OBSIDIAN_AGENT_CONFIG="$work/agent-config.json"
unset OBSIDIAN_VAULT_PATH WIKI_MIDDLEWARE_DIR
mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$work/vault" "$work/outside"

# Both package managers are redirected to temporary state; no user config is read/written.
export PI_CODING_AGENT_DIR="$work/pi-agent"
export CLAUDE_CONFIG_DIR="$work/claude"
pi install "$repo" --no-approve

python3 - "$PI_CODING_AGENT_DIR/settings.json" "$PI_CODING_AGENT_DIR" "$repo" <<'PY'
import json, pathlib, sys
settings = pathlib.Path(sys.argv[1])
agent_dir = pathlib.Path(sys.argv[2])
repo = pathlib.Path(sys.argv[3]).resolve()
data = json.loads(settings.read_text())
packages = data.get("packages", [])
assert len(packages) == 1, f"unexpected Pi package declarations: {packages!r}"
# Keep this lexical: macOS /var is a symlink to /private/var, and resolving
# before applying ../ components incorrectly redirects an otherwise valid path.
package = pathlib.Path(__import__("os").path.abspath(agent_dir / packages[0]))
assert package == repo, f"Pi package resolved to {package}, expected {repo}"
for resource in ("extensions/obsidian.ts", "hooks/obsidian-session.sh", "scripts/wiki_lifecycle.py", "agents/pi/wiki-vault.md", "agents/pi/nicobailon/wiki-vault.md"):
    assert (package / resource).is_file(), f"missing Pi-installed resource: {resource}"
for skill in ("wiki", "wiki-query", "wiki-save", "wiki-ingest", "wiki-research", "wiki-health"):
    assert (package / "skills" / skill / "SKILL.md").is_file(), f"missing Pi-discovered skill: {skill}"
manifest = json.loads((package / "package.json").read_text())
assert manifest["pi"]["skills"] == [f"./skills/{skill}" for skill in ("wiki", "wiki-query", "wiki-save", "wiki-ingest", "wiki-research", "wiki-health")]
print(f"Pi local package and resources verified: {package}")
PY

OSB_SMOKE_SOURCE="$repo" node "$harness/tests/npm-plugin.mjs" "$work" "$@"
IFS= read -r installed < "$work/claude-installed-path"

# The Claude-installed plugin declares its read-only MCP server from its own root;
# real Claude (when present) connects it and lists the four tools.
node "$harness/tests/claude-mcp-contract.mjs" "$installed"

# Startup from another cwd supplies a locator without touching the temporary vault.
config="$work/agent-config.json"
python3 - "$work/vault" >"$config" <<'PY'
import json, sys

print(json.dumps({"vaultPath": sys.argv[1]}))
PY
for hook in "$repo/hooks/obsidian-session.sh" "$installed/hooks/obsidian-session.sh"; do
  test -f "$hook"
  before=$(find "$work/vault" -mindepth 1 -print | sort)
  locator=$(cd "$work/outside" && OBSIDIAN_AGENT_CONFIG="$config" bash "$hook" start)
  [[ "$locator" == *"Configured Obsidian wiki:"* ]]
  denied=$(cd "$work/outside" && jq -cn --arg path "$work/vault/wiki/index.md" \
    '{tool_name:"Write",tool_input:{file_path:$path}}' | bash "$hook" prewrite)
  printf '%s\n' "$denied" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
  after=$(find "$work/vault" -mindepth 1 -print | sort)
  [[ "$before" == "$after" ]]
done
printf 'Cross-directory locator, no startup writes, and destination guard verified for source and installed Claude hooks.\n'

# Installed setup route: preview writes nothing, only the confirmed plan applies,
# and a repeat preview is a no-op. Uses an isolated config and disposable vault.
setup_vault="$work/setup vault ü"
setup_config="$work/setup-config.json"
setup_cli=(node "$installed/scripts/obsidian-second-brain.mjs" setup --vault "$setup_vault" --json)
preview=$(cd "$work/outside" && OBSIDIAN_AGENT_CONFIG="$setup_config" "${setup_cli[@]}")
[[ ! -e "$setup_vault" && ! -e "$setup_config" ]]
hash=$(printf '%s\n' "$preview" | jq -er '.planHash')
(cd "$work/outside" && OBSIDIAN_AGENT_CONFIG="$setup_config" "${setup_cli[@]}" --apply --confirm "$hash") | jq -e '.applied == true' >/dev/null
test -f "$setup_vault/wiki/quickstart.md"
[[ ! -e "$setup_config" && ! -e "$setup_vault/.git" ]]
(cd "$work/outside" && OBSIDIAN_AGENT_CONFIG="$setup_config" "${setup_cli[@]}") | jq -e '.plan.writes == [] and .plan.directories == []' >/dev/null
printf 'Installed setup preview, confirmed apply, and no-op repeat verified.\n'

# Installed connect route: the list view is read-only, lists exactly the registered adapters (none connected),
# prints both generic MCP profiles, and doctor reports them all absent with no manifest. The temporary HOME stays untouched.
home_before=$(find "$HOME" "$work/agent-config.json" -print 2>/dev/null | sort)
installed_real=$(cd "$installed" && pwd -P)
registered=$(cd "$installed/scripts" && python3 -B -c 'import importlib, json, connect_adapters; print(json.dumps([importlib.import_module(m).ADAPTER.name for m in connect_adapters.REGISTRY]))')
connect_out=$(cd "$work/outside" && node "$installed/scripts/obsidian-second-brain.mjs" connect --json)
printf '%s\n' "$connect_out" | jq -e --arg root "$installed_real" --argjson registered "$registered" '.mode == "list" and (.agents | map(.name)) == $registered and all(.agents[]; .state == "absent") and .genericSnippets.all.args[0] == ($root + "/scripts/obsidian-second-brain.mjs") and .genericSnippets.read.args[-1] == "read"' >/dev/null
(cd "$work/outside" && node "$installed/scripts/obsidian-second-brain.mjs" doctor --json) | jq -e --argjson registered "$registered" '(.connect.agents | keys) == ($registered | sort) and all(.connect.agents[]; .state == "absent") and .connect.manifest.exists == false' >/dev/null
[[ "$home_before" == "$(find "$HOME" "$work/agent-config.json" -print 2>/dev/null | sort)" ]]
printf 'Installed connect list, generic snippets, and read-only doctor connect section verified.\n'
