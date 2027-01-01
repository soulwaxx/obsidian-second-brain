#!/usr/bin/env bash
set -euo pipefail
trap 'rc=$?; printf "lifecycle check failed at line %s (exit %s)\n" "$LINENO" "$rc" >&2; exit "$rc"' ERR

hook=${1:?hook path required}
middleware=${2:?middleware path required}
hook=$(cd "$(dirname "$hook")" && pwd -P)/$(basename "$hook")
hooks_dir=$(dirname "$hook")
middleware=$(cd "$middleware" && pwd -P)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
vault=$work/vault
caller=$work/unrelated-repo
mkdir -p "$vault/wiki/topic" "$vault/.obsidian" "$caller"
printf '/.vault-meta/\n' >"$vault/.gitignore"
git -C "$vault" init -q
git -C "$vault" config user.name test
git -C "$vault" config user.email test@example.invalid
git -C "$vault" config core.excludesFile /dev/null
cat >"$vault/wiki/base.md" <<'EOF'
---
type: note
title: Base
last_updated: 2026-01-01
---
# Base
EOF
: >"$vault/wiki/log.md"
WIKI_MIDDLEWARE_DIR=$middleware python3 "$middleware/sync.py" "$vault" >/dev/null
git -C "$vault" add wiki .gitignore
git -C "$vault" commit -qm baseline
base_head=$(git -C "$vault" rev-parse HEAD)

TEST_SESSION=claude-fixture-session
TEST_TOOL_ID=
TEST_TOOL_COUNT=0
capture_with_prewrite() {
  local target=$1 result
  TEST_TOOL_COUNT=$((TEST_TOOL_COUNT + 1))
  TEST_TOOL_ID=claude-fixture-tool-$TEST_TOOL_COUNT
  result=$(cd "$caller" && jq -nc --arg p "$target" --arg session "$TEST_SESSION" --arg id "$TEST_TOOL_ID" '{session_id:$session,tool_use_id:$id,tool_name:"Write",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
  [ -z "$result" ]
}

postwrite_captured() {
  (cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" postwrite "$1" --owner "claude:$TEST_SESSION" --tool "$TEST_TOOL_ID")
}

stop_session() {
  (cd "$caller" && printf '{"session_id":"%s"}' "$TEST_SESSION" | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
}

# A caller outside the vault can create a page with original cwd semantics.
capture_with_prewrite "$vault/wiki/topic/new page.md"
cat >"$vault/wiki/topic/new page.md" <<'EOF'
---
type: note
title: New Page
last_updated: 2026-01-02
---
# New Page
EOF
postwrite_captured "$vault/wiki/topic/new page.md"
[ -f "$vault/.vault-meta/lifecycle/state.json" ]
[ "$(git -C "$vault" rev-parse HEAD)" = "$base_head" ]
[ -z "$(git -C "$vault" diff --cached --name-only)" ]
(cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize --owner "claude:$TEST_SESSION")
grep -Fq '[New Page](./new%20page.md)' "$vault/wiki/topic/index.md"
grep -Fq '**Creation**' "$vault/wiki/log.md"
[ "$(git -C "$vault" rev-parse HEAD)" = "$base_head" ]

# A different reader's Stop and navigation read cannot consume the writer's
# active prewrite snapshot; the read-only reader's Stop is clean, not blocked.
# Writer settlement retains Update classification.
capture_with_prewrite "$vault/wiki/topic/new page.md"
state_before_reader=$(cat "$vault/.vault-meta/lifecycle/state.json")
stop_result=$(cd "$caller" && printf '{"session_id":"%s","background_tasks":[{"id":"still-running"}],"session_crons":[]}' "$TEST_SESSION" | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
printf '%s' "$stop_result" | jq -e '.decision == "block" and (.reason | contains("deferred until they settle"))' >/dev/null
[ "$(cat "$vault/.vault-meta/lifecycle/state.json")" = "$state_before_reader" ]
stop_result=$(cd "$caller" && printf '%s' '{"session_id":"reader-fixture","background_tasks":[],"session_crons":[]}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
[ "$stop_result" = clean ]
[ "$(cat "$vault/.vault-meta/lifecycle/state.json")" = "$state_before_reader" ]
read_result=$(cd "$caller" && jq -nc --arg p "$vault/wiki/topic/index.md" '{session_id:"reader-fixture",tool_name:"Read",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize-read)
printf '%s' "$read_result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
[ "$(cat "$vault/.vault-meta/lifecycle/state.json")" = "$state_before_reader" ]
cat >"$vault/wiki/topic/new page.md" <<'EOF'
---
type: note
title: Updated New Page
last_updated: 2026-01-03
---
# Updated New Page
EOF
postwrite_captured "$vault/wiki/topic/new page.md"
(cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize --owner "claude:$TEST_SESSION")
grep -Fq '**Update**' "$vault/wiki/log.md"

# A foreign Claude reader cannot bypass writer ownership through a missing index.
mkdir -p "$vault/wiki/fresh"
capture_with_prewrite "$vault/wiki/fresh/first-page.md"
read_result=$(cd "$caller" && jq -nc --arg p "$vault/wiki/fresh/index.md" '{session_id:"fresh-reader",tool_name:"Read",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize-read)
printf '%s' "$read_result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
cat >"$vault/wiki/fresh/first-page.md" <<'EOF'
---
type: note
title: Fresh First Page
---
# Fresh First Page
EOF
postwrite_captured "$vault/wiki/fresh/first-page.md"
(cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize --owner "claude:$TEST_SESSION")
[ -f "$vault/wiki/fresh/index.md" ]
read_result=$(cd "$caller" && jq -nc --arg p "$vault/wiki/fresh/index.md" '{session_id:"fresh-reader",tool_name:"Read",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize-read)
[ "$read_result" = clean ]

# A background specialist's captures (claude:<session>:<agent>) are recovered by
# the parent session's settled Stop, never while background tasks still run.
specialist_page="$vault/wiki/topic/specialist.md"
specialist_input=$(jq -nc --arg p "$specialist_page" --arg session "$TEST_SESSION" '{session_id:$session,agent_id:"specialist-agent",tool_use_id:"specialist-tool",tool_name:"Write",tool_input:{file_path:$p}}')
result=$(cd "$caller" && printf '%s' "$specialist_input" | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
[ -z "$result" ]
cat >"$specialist_page" <<'EOF'
---
type: note
title: Specialist Page
---
# Specialist Page
EOF
result=$(cd "$caller" && printf '%s' "$specialist_input" | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" postwrite)
[ -z "$result" ]
jq -e --arg owner "claude:$TEST_SESSION:specialist-agent" '[.pending[].captures | has($owner)] | any' "$vault/.vault-meta/lifecycle/state.json" >/dev/null
specialist_state=$(cat "$vault/.vault-meta/lifecycle/state.json")
stop_result=$(cd "$caller" && printf '{"session_id":"%s","background_tasks":[{"id":"specialist"}],"session_crons":[]}' "$TEST_SESSION" | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
printf '%s' "$stop_result" | jq -e '.decision == "block" and (.reason | contains("deferred until they settle"))' >/dev/null
[ "$(cat "$vault/.vault-meta/lifecycle/state.json")" = "$specialist_state" ]
if grep -Fq '(./topic/specialist.md)' "$vault/wiki/log.md"; then
  echo 'parent Stop finalized a running background specialist batch' >&2; exit 1
fi
stop_result=$(cd "$caller" && printf '{"session_id":"%s","background_tasks":[],"session_crons":[]}' "$TEST_SESSION" | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
if printf '%s' "$stop_result" | grep -Fq '"decision"'; then
  echo "parent Stop blocked its settled background specialist batch: $stop_result" >&2; exit 1
fi
jq -e '.pending == {}' "$vault/.vault-meta/lifecycle/state.json" >/dev/null
grep -F '**Creation**' "$vault/wiki/log.md" | grep -Fq '(./topic/specialist.md)'
grep -Fq '(./specialist.md)' "$vault/wiki/topic/index.md"

# Reserved files at any depth/case, traversal, vault settings/source, and unsafe symlinks are denied.
for target in "$vault/wiki/index.md" "$vault/wiki/topic/INDEX.MD" "$vault/wiki/topic/Log.md" \
  "$vault/.raw/secret" "$vault/.obsidian/app.json" "$vault/.vault-meta/cache" "$vault/.git/config" \
  "$vault/wiki/../outside.md"; do
  if (cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" guard "$target") >/dev/null 2>&1; then
    echo "protected destination accepted: $target" >&2; exit 1
  fi
done
# Case-equivalent spellings are protected on case-insensitive filesystems,
# while unrelated case-distinct paths remain ordinary paths on Linux.
wiki_alias="$vault/WIKI"
if [ "$wiki_alias" -ef "$vault/wiki" ]; then
  result=$(cd "$caller" && jq -nc --arg p "$wiki_alias/index.md" '{session_id:"case-alias",tool_name:"Write",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
  printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
fi
vault_alias="$work/VAULT"
if [ "$vault_alias" -ef "$vault" ]; then
  result=$(cd "$caller" && jq -nc --arg p "$vault_alias/wiki/index.md" '{session_id:"vault-prefix-alias",tool_name:"Write",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
  printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
  result=$(cd "$caller" && jq -nc --arg p "$vault_alias/wiki/topic/ordinary-alias.md" '{session_id:"vault-prefix-alias-page",tool_name:"Write",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
  printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
  capture_with_prewrite "$vault/wiki/topic/new page.md"
  result=$(cd "$caller" && jq -nc --arg p "$vault_alias/wiki/topic/index.md" '{session_id:"case-alias-reader",tool_name:"Read",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize-read)
  printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
  postwrite_captured "$vault/wiki/topic/new page.md"
  (cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize --owner "claude:$TEST_SESSION")
fi
mkdir -p "$work/outside"
ln -s "$work/outside" "$vault/wiki/escape"
if (cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" guard "$vault/wiki/escape/new.md") >/dev/null 2>&1; then
  echo 'unsafe wiki symlink accepted' >&2; exit 1
fi
printf 'ordinary repository write\n' >"$caller/code.py"
(cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" guard code.py)

# Claude's installed hook contract includes clear/compact SessionStart reasons;
# each invocation resolves the current configured vault instead of stale state.
jq -e '.hooks.SessionStart[0].matcher | split("|") | (index("startup") != null and index("resume") != null and index("clear") != null and index("compact") != null)' "$hooks_dir/hooks.json" >/dev/null
second_vault=$work/reselected-vault
mkdir -p "$second_vault/wiki"
printf '# Reselected Wiki\n' >"$second_vault/wiki/page.md"
properties=$work/reselected-properties.json
printf '{"vaultPath":"%s"}\n' "$vault" >"$properties"
output=$(cd "$caller" && OBSIDIAN_AGENT_CONFIG=$properties WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" start 2>/dev/null)
printf '%s' "$output" | grep -F "$vault/wiki" >/dev/null
# Without the retrievalRefresh self-heal, startup writes nothing at all.
printf '{"vaultPath":"%s","features":{"retrievalRefresh":false}}\n' "$second_vault" >"$properties"
output=$(cd "$caller" && OBSIDIAN_AGENT_CONFIG=$properties WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" start 2>/dev/null)
printf '%s' "$output" | grep -F "$second_vault/wiki" >/dev/null
[ ! -e "$second_vault/.vault-meta" ]

# Invalid changed writes stay pending; later repair allows one coherent publication.
capture_with_prewrite "$vault/wiki/topic/invalid.md"
cat >"$vault/wiki/topic/invalid.md" <<'EOF'
# missing frontmatter
EOF
if postwrite_captured "$vault/wiki/topic/invalid.md" >/dev/null 2>&1; then
  echo 'invalid changed page accepted' >&2; exit 1
fi
hook_result=$(cd "$caller" && jq -nc --arg p "$vault/wiki/topic/invalid.md" --arg session "$TEST_SESSION" --arg id "$TEST_TOOL_ID" '{session_id:$session,tool_use_id:$id,tool_name:"Write",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" postwrite)
printf '%s' "$hook_result" | jq -e '.hookSpecificOutput.hookEventName == "PostToolUse" and (.hookSpecificOutput.additionalContext | contains("not finalized") and contains("retained for repair"))' >/dev/null
index_before=$(shasum -a 256 "$vault/wiki/index.md" | awk '{print $1}')
if (cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize --owner "claude:$TEST_SESSION") >/dev/null 2>&1; then
  echo 'invalid batch finalized' >&2; exit 1
fi
stop_result=$(cd "$caller" && printf '{"session_id":"%s","background_tasks":[],"session_crons":[],"stop_hook_active":false}' "$TEST_SESSION" | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
printf '%s' "$stop_result" | jq -e '.decision == "block" and (.reason | contains("retained"))' >/dev/null
invalid_bytes=$(cat "$vault/wiki/topic/invalid.md")
invalid_state=$(cat "$vault/.vault-meta/lifecycle/state.json")
for attempt in 1 2; do
  stop_result=$(cd "$caller" && printf '{"session_id":"%s","background_tasks":[],"session_crons":[],"stop_hook_active":true}' "$TEST_SESSION" | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
  printf '%s' "$stop_result" | jq -e '(.decision // "") != "block" and (.systemMessage | contains("remains unresolved") and contains("retained") and contains("not finalized"))' >/dev/null
  [ "$(cat "$vault/wiki/topic/invalid.md")" = "$invalid_bytes" ]
  [ "$(cat "$vault/.vault-meta/lifecycle/state.json")" = "$invalid_state" ]
done
read_result=$(cd "$caller" && jq -nc --arg p "$vault/wiki/topic/index.md" --arg session "$TEST_SESSION" '{session_id:$session,tool_name:"Read",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize-read)
printf '%s' "$read_result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
read_result=$(cd "$caller" && jq -nc --arg p "$caller/code.py" --arg session "$TEST_SESSION" '{session_id:$session,tool_name:"Read",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize-read)
[ -z "$read_result" ]
[ "$(shasum -a 256 "$vault/wiki/index.md" | awk '{print $1}')" = "$index_before" ]
cat >"$vault/wiki/topic/invalid.md" <<'EOF'
---
type: note
title: Repaired
---
# Repaired
EOF
postwrite_captured "$vault/wiki/topic/invalid.md"
stop_session
grep -Fq '[Repaired](./invalid.md)' "$vault/wiki/topic/index.md"

# No-op and retry do not duplicate log entries; unrelated Git state is untouched.
cat >"$vault/unrelated.txt" <<'EOF'
base
EOF
git -C "$vault" add unrelated.txt
git -C "$vault" commit -qm external
printf 'dirty unrelated\n' >>"$vault/unrelated.txt"
git -C "$vault" add unrelated.txt
staged_before=$(git -C "$vault" diff --cached --name-only)
stop_session
[ "$(git -C "$vault" diff --cached --name-only)" = "$staged_before" ]
[ "$(git -C "$vault" status --porcelain -- unrelated.txt | cut -c 4-)" = unrelated.txt ]
[ "$(grep -Fc '(./topic/invalid.md)' "$vault/wiki/log.md")" -eq 1 ]

# Removed feature names fail closed, including null, without writing or touching Git.
for feature in autoCommit toc; do
  properties=$work/removed-feature.json
  printf '{"vaultPath":"%s","features":{"%s":null,"guard":true}}\n' "$vault" "$feature" >"$properties"
  staged_before=$(git -C "$vault" diff --cached --name-only)
  head_before=$(git -C "$vault" rev-parse HEAD)
  result=$(cd "$caller" && jq -nc --arg p "$vault/wiki/topic/removed.md" --arg session "$TEST_SESSION" '{session_id:$session,tool_use_id:"removed",tool_name:"Write",tool_input:{file_path:$p}}' | OBSIDIAN_AGENT_CONFIG=$properties OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
  printf '%s' "$result" | grep -F 'deny' >/dev/null
  printf '%s' "$result" | grep -F "Do not edit $properties by hand" >/dev/null
  [ ! -e "$vault/wiki/topic/removed.md" ]
  [ "$(git -C "$vault" diff --cached --name-only)" = "$staged_before" ]
  [ "$(git -C "$vault" rev-parse HEAD)" = "$head_before" ]
done

# Startup is a locator-only operation from an unrelated cwd.
head_before=$(git -C "$vault" rev-parse HEAD)
output=$(cd "$caller" && OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" start 2>"$work/start-warning")
printf '%s' "$output" | grep -F "$vault/wiki" >/dev/null
printf '%s' "$output" | grep -F 'Selected Obsidian integration config:' >/dev/null
[ "$(git -C "$vault" rev-parse HEAD)" = "$head_before" ]

# Unrelated read-only startup/shutdown in a no-Git vault must not create runtime state.
plain=$work/plain-vault
mkdir -p "$plain/wiki"
printf '# Plain Wiki\n' >"$plain/wiki/page.md"
plain_properties=$work/plain-properties.json
printf '{"vaultPath":"%s","features":{"retrievalRefresh":false}}\n' "$plain" >"$plain_properties"
(cd "$caller" && OBSIDIAN_AGENT_CONFIG=$plain_properties WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" start >/dev/null 2>"$work/plain-start-warning")
(cd "$caller" && OBSIDIAN_AGENT_CONFIG=$plain_properties WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
[ ! -e "$plain/.vault-meta" ]
[ ! -e "$plain/.git" ]
# With the default self-heal, startup and shutdown write only the derived BM25 cache:
# no lifecycle state, no navigation, no log, no page change, no Git.
plain_pages=$(cd "$plain" && find . -path ./.vault-meta -prune -o -type f -exec shasum {} + | sort)
(cd "$caller" && OBSIDIAN_AGENT_CONFIG=$work/missing.json OBSIDIAN_VAULT_PATH=$plain WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" start >/dev/null 2>"$work/plain-start-warning")
(cd "$caller" && OBSIDIAN_VAULT_PATH=$plain WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
[ -f "$plain/.vault-meta/retrieval/bm25.json" ]
[ "$(find "$plain/.vault-meta" -type f | grep -vc '/retrieval/')" = 0 ]
[ "$(cd "$plain" && find . -path ./.vault-meta -prune -o -type f -exec shasum {} + | sort)" = "$plain_pages" ]
[ ! -e "$plain/.git" ]
rm -rf "$plain/.vault-meta"
# Read-only Stop/SubagentStop with tasks or crons must not invent pending work.
for event in Stop SubagentStop; do
  for activity in background_tasks session_crons; do
    result=$(cd "$caller" && jq -nc --arg event "$event" --arg activity "$activity" '{session_id:"readonly-background",agent_id:"reader",hook_event_name:$event,($activity):[{id:"running"}]}' | OBSIDIAN_VAULT_PATH=$plain WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
    [ -z "$result" ]
    [ ! -e "$plain/.vault-meta" ]
    # Also exercise an existing, empty state without creating a lock or retry.
    state_before=$(cat "$vault/.vault-meta/lifecycle/state.json")
    result=$(cd "$caller" && jq -nc --arg event "$event" --arg activity "$activity" '{session_id:"readonly-background",agent_id:"reader",hook_event_name:$event,($activity):[{id:"running"}]}' | OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
    [ -z "$result" ]
    [ "$(cat "$vault/.vault-meta/lifecycle/state.json")" = "$state_before" ]
  done
done
# Pending content/retrieval and unreadable state still defer through both hooks.
deferred=$work/deferred-vault
mkdir -p "$deferred/wiki" "$deferred/.vault-meta/lifecycle"
deferred=$(cd "$deferred" && pwd -P)
for event in Stop SubagentStop; do
  for obligation in content retrieval malformed; do
    case "$obligation" in
      content) jq -nc --arg vault "$deferred" '{version:1,vault:$vault,pending:{"wiki/writer.md":{captures:{"claude:writer":{tool:"active"}}}}}' ;;
      retrieval) jq -nc --arg vault "$deferred" '{version:1,vault:$vault,pending:{},retrieval:{owner:"claude:writer",token:"retry"}}' ;;
      malformed) printf '[]\n' ;;
    esac >"$deferred/.vault-meta/lifecycle/state.json"
    state_before=$(cat "$deferred/.vault-meta/lifecycle/state.json")
    result=$(cd "$caller" && jq -nc --arg event "$event" '{session_id:"writer",hook_event_name:$event,background_tasks:[{id:"running"}]}' | OBSIDIAN_VAULT_PATH=$deferred WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
    printf '%s' "$result" | jq -e '.decision == "block"' >/dev/null
    if [ "$obligation" = malformed ]; then
      printf '%s' "$result" | jq -e '.reason | contains("incompatible")' >/dev/null
    else
      printf '%s' "$result" | jq -e '.reason | contains("deferred until they settle")' >/dev/null
    fi
    [ "$(cat "$deferred/.vault-meta/lifecycle/state.json")" = "$state_before" ]
    [ ! -e "$deferred/.vault-meta/lifecycle/finalize.lock" ]
    [ ! -e "$deferred/wiki/index.md" ]
    [ ! -e "$deferred/wiki/log.md" ]
  done
done
plain_without_wiki=$work/selected-vault-without-wiki
mkdir -p "$plain_without_wiki"
result=$(cd "$caller" && printf '%s' '{"tool_name":"Write","tool_input":{"file_path":"code.py"}}' | OBSIDIAN_VAULT_PATH=$plain_without_wiki WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
[ -z "$result" ]
[ ! -e "$plain_without_wiki/.vault-meta" ]

# Malformed integration config blocks selected wiki writes but not unrelated repo writes.
properties=$work/bad-properties.json
printf '{"vaultPath":"%s","features":{"guard":"bad"}}\n' "$vault" >"$properties"
result=$(cd "$caller" && printf '%s' '{"tool_name":"Write","tool_input":{"file_path":"code.py"}}' | OBSIDIAN_AGENT_CONFIG=$properties OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
[ -z "$result" ]
result=$(cd "$caller" && printf '%s' "{\"tool_name\":\"Write\",\"tool_input\":{\"file_path\":\"$vault/wiki/base.md\"}}" | OBSIDIAN_AGENT_CONFIG=$properties OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
for active in false true true; do
  stop_result=$(cd "$caller" && printf '{"session_id":"config-failure","stop_hook_active":%s,"background_tasks":[],"session_crons":[]}' "$active" | OBSIDIAN_AGENT_CONFIG=$properties OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" stop)
  if [ "$active" = false ]; then
    printf '%s' "$stop_result" | jq -e '.decision == "block" and (.reason | contains("invalid"))' >/dev/null
  else
    printf '%s' "$stop_result" | jq -e '(.decision // "") != "block" and (.systemMessage | contains("remains unresolved") and contains("invalid") and contains("not finalized"))' >/dev/null
  fi
done
read_result=$(cd "$caller" && jq -nc --arg p "$caller/code.py" '{tool_name:"Read",tool_input:{file_path:$p}}' | OBSIDIAN_AGENT_CONFIG=$properties OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize-read)
[ -z "$read_result" ]
read_result=$(cd "$caller" && jq -nc --arg p "$vault/wiki/index.md" '{tool_name:"Read",tool_input:{file_path:$p}}' | OBSIDIAN_AGENT_CONFIG=$properties OBSIDIAN_VAULT_PATH=$vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" finalize-read)
printf '%s' "$read_result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
printf '{invalid json\\n' >"$work/unparseable-properties.json"
result=$(cd "$caller" && printf '%s' '{"tool_name":"Write","tool_input":{"file_path":"code.py"}}' | OBSIDIAN_AGENT_CONFIG=$work/unparseable-properties.json WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite 2>/dev/null)
[ -z "$result" ]

# Unsafe state storage blocks selected wiki writes with an explicit hook denial,
# while an ordinary caller-repository write remains unaffected.
broken_state_vault=$work/broken-state-vault
mkdir -p "$broken_state_vault/wiki" "$work/external-state"
ln -s "$work/external-state" "$broken_state_vault/.vault-meta"
result=$(cd "$caller" && jq -nc --arg p "$broken_state_vault/wiki/new.md" --arg session "$TEST_SESSION" --arg id broken-state '{session_id:$session,tool_use_id:$id,tool_name:"Write",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$broken_state_vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | contains("prewrite state could not be captured"))' >/dev/null
result=$(cd "$caller" && jq -nc --arg p "$caller/code.py" '{tool_name:"Write",tool_input:{file_path:$p}}' | OBSIDIAN_VAULT_PATH=$broken_state_vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
[ -z "$result" ]
[ -z "$(find "$work/external-state" -mindepth 1 -print -quit)" ]

# Likely secrets are refused before any wiki bytes change, independent of the guard feature.
# Synthetic values are assembled at runtime so no credential-shaped literal is committed.
secret_vault=$work/secret-vault
mkdir -p "$secret_vault/wiki/topic"
secret_token="gh""p_aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jK5"
secret_page=$secret_vault/wiki/topic/secret-page.md
secret_prewrite() {
  local tool=$1 input=$2 target=${3:-$secret_page}
  (cd "$caller" && jq -nc --arg p "$target" --arg id "secret-$RANDOM" --arg tool "$tool" --argjson input "$input" '{session_id:"secret-session",tool_use_id:$id,tool_name:$tool,tool_input:({file_path:$p,notebook_path:$p}+$input)}' | OBSIDIAN_AGENT_CONFIG=${SECRET_CONFIG:-$work/none.json} OBSIDIAN_VAULT_PATH=$secret_vault WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" prewrite)
}
printf '%s\n' '---' 'type: note' '---' 'body' >"$secret_page"
secret_before=$(cat "$secret_page")
for case in \
  'Write|{"content":"---\ntype: note\n---\nkey '"$secret_token"'\n"}' \
  'Edit|{"old_string":"body","new_string":"key '"$secret_token"'"}' \
  'MultiEdit|{"edits":[{"old_string":"body","new_string":"fine"},{"old_string":"fine","new_string":"key '"$secret_token"'"}]}' \
  'NotebookEdit|{"new_source":"key '"$secret_token"'"}'; do
  result=$(secret_prewrite "${case%%|*}" "${case#*|}")
  printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | contains("GitHub token") and contains("secret-page.md"))' >/dev/null
  case "$result" in *"$secret_token"*) echo "secret value echoed" >&2; exit 1 ;; esac
done
[ "$(cat "$secret_page")" = "$secret_before" ]
[ ! -e "$secret_vault/.vault-meta" ]
result=$(secret_prewrite Write '{"content":"---\ntype: note\n---\napi_key=<your-key>\n"}')
[ -z "$result" ]
result=$(secret_prewrite Write '{"content":"---\ntype: note\nsecretScan: allow\n---\nformat '"$secret_token"'\n"}')
[ -z "$result" ]
result=$(secret_prewrite Write '{"content":"key '"$secret_token"'\n"}' "$caller/code.py")
[ -z "$result" ]
SECRET_CONFIG=$work/secret-guard-off.json
printf '{"vaultPath":"%s","features":{"guard":false}}\n' "$secret_vault" >"$SECRET_CONFIG"
result=$(secret_prewrite Write '{"content":"---\ntype: note\n---\nkey '"$secret_token"'\n"}')
printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
# A case-different wiki/ spelling is still the wiki, even without the guard feature.
result=$(secret_prewrite Write '{"content":"---\ntype: note\n---\nkey '"$secret_token"'\n"}' "$secret_vault/WIKI/topic/alias.md")
printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | contains("GitHub token"))' >/dev/null
result=$(secret_prewrite Edit '{"old_string":"x","new_string":"key '"$secret_token"'"}' "$secret_vault/Wiki/alias.md")
printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny"' >/dev/null
unset SECRET_CONFIG
# Replacing a placeholder value in place is judged against the page's current text.
printf '%s\n' '---' 'type: note' '---' 'api_key = <your-key>' >"$secret_page"
secret_before=$(cat "$secret_page")
result=$(secret_prewrite Edit '{"old_string":"<your-key>","new_string":"abc123def456ghi789"}')
printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | contains("credential assignment"))' >/dev/null
case "$result" in *abc123def456ghi789*) echo "secret value echoed" >&2; exit 1 ;; esac
[ "$(cat "$secret_page")" = "$secret_before" ]
# A Unicode-normalization alias of the vault path (APFS) is the same wiki; identity, not spelling, decides.
nfc_name=$(printf 'Caf\303\251')
nfd_name=$(printf 'Cafe\314\201')
mkdir -p "$work/unicode/$nfc_name/wiki/topic"
if [ -d "$work/unicode/$nfd_name" ]; then
  alias_vault=$secret_vault
  secret_vault=$work/unicode/$nfc_name
  result=$(secret_prewrite Write '{"content":"---\ntype: note\n---\nkey '"$secret_token"'\n"}' "$work/unicode/$nfd_name/wiki/topic/alias.md")
  printf '%s' "$result" | jq -e '.hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | contains("GitHub token"))' >/dev/null
  secret_vault=$alias_vault
fi

# --- Out-of-band wiki changes (shell commands) -----------------------------------------------
# Run-scoped detection: before the run's first Bash command a page-hash snapshot is stored under
# .vault-meta/lifecycle/; at Stop only pages that differ from it and were not captured by
# write/edit are finalized and logged (inside the locked finalize, before the BM25 rebuild), then
# the snapshot is deleted. A run without Bash has no snapshot and attributes nothing.
oob=$work/oob-vault
mkdir -p "$oob/wiki/topic"
git -C "$oob" init -q
printf '/.vault-meta/\n' >"$oob/.gitignore"
# `! cmd` does not stop a `set -e` script, so negative assertions go through this.
refute() { if "$@" >/dev/null 2>&1; then echo "unexpected success: $*" >&2; exit 1; fi; }
oob_note() { printf -- '---\ntype: note\ntitle: %s\n---\n# %s\n\n%s\n' "$1" "$1" "${2:-}"; }
oob_note Known alpha >"$oob/wiki/topic/known.md"
oob_note Stable beta >"$oob/wiki/topic/stable.md"
oob_note A gamma >"$oob/wiki/topic/a.md"
WIKI_MIDDLEWARE_DIR=$middleware python3 "$middleware/sync.py" "$oob" >/dev/null
python3 "$hooks_dir/../scripts/bm25-index.py" build --vault "$oob" >/dev/null
oob_config=$work/oob-properties.json
printf '{"vaultPath":"%s"}\n' "$oob" >"$oob_config"
oob_hook() {
  (cd "$caller" && OBSIDIAN_AGENT_CONFIG=$oob_config WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" "$@")
}
# oob_stop [stop_hook_active] [event] [session] [agent]
oob_stop() {
  jq -nc --argjson active "${1:-false}" --arg event "${2:-Stop}" --arg session "${3:-oob-session}" --arg agent "${4:-}" \
    '{session_id:$session,hook_event_name:$event,stop_hook_active:$active,background_tasks:[],session_crons:[]} + (if $agent == "" then {} else {agent_id:$agent} end)' | oob_hook stop
}
# oob_bash COMMAND [session] [agent]: the Claude PreToolUse Bash hook
oob_bash() {
  jq -nc --arg command "$1" --arg session "${2:-oob-session}" --arg agent "${3:-}" \
    '{session_id:$session,hook_event_name:"PreToolUse",tool_name:"Bash",cwd:"/tmp",tool_input:{command:$command}} + (if $agent == "" then {} else {agent_id:$agent} end)' | oob_hook bash-pre
}
oob_snapshot() { printf '%s/.vault-meta/lifecycle/oob-claude_%s.json' "$oob" "${1:-oob-session}"; }
# oob_edit SESSION PAGE CONTENT: an Edit-tool change (prewrite capture, write, postwrite record)
oob_tools=0
oob_edit() {
  local session=$1 target=$2 id
  oob_tools=$((oob_tools + 1))
  id=oob-tool-$oob_tools
  jq -nc --arg s "$session" --arg id "$id" --arg p "$target" '{session_id:$s,tool_use_id:$id,tool_name:"Edit",tool_input:{file_path:$p}}' | oob_hook prewrite
  printf '%s' "$3" >"$target"
  jq -nc --arg s "$session" --arg id "$id" --arg p "$target" '{session_id:$s,tool_use_id:$id,tool_name:"Edit",tool_input:{file_path:$p}}' | oob_hook postwrite >/dev/null
}
oob_pending() { jq '.pending | length' "$oob/.vault-meta/lifecycle/state.json"; }
parser_only=$work/parser-only-bin
mkdir -p "$parser_only"
printf '#!/bin/sh\nprintf "%%s\\n" "$*" >>"%s/python-calls"\nexec "%s" "$@"\n' "$work" "$(command -v python3)" >"$parser_only/python3"
chmod +x "$parser_only/python3"
assert_parser_only() {
  [ "$(wc -l <"$work/python-calls")" -eq 1 ]
  grep -Fq "hook_json.py $1 " "$work/python-calls"
  rm "$work/python-calls"
}

# A run without a Bash command has no snapshot: nothing is attributed, even if a page changed behind its back.
[ "$(oob_stop)" = clean ]
[ ! -e "$oob/.vault-meta/lifecycle/state.json" ]
oob_note Between "made in the Obsidian app" >"$oob/wiki/topic/between.md"
[ "$(oob_stop)" = clean ]
[ ! -e "$oob/wiki/log.md" ] || refute grep -Fq between "$oob/wiki/log.md"
# The first Bash command takes the snapshot (existing pages only: it includes the edit above); later ones do not retake it.
[ -z "$(oob_bash 'ls -la')" ]
snapshot=$(oob_snapshot)
jq -e '.owner == "claude:oob-session" and (.pages | has("wiki/topic/known.md") and has("wiki/topic/between.md"))' "$snapshot" >/dev/null
oob_note "Shell Page" "written by cat" >"$oob/wiki/topic/shell page.md"
printf -- '\nappended by sed\n' >>"$oob/wiki/topic/known.md"
rm "$oob/wiki/topic/stable.md"
[ -z "$(oob_bash 'echo again')" ]
jq -e '(.pages | has("wiki/topic/shell page.md") | not) and (.pages | has("wiki/topic/stable.md"))' "$snapshot" >/dev/null
# Once a snapshot exists a command that does not name wiki/ runs only the lightweight event parser.
result=$(jq -nc '{session_id:"oob-session",tool_name:"Bash",tool_input:{command:"ls -la"}}' | PATH=$parser_only:$PATH OBSIDIAN_AGENT_CONFIG=$oob_config bash "$hook" bash-pre)
[ -z "$result" ]
assert_parser_only bash-pre
# Stop finalizes what the run's shell commands changed, not the earlier edit, and drops the snapshot.
result=$(oob_stop)
printf '%s' "$result" | jq -e '(.decision // "") != "block" and (.hookSpecificOutput // null) == null and (.systemMessage | contains("1 updated, 1 created, 1 removed") and contains("topic/shell page.md") and (contains("between") | not))' >/dev/null
[ ! -e "$snapshot" ]
grep -Fq '[Shell Page](./shell%20page.md)' "$oob/wiki/topic/index.md"
refute grep -Fq 'stable.md' "$oob/wiki/topic/index.md"
grep -F '**Creation**' "$oob/wiki/log.md" | grep -Fq '(./topic/shell%20page.md)'
grep -F '**Update**' "$oob/wiki/log.md" | grep -Fq '(./topic/known.md)'
grep -F '**Deletion**' "$oob/wiki/log.md" | grep -Fq 'stable'
refute grep -Fq between "$oob/wiki/log.md"
[ "$(oob_pending)" = 0 ]
jq -e '.sourceHashes | has("wiki/topic/shell page.md") and has("wiki/topic/between.md")' "$oob/.vault-meta/retrieval/bm25.json" >/dev/null
oob_log_hash=$(shasum "$oob/wiki/log.md")
[ "$(oob_stop)" = clean ]
[ "$(shasum "$oob/wiki/log.md")" = "$oob_log_hash" ]
[ -z "$(git -C "$oob" diff --cached --name-only)" ]
refute git -C "$oob" rev-parse HEAD >/dev/null 2>&1

# H1: an Edit-tool change and a python-written page with a secret in one run are finalized in one batch
# (the old flow published the captured page, rebuilt BM25, and lost the other page). The secret is reported
# without its value, and the next Stop is clean.
oob_secret="gh""p_aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bD1fH3jK5"
[ -z "$(oob_bash 'python3 gen.py' h1-session)" ]
oob_edit h1-session "$oob/wiki/topic/a.md" "$(oob_note A "edited with the Edit tool")"
python3 - "$oob/wiki/topic/b.md" "$oob_secret" <<'PY'
import sys
path, secret = sys.argv[1:]
open(path, "w", encoding="utf-8").write(f"---\ntype: note\ntitle: B\n---\n# B\n\nkey {secret}\n")
PY
result=$(oob_stop false Stop h1-session)
printf '%s' "$result" | jq -e '(.systemMessage | contains("1 created") and contains("wiki/topic/b.md") and contains("Likely secret")) and (.hookSpecificOutput.hookEventName == "Stop") and (.hookSpecificOutput.additionalContext | contains("topic/b.md") and contains("GitHub token") and contains("could not be refused"))' >/dev/null
case "$result" in *"$oob_secret"*) echo "secret value echoed by out-of-band report" >&2; exit 1 ;; esac
grep -F '**Update**' "$oob/wiki/log.md" | grep -Fq '(./topic/a.md)'
grep -F '**Creation**' "$oob/wiki/log.md" | grep -Fq '(./topic/b.md)'
grep -Fq '[B](./b.md)' "$oob/wiki/topic/index.md"
[ "$(oob_pending)" = 0 ]
jq -e '.sourceHashes | has("wiki/topic/b.md")' "$oob/.vault-meta/retrieval/bm25.json" >/dev/null
[ "$(oob_stop false Stop h1-session)" = clean ]
# The same run again with a re-entrant Stop (stop_hook_active): the secret is only shown to the user, so Claude cannot loop.
[ -z "$(oob_bash 'python3 gen2.py' h1b-session)" ]
oob_note Leaky2 "key $oob_secret" >"$oob/wiki/topic/leaky2.md"
result=$(oob_stop true Stop h1b-session)
printf '%s' "$result" | jq -e '(.hookSpecificOutput // null) == null and (.decision // "") != "block" and (.systemMessage | contains("GitHub token") and contains("Likely secret"))' >/dev/null
grep -F '**Creation**' "$oob/wiki/log.md" | grep -Fq '(./topic/leaky2.md)'
# A captured page that was already finalized mid-run (a navigation read finalizes it) is not reported again.
[ -z "$(oob_bash 'true' mid-session)" ]
oob_edit mid-session "$oob/wiki/topic/a.md" "$(oob_note A "edited before the navigation read")"
[ "$(oob_hook finalize --owner claude:mid-session)" = synced ]
[ "$(oob_stop false Stop mid-session)" = clean ]
[ ! -e "$(oob_snapshot mid-session)" ]

# M4: invalid out-of-band pages are reported through systemMessage only (additionalContext would make
# Claude continue); valid pages in the same run are still finalized; nothing is retried or blocked.
[ -z "$(oob_bash 'true' inv-session)" ]
oob_note "Valid Shell" >"$oob/wiki/topic/valid-shell.md"
printf '# no frontmatter\n' >"$oob/wiki/topic/invalid-shell.md"
result=$(oob_stop false Stop inv-session)
printf '%s' "$result" | jq -e '(has("hookSpecificOutput") | not) and (has("decision") | not) and (.systemMessage | contains("1 created") and contains("valid-shell.md") and contains("invalid-shell.md") and contains("fail validation"))' >/dev/null
grep -Fq 'valid-shell.md' "$oob/wiki/topic/index.md"
refute grep -Fq 'invalid-shell.md' "$oob/wiki/log.md"
[ "$(oob_stop false Stop inv-session)" = clean ]
# Repairing it with the edit tool finalizes it through the ordinary captured path.
oob_edit inv-session "$oob/wiki/topic/invalid-shell.md" "$(oob_note "Invalid Shell")"
[ "$(oob_stop false Stop inv-session)" = synced ]
grep -Fq 'invalid-shell.md' "$oob/wiki/topic/index.md"

# SubagentStop ends a subagent, not the run: it must not consume the parent's snapshot or log its pages.
# Bash inside the subagent snapshots the parent session's run once; the parent's Stop publishes both.
[ -z "$(oob_bash 'true' sub-session agent-one)" ]
[ -f "$(oob_snapshot sub-session)" ]
oob_note "Sub Page" >"$oob/wiki/topic/sub-page.md"
[ "$(oob_stop false SubagentStop sub-session agent-one)" = clean ]
[ -f "$(oob_snapshot sub-session)" ]
refute grep -Fq 'sub-page.md' "$oob/wiki/log.md"
oob_note "Parent Page" >"$oob/wiki/topic/parent-page.md"
result=$(oob_stop false Stop sub-session)
printf '%s' "$result" | jq -e '.systemMessage | contains("2 created") and contains("sub-page.md") and contains("parent-page.md")' >/dev/null
[ ! -e "$(oob_snapshot sub-session)" ]
grep -F '**Creation**' "$oob/wiki/log.md" | grep -Fq '(./topic/sub-page.md)'

# Another writer's pending capture is never taken over, and the snapshot waits for the next Stop.
[ -z "$(oob_bash 'true' busy-session)" ]
oob_note Busy >"$oob/wiki/topic/busy.md"
mkdir -p "$oob/.vault-meta/lifecycle"
jq -nc --arg vault "$(cd "$oob" && pwd -P)" '{version:1,vault:$vault,pending:{"wiki/other.md":{captures:{"claude:other":{tool:"active"}}}}}' >"$oob/.vault-meta/lifecycle/state.json"
oob_state=$(cat "$oob/.vault-meta/lifecycle/state.json")
[ "$(oob_stop false Stop busy-session)" = clean ]
[ "$(cat "$oob/.vault-meta/lifecycle/state.json")" = "$oob_state" ]
[ -f "$(oob_snapshot busy-session)" ]
refute grep -Fq 'busy.md' "$oob/wiki/topic/index.md"
jq -nc --arg vault "$(cd "$oob" && pwd -P)" '{version:1,vault:$vault,pending:{}}' >"$oob/.vault-meta/lifecycle/state.json"
oob_stop false Stop busy-session | jq -e '.systemMessage | contains("1 created") and contains("busy.md")' >/dev/null
[ ! -e "$(oob_snapshot busy-session)" ]

# Stale snapshots: a run that never reached Stop leaves one behind. A session that starts again
# (startup/resume/clear; not the mid-run compact) discards it, and one older than 24 h is never used.
[ -z "$(oob_bash 'true' stale-session)" ]
oob_note Stale >"$oob/wiki/topic/stale-page.md"
printf '{"session_id":"stale-session","source":"compact"}' | oob_hook start --hook-input >/dev/null 2>&1
[ -f "$(oob_snapshot stale-session)" ]
printf '{"session_id":"stale-session","source":"resume"}' | oob_hook start --hook-input >/dev/null 2>&1
[ ! -e "$(oob_snapshot stale-session)" ]
[ "$(oob_stop false Stop stale-session)" = clean ]
refute grep -Fq 'stale-page.md' "$oob/wiki/log.md"
[ -z "$(oob_bash 'true' old-session)" ]
oob_note Old >"$oob/wiki/topic/old-page.md"
jq '.created -= 172800' "$(oob_snapshot old-session)" >"$work/old-snapshot" && mv "$work/old-snapshot" "$(oob_snapshot old-session)"
[ "$(oob_stop false Stop old-session)" = clean ]
[ ! -e "$(oob_snapshot old-session)" ]
refute grep -Fq 'old-page.md' "$oob/wiki/log.md"

# H2: an edit made between sessions (Obsidian, Git sync) is rebuilt into BM25 at start and is not
# logged at the next Stop, while a write made by a shell command during that run is.
oob_note "Between Two" "made while no session was running" >"$oob/wiki/topic/between-two.md"
oob_hook start >/dev/null 2>&1
jq -e '.sourceHashes | has("wiki/topic/between-two.md")' "$oob/.vault-meta/retrieval/bm25.json" >/dev/null
[ -z "$(oob_bash 'true' h2-session)" ]
oob_note "In Run" "written by a shell command" >"$oob/wiki/topic/in-run.md"
result=$(oob_stop false Stop h2-session)
printf '%s' "$result" | jq -e '.systemMessage | contains("1 created") and contains("in-run.md") and (contains("between-two") | not)' >/dev/null
grep -F '**Creation**' "$oob/wiki/log.md" | grep -Fq '(./topic/in-run.md)'
refute grep -Fq 'between-two.md' "$oob/wiki/log.md"

# M3/M1: with the retrieval scope not Git-ignored the start self-heal writes nothing under .vault-meta/retrieval,
# and with the lifecycle scope not Git-ignored the run's first Bash command writes no snapshot and no lock file
# (the existing diagnostic reports the missing rule): a session that only runs `ls` leaves `git status` unchanged.
unignored=$work/unignored-vault
mkdir -p "$unignored/wiki"
git -C "$unignored" init -q
oob_note Plain "plain" >"$unignored/wiki/plain.md"
WIKI_MIDDLEWARE_DIR=$middleware python3 "$middleware/sync.py" "$unignored" >/dev/null
unignored_config=$work/unignored-properties.json
printf '{"vaultPath":"%s"}\n' "$unignored" >"$unignored_config"
unignored_hook() { (cd "$caller" && OBSIDIAN_AGENT_CONFIG=$unignored_config WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" "$@"); }
unignored_hook start >/dev/null 2>"$work/unignored-start-warning"
grep -Fq 'retrieval derived-state scope is not effectively Git-ignored' "$work/unignored-start-warning"
[ ! -e "$unignored/.vault-meta" ]
[ -z "$(git -C "$unignored" status --porcelain | grep -F .vault-meta || true)" ]
oob_note Between "made while no session was running" >"$unignored/wiki/between.md"
unignored_hook start >/dev/null 2>&1
[ ! -e "$unignored/.vault-meta/retrieval/bm25.json" ]
unignored_status=$(git -C "$unignored" status --porcelain --untracked-files=all)
jq -nc '{session_id:"un-session",tool_input:{command:"ls"}}' | unignored_hook bash-pre
jq -nc '{session_id:"un-session",hook_event_name:"Stop",background_tasks:[],session_crons:[]}' | unignored_hook stop
[ "$(git -C "$unignored" status --porcelain --untracked-files=all)" = "$unignored_status" ]
[ ! -e "$unignored/.vault-meta" ]
# The snapshot command itself refuses the same way (Pi calls it directly).
[ "$(unignored_hook snapshot --owner pi:un-session)" = not-ignored ]
[ ! -e "$unignored/.vault-meta" ]
# Without a snapshot nothing is detected: the shell-written page is not logged (and nothing is written).
jq -nc '{session_id:"un2-session",tool_input:{command:"true"}}' | unignored_hook bash-pre
oob_note InRun "shell" >"$unignored/wiki/in-run.md"
[ "$(jq -nc '{session_id:"un2-session",hook_event_name:"Stop",background_tasks:[],session_crons:[]}' | unignored_hook stop)" = clean ]
[ ! -e "$unignored/.vault-meta" ]
# A partial ignore rule (the state files but not the snapshot name) is not enough either.
partial=$work/partial-vault
mkdir -p "$partial/wiki"
git -C "$partial" init -q
printf '/.vault-meta/lifecycle/state.json\n/.vault-meta/lifecycle/finalize.lock\n/.vault-meta/lifecycle/.state-diagnostic\n' >"$partial/.gitignore"
oob_note Partial >"$partial/wiki/partial.md"
[ "$(python3 "$hooks_dir/../scripts/wiki_lifecycle.py" snapshot --vault "$partial" --owner pi:partial)" = not-ignored ]
[ ! -e "$partial/.vault-meta" ]

# L4: with no vault configured (vaultPath null) the Bash pre-hook skips the lifecycle, with or without a session.
no_vault_config=$work/no-vault-properties.json
printf '{"vaultPath":null}\n' >"$no_vault_config"
result=$(jq -nc '{session_id:"nv-session",tool_name:"Bash",tool_input:{command:"ls -la"}}' | PATH=$parser_only:$PATH OBSIDIAN_AGENT_CONFIG=$no_vault_config bash "$hook" bash-pre)
[ -z "$result" ]
assert_parser_only bash-pre

# L2: Claude has no hook for a user interrupt, so an interrupted run keeps its snapshot. The session's next
# prompt (UserPromptSubmit -> recall, enabled or not) discards it, and the edits made between the runs are
# not logged by the next Stop. With no snapshot the disabled recall path starts no Python.
oob_prompt() { jq -nc --arg session "${1:-oob-session}" '{session_id:$session,hook_event_name:"UserPromptSubmit",prompt:"what changed"}' | oob_hook recall; }
[ -z "$(oob_bash 'ls' int-session)" ]
[ -f "$(oob_snapshot int-session)" ]
oob_note Interrupted "added between the runs" >"$oob/wiki/topic/interrupted.md"
[ -z "$(oob_prompt other-session)" ]
[ -f "$(oob_snapshot int-session)" ]
[ -z "$(oob_prompt int-session)" ]
[ ! -e "$(oob_snapshot int-session)" ]
[ "$(oob_stop false Stop int-session)" = clean ]
refute grep -Fq 'interrupted.md' "$oob/wiki/log.md"
# The new run takes a fresh snapshot and still detects its own shell writes.
[ -z "$(oob_bash 'ls' int-session)" ]
oob_note "Second Run" >"$oob/wiki/topic/second-run.md"
oob_stop false Stop int-session | jq -e '.systemMessage | contains("1 created") and contains("second-run.md") and (contains("interrupted") | not)' >/dev/null
no_python_prompt=$(jq -nc '{session_id:"quiet-session",prompt:"hello"}' | PATH=$parser_only:$PATH OBSIDIAN_AGENT_CONFIG=$oob_config bash "$hook" recall)
[ -z "$no_python_prompt" ]
assert_parser_only recall

# Session start rebuilds a missing or stale BM25 index (retrievalRefresh, default on) and only that cache.
heal=$work/heal-vault
mkdir -p "$heal/wiki"
printf -- '---\ntype: note\ntitle: Heal\n---\n# Heal\n\nheal fixture\n' >"$heal/wiki/heal.md"
heal_config=$work/heal-properties.json
printf '{"vaultPath":"%s"}\n' "$heal" >"$heal_config"
heal_start() { (cd "$caller" && OBSIDIAN_AGENT_CONFIG=$heal_config WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" start 2>/dev/null); }
heal_pages=$(cd "$heal" && find . -path ./.vault-meta -prune -o -type f -exec shasum {} + | sort)
# Drain startup output so grep cannot SIGPIPE the hook before self-heal runs.
heal_start | grep -F 'Configured Obsidian wiki:' >/dev/null
jq -e '.sourceHashes | has("wiki/heal.md")' "$heal/.vault-meta/retrieval/bm25.json" >/dev/null
[ "$(find "$heal/.vault-meta" -type f | grep -vc '/retrieval/')" = 0 ]
[ "$(cd "$heal" && find . -path ./.vault-meta -prune -o -type f -exec shasum {} + | sort)" = "$heal_pages" ]
printf -- '---\ntype: note\ntitle: Heal Two\n---\n# Heal Two\n\nsecond\n' >"$heal/wiki/heal-two.md"
heal_start >/dev/null
jq -e '.sourceHashes | has("wiki/heal-two.md")' "$heal/.vault-meta/retrieval/bm25.json" >/dev/null
[ "$(find "$heal/.vault-meta" -type f | grep -vc '/retrieval/')" = 0 ]
# A current index is not rebuilt. Use just its mtime: GNU stat -f can emit
# filesystem counters to stdout even when the BSD-style invocation fails.
heal_index_mtime() { python3 -c 'import os, sys; print(os.stat(sys.argv[1]).st_mtime_ns)' "$heal/.vault-meta/retrieval/bm25.json"; }
heal_index_before=$(heal_index_mtime)
sleep 1
heal_start >/dev/null
[ "$(heal_index_mtime)" = "$heal_index_before" ]
# retrievalRefresh=false: a stale index is left alone.
printf '{"vaultPath":"%s","features":{"retrievalRefresh":false}}\n' "$heal" >"$heal_config"
printf -- '---\ntype: note\ntitle: Heal Three\n---\n# Heal Three\n' >"$heal/wiki/heal-three.md"
heal_start >/dev/null
refute jq -e '.sourceHashes | has("wiki/heal-three.md")' "$heal/.vault-meta/retrieval/bm25.json" >/dev/null
# Pending lifecycle work is not touched by the self-heal either.
printf '{"vaultPath":"%s"}\n' "$heal" >"$heal_config"
mkdir -p "$heal/.vault-meta/lifecycle"
jq -nc --arg vault "$(cd "$heal" && pwd -P)" '{version:1,vault:$vault,pending:{"wiki/x.md":{captures:{"claude:other":{tool:"active"}}}}}' >"$heal/.vault-meta/lifecycle/state.json"
heal_start >/dev/null
refute jq -e '.sourceHashes | has("wiki/heal-three.md")' "$heal/.vault-meta/retrieval/bm25.json" >/dev/null
rm "$heal/.vault-meta/lifecycle/state.json"

# Recall enabled but not ready: say why and give the reviewed build action. Recall off: silent.
notice_vault=$work/notice-vault
mkdir -p "$notice_vault/wiki"
printf -- '---\ntype: note\ntitle: Notice\n---\n# Notice\n\nnotice fixture\n' >"$notice_vault/wiki/notice.md"
notice_config=$work/notice-properties.json
notice_start() { (cd "$caller" && OBSIDIAN_AGENT_CONFIG=$notice_config WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" start 2>/dev/null); }
# Not healable (self-heal off): missing index.
printf '{"vaultPath":"%s","features":{"retrievalRefresh":false,"autoRecall":{"enabled":true}}}\n' "$notice_vault" >"$notice_config"
output=$(notice_start)
printf '%s' "$output" | grep -F 'Obsidian auto recall is enabled but not ready (index missing)' >/dev/null
printf '%s' "$output" | grep -F "Next: Rebuild the derived BM25 cache" | grep -Fq "'build' '--vault' '"
[ ! -e "$notice_vault/.vault-meta" ]
# Stale index: the notice says stale.
python3 "$hooks_dir/../scripts/bm25-index.py" build --vault "$notice_vault" >/dev/null
printf -- '---\ntype: note\ntitle: Notice Two\n---\n# Notice Two\n' >"$notice_vault/wiki/notice-two.md"
output=$(notice_start)
printf '%s' "$output" | grep -F 'not ready (index is stale' >/dev/null
# The default self-heal repairs the same staleness before the notice is computed.
printf '{"vaultPath":"%s","features":{"autoRecall":{"enabled":true}}}\n' "$notice_vault" >"$notice_config"
output=$(notice_start)
if printf '%s' "$output" | grep -Fq 'auto recall'; then echo "unexpected auto recall notice" >&2; exit 1; fi
# Enabled and current: no notice. Disabled (or absent): no notice even with a stale index.
printf '{"vaultPath":"%s","features":{"retrievalRefresh":false,"autoRecall":{"enabled":false}}}\n' "$notice_vault" >"$notice_config"
printf -- '---\ntype: note\ntitle: Notice Three\n---\n# Notice Three\n' >"$notice_vault/wiki/notice-three.md"
output=$(notice_start)
if printf '%s' "$output" | grep -Fq 'auto recall'; then echo "unexpected auto recall notice" >&2; exit 1; fi
# The Pi entry point (recall-notice) shares the text and is silent when disabled.
[ -z "$(cd "$caller" && OBSIDIAN_AGENT_CONFIG=$notice_config WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" recall-notice 2>/dev/null)" ]
printf '{"vaultPath":"%s","features":{"retrievalRefresh":false,"autoRecall":{"enabled":true}}}\n' "$notice_vault" >"$notice_config"
(cd "$caller" && OBSIDIAN_AGENT_CONFIG=$notice_config WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" recall-notice 2>/dev/null) | grep -Fq 'not ready (index is stale'
# The notice keeps doctor's page-reading checks (seconds on large vaults) out of the start budget.
logging_python=$work/logging-python
mkdir -p "$logging_python"
real_python3=$(command -v python3)
printf '#!/bin/sh\nprintf "%%s\\n" "$*" >>"%s"\nexec "%s" "$@"\n' "$work/python3-calls.log" "$real_python3" >"$logging_python/python3"
chmod +x "$logging_python/python3"
(cd "$caller" && PATH=$logging_python:$PATH OBSIDIAN_AGENT_CONFIG=$notice_config WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" recall-notice >/dev/null 2>&1)
grep ' doctor ' "$work/python3-calls.log" | grep -Fq -- '--quick'
# Disabled recall keeps the prompt-time fast exit: no vault read, no output, and only the lightweight parser.
printf '{"vaultPath":"%s","features":{"autoRecall":{"enabled":false}}}\n' "$notice_vault" >"$notice_config"
result=$(cd "$caller" && printf '{"prompt":"anything about notice"}' | PATH=$parser_only:$PATH OBSIDIAN_AGENT_CONFIG=$notice_config bash "$hook" recall)
[ -z "$result" ]
assert_parser_only recall

# Non-blocking bash warning (Claude PreToolUse Bash): the WRITE TARGET decides, nothing blocks.
jq -e '[.hooks.PreToolUse[] | select(.matcher == "Bash") | .hooks[].command | endswith("wiki-session.sh\" bash-pre")] == [true]' "$hooks_dir/hooks.json" >/dev/null
jq -e '[.hooks.SessionStart[].hooks[].command | endswith("wiki-session.sh\" start --hook-input")] == [true]' "$hooks_dir/hooks.json" >/dev/null
export V=$oob
bash_warning() {
  jq -nc --arg command "$1" --arg cwd "${2:-$caller}" '{hook_event_name:"PreToolUse",tool_name:"Bash",cwd:$cwd,tool_input:{command:$command}}' \
    | (cd "${2:-$caller}" && HOME=$work OBSIDIAN_AGENT_CONFIG=$oob_config WIKI_MIDDLEWARE_DIR=$middleware bash "$hook" bash-pre)
}
heredoc_write="cat <<EOF > $oob/wiki/topic/doc.md
body
EOF"
heredoc_text="cat <<EOF > /tmp/doc.md
rm -rf $oob/wiki
EOF"
# oob-vault is also reachable as ~/oob-vault because HOME is the temporary directory here.
for command in "echo hi > $oob/wiki/topic/x.md" "sed -i s/a/b/ $oob/wiki/topic/known.md" "cat notes | tee -a $oob/wiki/topic/known.md" \
  "mv /tmp/x $oob/wiki/topic/known.md" "mv $oob/wiki/topic/known.md /tmp/" "cp /tmp/x $oob/wiki/topic/" "rm $oob/wiki/topic/known.md" \
  'rm -rf ~/oob-vault/wiki' "rm -rf $oob/wiki" 'cd $V/wiki && sed -i s/a/b/ topic/known.md' 'cd $V && echo hi >> wiki/topic/known.md' \
  'W=$V/wiki; touch $W/topic/new.md' "bash -c 'rm -f \$V/wiki/topic/known.md'" "find $oob/wiki -name '*.md' -delete" "$heredoc_write"; do
  result=$(bash_warning "$command")
  printf '%s' "$result" | jq -e '.hookSpecificOutput.hookEventName == "PreToolUse" and (.hookSpecificOutput.additionalContext | contains("write or edit tool") and contains("not blocked"))' >/dev/null \
    || { echo "missing bash warning: $command" >&2; exit 1; }
  # Never a permission decision: the user's own permission prompts stay in force.
  printf '%s' "$result" | jq -e '(.hookSpecificOutput | has("permissionDecision") | not) and (has("decision") | not) and (has("continue") | not)' >/dev/null
done
for command in "grep -rn alpha $oob/wiki/" 'grep -r foo $V/wiki' "cat $oob/wiki/topic/known.md" "ls $oob/wiki 2>&1" "sed -n 1,3p $oob/wiki/topic/known.md" \
  "echo hi > $work/elsewhere.txt" "git -C $oob log -- wiki/topic/known.md" "cp $oob/wiki/topic/known.md /tmp/" 'cp $V/wiki/a.md /tmp/' \
  'cat $V/wiki/a.md > /tmp/out' "cat $oob/wiki/topic/known.md > /tmp/out 2>/dev/null" "jq '.x > 1' \$V/wiki/x.json" 'cd $V/wiki && grep -n alpha topic/known.md' \
  "find $oob/wiki -name '*.md'" "echo 'rm -rf $oob/wiki'" "$heredoc_text" 'cd /tmp && echo hi > wiki.txt'; do
  [ -z "$(bash_warning "$command")" ] || { echo "unexpected bash warning: $command" >&2; exit 1; }
done
# A relative wiki/ path counts only where it resolves to the selected wiki.
[ -n "$(bash_warning 'echo hi > wiki/topic/rel.md' "$oob")" ]
[ -z "$(bash_warning 'echo hi > wiki/topic/rel.md' "$caller")" ]
[ -z "$(bash_warning 'grep -rn alpha wiki/' "$oob")" ]
# Commands that never mention wiki, with no snapshot to take, leave after lightweight event parsing.
rm -f "$work/python-calls"
result=$(jq -nc '{tool_name:"Bash",tool_input:{command:"ls -la"}}' | PATH=$parser_only:$PATH OBSIDIAN_AGENT_CONFIG=$oob_config bash "$hook" bash-pre)
[ -z "$result" ]
assert_parser_only bash-pre
# Bad input and a missing vault are silent, never an error.
printf 'not json' | OBSIDIAN_AGENT_CONFIG=$oob_config bash "$hook" bash-pre
jq -nc '{tool_input:{command:"echo > wiki/a.md"}}' | OBSIDIAN_VAULT_PATH=$work/no-such-vault OBSIDIAN_AGENT_CONFIG=$work/missing.json bash "$hook" bash-pre

# An invalid config without a usable vaultPath leaves the vault unknown: file-tool writes of pages and evidence
# ledgers under the wiki/ of anything that looks like a vault are refused; the config and all else stay writable.
unknown=$work/unknown
mkdir -p "$unknown/obsidian/.obsidian" "$unknown/obsidian/wiki/meta/evidence" "$unknown/obsidian/Notes" \
  "$unknown/meta/.vault-meta" "$unknown/external/wiki" "$unknown/plain/wiki"
printf 'x\n' >"$unknown/obsidian/wiki/index.md"
XDG_STATE_HOME=$unknown/state PYTHONDONTWRITEBYTECODE=1 python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import state_layout; state_layout.create_external(sys.argv[2], "external")' "$middleware" "$unknown/external"
ln -s "$unknown/obsidian/wiki" "$unknown/plain/pages"
ln -s "$unknown/obsidian/wiki/index.md" "$unknown/plain/alias.md"
ln -s "$unknown/obsidian/Notes" "$unknown/plain/notes"
ln -s "$unknown/plain" "$unknown/obsidian/wiki/out"
# File tools take ~name literally, so this folder is a vault of its own.
mkdir -p "$unknown/obsidian/~root/.obsidian"
unknown_config=$unknown/properties.json
unknown_write() { # tool path
  (cd "$unknown/obsidian" && jq -nc --arg t "$1" --arg p "$2" '{session_id:"unknown",tool_use_id:"u",tool_name:$t,tool_input:(if $t == "NotebookEdit" then {notebook_path:$p} else {file_path:$p} end)}' \
    | env -u OBSIDIAN_VAULT_PATH XDG_STATE_HOME="$unknown/state" OBSIDIAN_AGENT_CONFIG="$unknown_config" WIKI_MIDDLEWARE_DIR="$middleware" bash "$hook" prewrite 2>/dev/null)
}
refused() {
  unknown_write "$1" "$2" | jq -e '.hookSpecificOutput.permissionDecision == "deny" and (.hookSpecificOutput.permissionDecisionReason | contains("configuration is invalid") and contains("repaired"))' >/dev/null \
    || { printf 'not refused: %s %s\n' "$1" "$2" >&2; return 1; }
}
allowed() {
  local out
  out=$(unknown_write "$1" "$2") && [ -z "$out" ] || { printf 'not allowed: %s %s: %s\n' "$1" "$2" "$out" >&2; return 1; }
}
protected=(
  "$unknown/obsidian/wiki/index.md" "$unknown/obsidian/wiki/new/deeper/page.md" "$unknown/obsidian/wiki/meta/evidence/claim.json"
  wiki/index.md Notes/../wiki/relative.md "$unknown/meta/wiki/new.md" "$unknown/external/wiki/index.md"
  "$unknown/plain/pages/index.md" "$unknown/plain/alias.md" "$unknown/plain/pages/new/page.md" "$unknown/plain/notes/../wiki/index.md"
  "~root/wiki/literal.md" "$unknown/obsidian/wiki/out/through-the-wiki.md" "$unknown/plain/missing/../../obsidian/wiki/index.md"
)
if [ -e "$unknown/OBSIDIAN" ]; then
  protected+=("$unknown/obsidian/WIKI/index.MD" "$unknown/OBSIDIAN/Wiki/META/Evidence/claim.JSON" "$unknown/EXTERNAL/WIKI/index.md" "$unknown/respelled/wiki/index.md")
  # A marker registered under another spelling of the folder's name.
  mkdir -p "$unknown/respelled/wiki"
  XDG_STATE_HOME=$unknown/state PYTHONDONTWRITEBYTECODE=1 python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import state_layout; state_layout.create_external(sys.argv[2], "external")' "$middleware" "$unknown/Respelled"
fi
free=(
  "$unknown/obsidian/code.py" "$unknown/obsidian/Notes/note.md" "$unknown/obsidian/wiki/data.json" "$unknown/obsidian/wiki/meta/other.json"
  "$unknown/plain/wiki/page.md" "$unknown/plain/wiki/meta/evidence/claim.json" "~no-such-user.py" "$unknown_config"
)
for bad in '{invalid' '\377\376{' '[]' '"text"' '{"vaultPath":42}' '{"vaultPath":null,"features":3}' '{"vaultPath":"/nonexistent","features":3}'; do
  printf "$bad" >"$unknown_config"
  for target in "${protected[@]}"; do refused Write "$target"; done
  for target in "${free[@]}"; do allowed Write "$target"; done
done
for tool in Edit MultiEdit NotebookEdit; do
  refused "$tool" "$unknown/obsidian/wiki/index.md"
  allowed "$tool" "$unknown_config"
done
# Configs that a JSON parser accepts, or gives up on, without a usable result count as invalid too.
deep=$(head -c 200000 /dev/zero | tr '\0' '[')
digits=$(head -c 5000 /dev/zero | tr '\0' '9')
for bad in "$deep" "{\"n\":$digits}" '{"vaultPath":42,"n":NaN}' '{"vaultPath":null,"n":1e999}' '{"vaultPath":"/a\u0000b"}' '{"vaultPath":"/a\ud800b","features":3}'; do
  printf '%s' "$bad" >"$unknown_config"
  refused Write "$unknown/obsidian/wiki/index.md"
  allowed Write "$unknown/obsidian/code.py"
  allowed Write "$unknown_config"
done
# A config path that exists but cannot be read as a file is invalid, not missing.
rm "$unknown_config"; mkdir "$unknown_config"
refused Write "$unknown/obsidian/wiki/index.md"
rmdir "$unknown_config"; mkfifo "$unknown_config"
refused Write "$unknown/obsidian/wiki/index.md"
# The prompt and Bash hooks must not wait for a FIFO's writer.
for event in recall bash-pre; do
  printf '{"session_id":"fifo","prompt":"wiki","tool_input":{"command":"ls wiki"}}' \
    | OBSIDIAN_AGENT_CONFIG=$unknown_config OBSIDIAN_VAULT_PATH= python3 -c 'import subprocess, sys; subprocess.run(sys.argv[1:], timeout=30, check=True)' bash "$hook" "$event" >/dev/null 2>&1 \
    || { printf '%s blocked on a FIFO config\n' "$event" >&2; exit 1; }
done
rm "$unknown_config"; ln -s "$unknown_config" "$unknown_config"
refused Write "$unknown/obsidian/wiki/index.md"
rm "$unknown_config"
# A padded config path is trimmed and a blank one means the default, as in Pi and Pi Roam.
printf '{invalid' >"$unknown_config"
real_config=$unknown_config
unknown_config="  $real_config "
refused Write "$unknown/obsidian/wiki/index.md"
mkdir -p "$unknown/home/.config/obsidian-second-brain"
printf '{invalid' >"$unknown/home/.config/obsidian-second-brain/properties.json"
unknown_config='  '
HOME=$unknown/home refused Write "$unknown/obsidian/wiki/index.md"
unknown_config=$real_config
# A check that cannot run refuses.
printf '#!/usr/bin/env bash\ncase " $* " in *" unknown-vault-write "*) exit 3 ;; esac\nexec python3 "$@"\n' >"$unknown/broken-python"
chmod +x "$unknown/broken-python"
PYTHON=$unknown/broken-python refused Write "$unknown/obsidian/code.py"
# Without a config, or with a valid one that names no vault, the integration stays off.
printf '{"vaultPath":null}\n' >"$unknown_config"
for target in "${protected[@]}"; do allowed Write "$target"; done
# So does a valid config whose external vault is missing (an unmounted drive): it names its vault, needs no repair.
printf '{"vaultPath":"/nonexistent","sync":{"owner":"external"}}\n' >"$unknown_config"
for target in "${protected[@]}"; do allowed Write "$target"; done
rm "$unknown_config"
for target in "${protected[@]}"; do allowed Write "$target"; done

printf 'vault lifecycle checks PASS\n'
