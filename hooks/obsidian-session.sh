#!/usr/bin/env bash
# Shared Claude/pi lifecycle for the configured Obsidian wiki vault.
set -uo pipefail

cmd="${1:-}"
shift || true
# Prompt-time recall and the Bash write warning must never block: swallow every failure status.
case "$cmd" in recall | bash-warning) trap 'exit 0' EXIT ;; esac

# Disabled recall runs on every prompt: exit before any Python or other setup.
# Only a literal true can pass, as in scripts/config_contract.py, which stays
# authoritative for validation and values; a missing config or jq also exits.
if [ "$cmd" = recall ]; then
  early=${OBSIDIAN_AGENT_CONFIG:-$HOME/.config/obsidian-second-brain/properties.json}
  case $early in '~' | '~/'*) early=$HOME${early#'~'} ;; esac
  jq -e '.features.autoRecall.enabled == true' "$early" >/dev/null 2>&1 || exit 0
fi

# Most Bash commands never name wiki/: leave before any Python or config work.
# Only the command text is read here; the case-insensitive match mirrors the guard.
if [ "$cmd" = bash-warning ]; then
  command -v jq >/dev/null 2>&1 || exit 0
  bash_input=$(cat)
  bash_command=$(printf '%s' "$bash_input" | jq -r '.tool_input.command // empty' 2>/dev/null) || exit 0
  case $bash_command in *[Ww][Ii][Kk][Ii]/*) ;; *) exit 0 ;; esac
fi

canonical_dir() {
  (cd -P -- "$1" 2>/dev/null && pwd -P)
}

properties=${OBSIDIAN_AGENT_CONFIG:-$HOME/.config/obsidian-second-brain/properties.json}
# Match the CLI's lexical absolute config path (without resolving symlinks).
properties=$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).expanduser().absolute())' "$properties") || exit 2
script_root=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
config_data='{}'
config_error=
auto_recall='{}'
explicit_override=${OBSIDIAN_VAULT_PATH:-}
if [ -f "$properties" ]; then
  command -v jq >/dev/null 2>&1 || exit 2
  contract=$(python3 "$script_root/scripts/config_contract.py" "$properties") || exit 2
  config_data=$(printf '%s' "$contract" | jq -c '.config // {}')
  config_error=$(printf '%s' "$contract" | jq -r '.error // empty')
  auto_recall=$(printf '%s' "$contract" | jq -c '.autoRecall // {}')
  if [ -z "$explicit_override" ]; then
    OBSIDIAN_VAULT_PATH=$(printf '%s' "$contract" | jq -r 'if (.config.vaultPath | type) == "string" then .config.vaultPath else empty end')
  fi
  [ -z "$config_error" ] || echo "obsidian lifecycle: $config_error; retaining explicit vault boundary" >&2
fi

feature_enabled() {
  if [ -n "$config_error" ]; then
    return 1
  fi
  [ "$(printf '%s' "$config_data" | jq -r --arg name "$1" 'if .features[$name] == null then true else .features[$name] end')" = true ]
}

# The config value arrives expanded from config_contract.py; the invocation override does not.
case ${OBSIDIAN_VAULT_PATH:-} in '~' | '~/'*) OBSIDIAN_VAULT_PATH=$HOME${OBSIDIAN_VAULT_PATH#'~'} ;; esac
vault=$(canonical_dir "${OBSIDIAN_VAULT_PATH:-}") || exit 0
invocation_cwd=$(pwd -P)

middleware_dir() {
  if [ -n "${WIKI_MIDDLEWARE_DIR:-}" ] && [ -d "$WIKI_MIDDLEWARE_DIR" ]; then
    printf '%s\n' "$WIKI_MIDDLEWARE_DIR"
    return
  fi
  local cand root
  root=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
  for cand in "$root/skills/wiki/scripts/okf_mw"; do
    if [ -d "$cand" ]; then
      printf '%s\n' "$cand"
      return
    fi
  done
}

guard_path() {
  local target=${1:?path required} mw
  [[ "$target" = /* ]] || target="$invocation_cwd/$target"
  mw=$(middleware_dir)
  [ -n "$mw" ] && [ -f "$mw/guard.py" ] || {
    echo "obsidian lifecycle: wiki write guard is unavailable" >&2
    return 1
  }
  python3 "$mw/guard.py" --if-wiki "$vault" "$target"
}

is_selected_wiki_target() {
  local target=${1:?path required}
  [[ "$target" = /* ]] || target="$invocation_cwd/$target"
  python3 - "$vault" "$target" <<'PY'
import os, sys
vault, target = map(os.path.realpath, sys.argv[1:])
try:
    inside = os.path.commonpath([os.path.join(vault, "wiki"), target]) == os.path.join(vault, "wiki")
except ValueError:
    inside = False
raise SystemExit(0 if inside else 1)
PY
}

# Refuse likely secrets in text an agent file tool adds under the selected wiki/.
# Reads the tool input JSON on stdin; prints the reason on stderr and fails to refuse.
# secret_scan.py decides wiki membership (case-insensitively, like the guard), so no
# case-exact pre-filter here can let a case-different wiki/ spelling skip the scan.
secret_check() {
  local target=${1:?path required} mw
  [[ "$target" = /* ]] || target="$invocation_cwd/$target"
  mw=$(middleware_dir)
  [ -n "$mw" ] && [ -f "$mw/secret_scan.py" ] || {
    echo "obsidian lifecycle: wiki secret check is unavailable" >&2
    return 1
  }
  python3 "$mw/secret_scan.py" tool-input --vault "$vault" --path "$target"
}

claude_owner() {
  jq -r 'if (.session_id // "") == "" then "" else ("claude:" + .session_id + (if (.agent_id // "") != "" then ":" + .agent_id else "" end)) end'
}

deny_prewrite() {
  jq -n --arg reason "$1" \
    '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$reason}}'
}

postwrite_hook_failure() {
  jq -n --arg reason "$1" \
    '{hookSpecificOutput:{hookEventName:"PostToolUse",additionalContext:("Obsidian wiki write was not finalized: " + $reason + ". The change is retained for repair; repair the page and retry finalization.")}}'
}

stop_hook_failure() {
  jq -n --arg reason "$1" \
    '{decision:"block",reason:("Obsidian wiki finalization failed: " + $reason + ". Any pending wiki changes are retained; repair the reported issue and retry.")}'
}

stop_hook_response() {
  if [ "${stop_hook_active:-false}" = true ]; then
    jq -n --arg reason "$1" \
      '{systemMessage:("Obsidian wiki finalization remains unresolved: " + $reason + ". Any pending wiki changes are retained and were not finalized.")}'
  else
    stop_hook_failure "$1"
  fi
}

# Session-start self-heal of the derived BM25 cache (features.retrievalRefresh,
# default on). Bounded, local, and silent: a failure only leaves the index stale.
heal_retrieval() {
  [ -z "$config_error" ] || return 0
  feature_enabled retrievalRefresh || return 0
  python3 "$script_root/scripts/wiki_lifecycle.py" heal --vault "$vault" \
    --retrieval-script "$script_root/scripts/bm25-index.py" --timeout 4 >/dev/null 2>&1 || true
}

# With features.autoRecall on and recall not ready, say why and print the reviewed
# next action that `doctor` reports. Reads only; prints nothing when ready or off.
recall_not_ready_notice() {
  [ -z "$config_error" ] || return 0
  [ "$(printf '%s' "$auto_recall" | jq -r '.enabled // false')" = true ] || return 0
  python3 "$script_root/scripts/obsidian-second-brain.py" doctor --vault "$vault" --config "$properties" --json 2>/dev/null | jq -r '
    select(.autoRecall.enabled == true and .autoRecall.ready == false) |
    .autoRecall.nextActions[0] as $next |
    "Obsidian auto recall is enabled but not ready (\(.autoRecall.reason)); prompts get no wiki recall until it is."
    + (if $next == null then "" else " Next: \($next.summary)" + (if $next.argv == null then "" else " " + ((($next.env // {}) | to_entries | map("\(.key)=\(.value | @sh) ") | join("")) + ($next.argv | @sh)) end) end)' 2>/dev/null || true
}

# Detect wiki pages changed outside the write/edit tools since the BM25 index was
# built, finalize them, and print one JSON result (empty when nothing to report).
out_of_band_result() {
  [ -z "$config_error" ] || return 0
  feature_enabled retrievalRefresh || return 0
  python3 "$script_root/scripts/wiki_lifecycle.py" detect --vault "$vault" --middleware "$(middleware_dir)" \
    --retrieval-script "$script_root/scripts/bm25-index.py" 2>/dev/null | jq -c 'select(.summary != null)' 2>/dev/null || true
}

case "$cmd" in
guard)
  guard_path "${1:-}"
  ;;

secret-check)
  secret_check "${1:-}"
  ;;

prewrite)
  guard_enabled=1
  if [ -z "$config_error" ] && ! feature_enabled guard; then guard_enabled=0; fi
  command -v jq >/dev/null 2>&1 || exit 2
  input=$(cat)
  tool=$(printf '%s' "$input" | jq -er '.tool_name // empty') || exit 2
  case "$tool" in Edit|MultiEdit|NotebookEdit|Write) ;; *) exit 0 ;; esac
  raw=$(printf '%s' "$input" | jq -er '.tool_input.file_path // .tool_input.notebook_path // empty') || exit 2
  owner=$(printf '%s' "$input" | claude_owner)
  tool_id=$(printf '%s' "$input" | jq -r '.tool_use_id // empty')
  if [ -n "$config_error" ]; then
    repair=$(python3 "$script_root/scripts/config_contract.py" "$properties" --repair-target "$raw" --cwd "$invocation_cwd" | jq -r '.repairTarget // false') || repair=false
    if [ "$repair" = true ]; then exit 0; fi
    target=$raw
    [[ "$target" = /* ]] || target="$invocation_cwd/$target"
    if python3 - "$vault" "$target" <<'PY'
import os, sys
root, target = map(os.path.realpath, sys.argv[1:])
raise SystemExit(0 if os.path.commonpath([root + "/wiki", target]) == root + "/wiki" else 1)
PY
    then
      jq -n --arg reason "Obsidian configuration is invalid; only the selected config file may be repaired before wiki writes" \
        '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$reason}}'
      exit 0
    fi
  fi
  if [ "$guard_enabled" = 1 ] && ! reason=$(guard_path "$raw" 2>&1); then
    jq -n --arg reason "$reason" \
      '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$reason}}'
  elif ! reason=$(printf '%s' "$input" | jq -c '.tool_input' | secret_check "$raw" 2>&1); then
    deny_prewrite "$reason"
  else
    if [ -z "$owner" ] || [ -z "$tool_id" ]; then
      if is_selected_wiki_target "$raw"; then
        deny_prewrite "Wiki writer identity is missing; refusing this wiki write because its prewrite snapshot cannot be owned safely"
      fi
      exit 0
    fi
    if ! capture_error=$(python3 "$script_root/scripts/wiki_lifecycle.py" capture --vault "$vault" --cwd "$invocation_cwd" --path "$raw" --owner "$owner" --tool "$tool_id" 2>&1); then
      if is_selected_wiki_target "$raw"; then
        deny_prewrite "Wiki prewrite state could not be captured; refusing this wiki write: $capture_error"
      fi
    fi

  fi
  ;;

start)
  no_recall_notice=0
  [ "${1:-}" != --no-recall-notice ] || no_recall_notice=1
  if [ -n "$config_error" ]; then
    printf 'Obsidian integration configuration needs repair: %s\n' "$config_error"
    printf 'Stop wiki writes. Propose the exact minimal change to the selected integration config, preserve unrelated fields, and obtain explicit approval for those changes. Edit only that config; revalidate it in this session before resuming. Do not reset settings or enable autoCommit.\n'
  fi
  printf 'Configured Obsidian wiki: %s/wiki (OKF v0.2; writes are guarded and validated; sync is Obsidian Git-owned).\n' "$vault"
  printf 'Selected Obsidian integration config: %s (OBSIDIAN_AGENT_CONFIG selects this file; OBSIDIAN_VAULT_PATH overrides vaultPath).\n' "$properties"
  python3 "$script_root/scripts/wiki_lifecycle.py" diagnose --vault "$vault"
  heal_retrieval
  if [ "$no_recall_notice" = 0 ]; then recall_not_ready_notice; fi
  ;;

recall-notice)
  heal_retrieval
  recall_not_ready_notice
  ;;

detect)
  out_of_band_result
  ;;

bash-warning)
  cwd=$(printf '%s' "$bash_input" | jq -r '.cwd // empty')
  [ -n "$cwd" ] || cwd=$invocation_cwd
  context=$(printf '%s' "$bash_command" | python3 "$script_root/scripts/bash_wiki_warning.py" \
    --vault "$vault" --vault-alias "${OBSIDIAN_VAULT_PATH:-}" --cwd "$cwd") || exit 0
  [ -n "$context" ] || exit 0
  # additionalContext only: no permissionDecision, so the user's permission flow is untouched.
  jq -n --arg context "$context" '{hookSpecificOutput:{hookEventName:"PreToolUse",additionalContext:$context}}'
  ;;

recall)
  # Opt-in (features.autoRecall) read-only BM25 recall for Claude UserPromptSubmit
  # and Pi before_agent_start. Emits nothing unless enabled with fresh results.
  [ -z "$config_error" ] || exit 0
  [ "$(printf '%s' "$auto_recall" | jq -r '.enabled // false')" = true ] || exit 0
  prompt=$(jq -r 'if (.prompt | type) == "string" then .prompt else empty end') || exit 0
  [ -n "$prompt" ] || exit 0
  context=$(printf '%s' "$prompt" | PYTHONDONTWRITEBYTECODE=1 python3 "$script_root/scripts/auto_recall.py" --vault "$vault" \
    --max-results "$(printf '%s' "$auto_recall" | jq -r '.maxResults')" --token-budget "$(printf '%s' "$auto_recall" | jq -r '.tokenBudget')" 2>/dev/null) || exit 0
  [ -n "$context" ] || exit 0
  jq -n --arg context "$context" '{hookSpecificOutput:{hookEventName:"UserPromptSubmit",additionalContext:$context}}'
  ;;

prewrite-capture)
  raw=${1:-}
  [ -n "$raw" ] || exit 0
  shift
  if [ -n "$config_error" ]; then exit 0; fi
  if ! guard_path "$raw" >/dev/null; then exit 0; fi
  python3 "$script_root/scripts/wiki_lifecycle.py" capture --vault "$vault" --cwd "$invocation_cwd" --path "$raw" "$@"
  ;;

postwrite)
  if [ -n "$config_error" ]; then
    if [ $# -eq 0 ]; then
      cat >/dev/null
      postwrite_hook_failure "$config_error"
      exit 0
    fi
    echo "obsidian lifecycle: $config_error; refusing wiki synchronization until config repair and revalidation" >&2
    exit 1
  fi
  requested=()
  owner=
  tool_id=
  from_hook=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --owner) owner=${2:-}; shift 2 ;;
      --tool) tool_id=${2:-}; shift 2 ;;
      *) requested+=("$1"); shift ;;
    esac
  done
  if [ ${#requested[@]} -eq 0 ] && command -v jq >/dev/null 2>&1; then
    input=$(cat)
    tool_ok=$(printf '%s' "$input" | jq -er '.tool_name | . == "Edit" or . == "MultiEdit" or . == "NotebookEdit" or . == "Write"' 2>/dev/null) || exit 1
    [ "$tool_ok" = true ] || exit 0
    raw=$(printf '%s' "$input" | jq -er '.tool_input.file_path // .tool_input.notebook_path // empty') || exit 1
    owner=$(printf '%s' "$input" | claude_owner)
    tool_id=$(printf '%s' "$input" | jq -r '.tool_use_id // empty')
    from_hook=1
    requested+=("$raw")
  fi
  [ ${#requested[@]} -gt 0 ] || exit 0
  hook_failure() {
    if [ "$from_hook" = 1 ]; then
      postwrite_hook_failure "$1"
      exit 0
    fi
    echo "$1" >&2
    exit 1
  }
  if [ "$from_hook" = 1 ] && { [ -z "$owner" ] || [ -z "$tool_id" ]; }; then
    if is_selected_wiki_target "${requested[0]}"; then
      hook_failure "postwrite owner/tool identity unavailable; session stop must recover its own capture"
    fi
    exit 0
  fi
  mw=$(middleware_dir)
  for raw in "${requested[@]}"; do
    if ! guard_error=$(guard_path "$raw" 2>&1); then hook_failure "$guard_error"; fi
    record_args=(--vault "$vault" --cwd "$invocation_cwd" --path "$raw" --validator "$mw/validate.py")
    if [ -n "$owner" ] && [ -n "$tool_id" ]; then record_args+=(--owner "$owner" --tool "$tool_id"); fi
    if ! record_error=$(python3 "$script_root/scripts/wiki_lifecycle.py" record "${record_args[@]}" 2>&1); then hook_failure "$record_error"; fi
  done
  # The Pi adapter calls this subcommand directly and relies on the stable
  # status token. Claude's PostToolUse invocation emits event-specific JSON.
  if [ "$from_hook" = 0 ]; then printf 'pending\n'; fi
  ;;

finalize|finalize-read)
  owner=
  recover_owner=
  if [ "$cmd" = finalize-read ]; then
    command -v jq >/dev/null 2>&1 || exit 2
    input=$(cat)
    owner=$(printf '%s' "$input" | claude_owner)
    raw=$(printf '%s' "$input" | jq -r '.tool_input.file_path // .tool_input.path // empty')
    [ -n "$raw" ] || exit 0
    target=$raw
    [[ "$target" = /* ]] || target="$invocation_cwd/$target"
    if ! python3 - "$vault" "$target" <<'PY'
import os, sys
vault, raw_target = sys.argv[1:]
target = os.path.abspath(raw_target)
inside = False
if os.path.basename(target).casefold() == "index.md":
    selected_wiki = os.path.join(os.path.realpath(vault), "wiki")
    try:
        canonical_wiki = os.path.realpath(selected_wiki)
        parent = os.path.realpath(os.path.dirname(target))
        wiki_prefix = canonical_wiki + os.sep
        if parent.casefold() == canonical_wiki.casefold():
            relative = ""
        elif parent.casefold().startswith(wiki_prefix.casefold()):
            relative = parent[len(wiki_prefix):]
        else:
            relative = None
        expected_parent = os.path.join(canonical_wiki, relative) if relative is not None else ""
        inside = relative is not None and os.path.isdir(parent) and os.path.samefile(parent, expected_parent)
        if inside and os.path.exists(target):
            resolved_target = os.path.realpath(target)
            inside = os.path.isfile(resolved_target) and os.path.samefile(os.path.dirname(resolved_target), expected_parent)
    except (OSError, ValueError):
        inside = False
raise SystemExit(0 if inside else 1)
PY
    then exit 0; fi
    if [ -z "$owner" ]; then
      jq -n --arg reason "Reader session identity is unavailable; navigation freshness cannot be verified safely" \
        '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$reason}}'
      exit 0
    fi
  else
    while [ $# -gt 0 ]; do
      case "$1" in
        --owner) owner=${2:-}; shift 2 ;;
        --recover-owner) recover_owner=${2:-}; shift 2 ;;
        *) echo "obsidian lifecycle: unknown finalize argument: $1" >&2; exit 2 ;;
      esac
    done
  fi
  if [ -n "$config_error" ]; then
    if [ "$cmd" = finalize-read ]; then
      jq -n --arg reason "Obsidian config is invalid; navigation freshness cannot be verified" \
        '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$reason}}'
      exit 0
    fi
    echo "obsidian lifecycle: $config_error; pending wiki work is retained until config repair" >&2
    exit 1
  fi

  mw=$(middleware_dir)
  retrieval=
  feature_enabled retrievalRefresh && retrieval="$script_root/scripts/bm25-index.py"
  finalize_args=(--vault "$vault" --middleware "$mw")
  [ -n "$retrieval" ] && finalize_args+=(--retrieval-script "$retrieval")
  [ -n "$owner" ] && finalize_args+=(--owner "$owner")
  [ -n "$recover_owner" ] && finalize_args+=(--recover-owner "$recover_owner")
  if finalize_output=$(python3 "$script_root/scripts/wiki_lifecycle.py" finalize "${finalize_args[@]}" 2>&1); then
    if [ "$cmd" = finalize-read ] && [ "$finalize_output" = synced-retrieval-pending ]; then
      jq -n '{hookSpecificOutput:{hookEventName:"PreToolUse",additionalContext:"Wiki content/navigation/log were published, but BM25 refresh is pending. A durable retrieval-only retry is retained; do not claim search freshness."}}'
    else
      printf '%s\n' "$finalize_output"
    fi
    status=0
  else
    status=$?
    if [ "$cmd" = finalize-read ]; then
      jq -n --arg reason "Pending wiki changes could not be safely finalized; navigation read blocked: $finalize_output" \
        '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$reason}}'
      exit 0
    fi
    printf '%s\n' "$finalize_output" >&2
  fi
  exit "$status"
  ;;

stop)
  hook_invocation=0
  stop_hook_active=false
  input=
  if [ $# -eq 0 ] && command -v jq >/dev/null 2>&1; then
    input=$(cat)
    if [ -n "$(printf '%s' "$input" | claude_owner)" ]; then
      hook_invocation=1
      stop_hook_active=$(printf '%s' "$input" | jq -r 'if .stop_hook_active == true then "true" else "false" end')
    fi
  fi
  if [ -n "$config_error" ]; then
    if [ "$hook_invocation" = 1 ]; then
      stop_hook_response "$config_error"
      exit 0
    fi
    echo "obsidian lifecycle: $config_error; pending wiki work retained until config repair" >&2
    exit 1
  fi
  owner=
  recover_children=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --owner|--recover-owner) owner=${2:-}; shift 2 ;;
      *) echo "obsidian lifecycle: unknown stop argument: $1" >&2; exit 2 ;;
    esac
  done
  if [ -z "$owner" ] && [ -n "$input" ] && command -v jq >/dev/null 2>&1; then
    if [ "$(printf '%s' "$input" | jq -r '((.background_tasks // []) | length) > 0 or ((.session_crons // []) | length) > 0')" = true ]; then
      # Observe only: do not recover a writer or retry retrieval while tasks run.
      reason="Claude Stop has background tasks or session crons; owner recovery is deferred until they settle"
      if pending_status=$(python3 "$script_root/scripts/wiki_lifecycle.py" pending --vault "$vault" 2>&1); then
        [ "$pending_status" != clean ] || exit 0
      else
        reason=$pending_status
      fi
      if [ "$hook_invocation" = 1 ]; then stop_hook_response "$reason"; exit 0; fi
      echo "obsidian lifecycle: $reason" >&2
      exit 1
    fi
    owner=$(printf '%s' "$input" | claude_owner)
    # Background tasks have settled, so this session also recovers its
    # subagents' captures (claude:<session>:<agent>).
    recover_children=1
  fi
  mw=$(middleware_dir)
  retrieval=
  feature_enabled retrievalRefresh && retrieval="$script_root/scripts/bm25-index.py"
  finalize_args=(--vault "$vault" --middleware "$mw")
  [ -n "$retrieval" ] && finalize_args+=(--retrieval-script "$retrieval")
  if [ -n "$owner" ]; then
    finalize_args+=(--recover-owner "$owner")
    [ "$recover_children" = 1 ] && finalize_args+=(--recover-children)
  fi
  if hook_output=$(python3 "$script_root/scripts/wiki_lifecycle.py" finalize "${finalize_args[@]}" 2>&1); then
    out_of_band=
    [ "$hook_invocation" != 1 ] || out_of_band=$(out_of_band_result)
    if [ -n "$out_of_band" ]; then
      # Changed pages were found at the end of this run. A secret finding or a
      # failure is fed back to the model, except on a re-entrant Stop (no loop).
      printf '%s' "$out_of_band" | jq -c --arg event "$(printf '%s' "$input" | jq -r '.hook_event_name // "Stop"')" --argjson active "$stop_hook_active" '
        if .modelNotice == null then {systemMessage: .summary}
        elif $active then {systemMessage: (.summary + " " + .modelNotice)}
        else {systemMessage: .summary, hookSpecificOutput: {hookEventName: $event, additionalContext: .modelNotice}} end'
    elif [ "$hook_invocation" = 1 ] && [ "$hook_output" = synced-retrieval-pending ]; then
      jq -n '{systemMessage:"Wiki content/navigation/log were published, but BM25 refresh is pending. A durable retrieval-only retry is retained; do not claim search freshness."}'
    else
      printf '%s\n' "$hook_output"
    fi
  elif [ "$hook_invocation" = 1 ]; then
    stop_hook_response "$hook_output"
    exit 0
  else
    printf '%s\n' "$hook_output" >&2
    exit 1
  fi
  ;;

*)
  echo "usage: obsidian-session.sh {start|recall|recall-notice|detect|bash-warning|postwrite|finalize|stop} [touched-page ...]" >&2
  exit 2
  ;;
esac
