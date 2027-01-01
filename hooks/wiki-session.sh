#!/usr/bin/env bash
# Shared Claude/pi lifecycle for the configured Obsidian wiki vault.
set -uo pipefail
# Claude events and the hook's Python subprocess protocols are UTF-8.
export PYTHONIOENCODING=utf-8

cmd="${1:-}"
shift || true
# Prompt-time recall and the Bash pre-hook must never block: swallow every failure status.
case "$cmd" in recall | bash-pre) trap 'exit 0' EXIT ;; esac

# File name of a run's page-hash snapshot in the vault's lifecycle state directory (.vault-meta/lifecycle/,
# or the external state directory's lifecycle/ when sync.owner is external or none: hook_json.py resolves it
# through okf_mw/state_layout.py); scripts/wiki_lifecycle.py (snapshot_name) and extensions/wiki.ts use the same rule.
snapshot_file() {
  local LC_ALL=C owner=$1
  printf 'oob-%s.json' "${owner//[^A-Za-z0-9._-]/_}"
}

script_root=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
properties=${OBSIDIAN_AGENT_CONFIG:-$HOME/.config/obsidian-second-brain/properties.json}
explicit_override=${OBSIDIAN_VAULT_PATH:-}
blank='^[[:space:]]*$'
# A selected profile names its own file, which the saved Python is read from too; config_contract.py owns the rule
# and refuses what disagrees with it. A value that is not a profile name names no file.
selection_prefix= # names the profile in printed commands
invalid_profile=
select_profile() {
  local LC_ALL=C name='^[a-z0-9][a-z0-9_-]{0,63}$'
  if [[ ! $1 =~ $name ]]; then properties=/dev/null invalid_profile=1; return; fi
  selection_prefix="OBSIDIAN_AGENT_PROFILE=$1 "
  case $1 in
  default) properties=$HOME/.config/obsidian-second-brain/properties.json ;;
  *) properties=$HOME/.config/obsidian-second-brain/profiles/$1.json ;;
  esac
}
[[ ${OBSIDIAN_AGENT_PROFILE:-} =~ $blank ]] || select_profile "$OBSIDIAN_AGENT_PROFILE"

# The interpreter: an explicit PYTHON, then the config's saved `python`, then python3 from PATH. Bash cannot read
# JSON, so the line setup writes is only where to start; the config step below takes the value Python parsed.
python=python3
saved_python=
python_problem= # why page writes cannot go through the saved interpreter
# Select the saved interpreter ($1, "" for none). One that cannot run leaves python3 from PATH, which is enough
# to tell a wiki page from other files.
use_saved_python() {
  saved_python=$1 python=python3 python_problem=
  [ -n "$1" ] || return 0
  if [ -f "$1" ] && [ -x "$1" ]; then python=$1; else python_problem='is missing or is not executable'; fi
}
# A launcher or this hook hands its choice to children in PYTHON and names it in OSB_CHOSEN_PYTHON, so that only
# another value counts as the user's own.
explicit_python=0
if [[ ! ${PYTHON:-} =~ $blank ]] && [ "$PYTHON" != "${OSB_CHOSEN_PYTHON:-}" ]; then
  python=$PYTHON explicit_python=1
else
  candidate=
  selected=$properties
  case $selected in '~' | '~/'*) selected=$HOME${selected#'~'} ;; esac
  pattern='^[[:space:]]*"python":[[:space:]]*"(/[^"\]*)",?[[:space:]]*$'
  if [ -f "$selected" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      if [[ $line =~ $pattern ]]; then candidate=${BASH_REMATCH[1]}; fi
    done <"$selected"
  fi
  use_saved_python "$candidate"
fi
hand_on_python() { # every child below is one of this package's Python programs
  export PYTHON="$python"
  if [ "$explicit_python" = 1 ]; then unset OSB_CHOSEN_PYTHON; else export OSB_CHOSEN_PYTHON="$python"; fi
}
hand_on_python
# The saved interpreter failed: go on with python3 from PATH. Fails where the saved one was not in use.
drop_saved_python() {
  [ "$explicit_python" = 0 ] && [ "$python" != python3 ] || return 1
  python=python3 python_problem='failed or did not answer'
  hand_on_python
}

python_refusal() {
  printf 'Saved Python %s %s; wiki writes are refused. If a reviewed batch is unfinished, recover it first (`doctor` lists the step). Preview the repair, then run the command it prints: %sOBSIDIAN_AGENT_CONFIG=%q node %q setup --vault %q --configure --python "$(command -v python3)"' \
    "$saved_python" "$python_problem" "$selection_prefix" "$properties" "$script_root/scripts/obsidian-second-brain.mjs" "${vault:-<vault>}"
}

# Claude SubagentStart: give a specialist started with a wiki-save-handoff line the messages it names. Reads the
# session transcript only, so it needs no vault or configuration.
if [ "$cmd" = save-handoff ]; then
  PYTHONDONTWRITEBYTECODE=1 exec "$python" "$script_root/scripts/save_handoff.py" claude
fi

# Run an interpreter that may never exit: after 3 s its whole process group is killed, well inside the smallest
# hooks.json timeout. Job control gives each job a group of its own; the caller's stdin is kept.
bounded() (
  set -m
  PYTHONDONTWRITEBYTECODE=1 "$@" <&3 3<&- &
  job=$!
  (sleep 3; kill -9 -- "-$job") </dev/null >/dev/null 2>&1 3<&- &
  watchdog=$!
  wait "$job" 2>/dev/null
  status=$?
  kill -9 -- "-$watchdog" 2>/dev/null
  wait "$watchdog" 2>/dev/null
  exit "$status"
) 3<&0

# Only the saved interpreter is bounded: it is the one a config can point at anything.
hook_json() {
  if [ "$python" = "$saved_python" ]; then
    bounded "$python" "$script_root/scripts/hook_json.py" "$@"
  else
    PYTHONDONTWRITEBYTECODE=1 "$python" "$script_root/scripts/hook_json.py" "$@"
  fi
}

# A fixed number of NUL-delimited values preserves spaces, tabs and newlines
# without evaluating any shell text. No fields are emitted on parse failure.
read_hook_fields() {
  local field
  fields=()
  while IFS= read -r -d '' field; do fields+=("$field"); done
  [ "${#fields[@]}" -eq "$1" ]
}

# Opt-in fast path: parse config/input with the stdlib, without starting
# retrieval unless opted in or cleaning up (hook_json.py loads the stdlib-only
# config contract for the state layout, but not the full recall pipeline).
recall_discard_owner=
if [ "$cmd" = recall ]; then
  read_hook_fields 5 < <(hook_json recall "$properties" "$explicit_override" 2>/dev/null) || exit 0
  recall_session=${fields[0]}
  recall_vault=${fields[1]}
  prompt=${fields[3]}
  recall_lifecycle=${fields[4]}
  if [ -n "$recall_session" ] && [ -n "$recall_vault" ] && [ -n "$recall_lifecycle" ] \
    && [ -e "$recall_lifecycle/$(snapshot_file "claude:$recall_session")" ]; then
    recall_discard_owner="claude:$recall_session"
  fi
  [ -n "$recall_discard_owner" ] || [ "${fields[2]}" = true ] || exit 0
fi

# Claude Bash pre-hook: snapshots once per run and only analyzes commands that
# mention wiki. Unrelated later commands skip full configuration and lifecycle.
want_warning=0
want_snapshot=0
bash_snapshot_owner=
if [ "$cmd" = bash-pre ]; then
  read_bash_pre() { read_hook_fields 5 < <(hook_json bash-pre "$properties" "$explicit_override" 2>/dev/null); }
  read_bash_pre || { drop_saved_python && read_bash_pre; } || exit 0
  bash_session=${fields[0]}
  guess=${fields[1]}
  bash_command=${fields[2]}
  bash_cwd=${fields[3]}
  guess_lifecycle=${fields[4]}
  case $bash_command in *[Ww][Ii][Kk][Ii]*) want_warning=1 ;; esac
  if [ -n "$bash_session" ]; then
    bash_snapshot_owner="claude:$bash_session"
    [ -z "$guess" ] || { [ -n "$guess_lifecycle" ] && [ -e "$guess_lifecycle/$(snapshot_file "$bash_snapshot_owner")" ]; } || want_snapshot=1
  fi
  [ "$want_warning" = 1 ] || [ "$want_snapshot" = 1 ] || exit 0
fi

canonical_dir() {
  (cd -P -- "$1" 2>/dev/null && pwd -P)
}

# 12 fields, and 2 more when the config names an interpreter.
# stdin belongs to the event, which the config step does not read.
read_config() { read_hook_fields 14 < <(hook_json config "$properties" </dev/null) || [ "${#fields[@]}" -eq 12 ]; }
# $python did not run: go on with python3 from PATH where it was the saved one, else refuse.
read_config_without_saved_python() {
  drop_saved_python || exit 2
  read_config || { python_refusal >&2; exit 2; }
}
if ! read_config; then
  [ -z "$python_problem" ] || python_refusal >&2
  read_config_without_saved_python
fi
if [ "$explicit_python" = 0 ]; then
  if [ "${fields[12]:-}" != "$saved_python" ]; then
    use_saved_python "${fields[12]:-}"
    hand_on_python
    [ "$python" = python3 ] || read_config || read_config_without_saved_python
  fi
  if [ "$python" = "$saved_python" ] && [ -n "${fields[13]:-}" ]; then
    python_problem=${fields[13]} python=python3
    hand_on_python
  fi
fi
properties=${fields[0]}
# hook_json.py trims the override and treats a blank one as unset: bash whitespace depends on the caller's locale.
OBSIDIAN_VAULT_PATH=${fields[1]}
config_error=${fields[2]}
# Python's blank is wider than bash's (a non-breaking space): a value this hook refused must still be reported.
if [ -n "$invalid_profile" ] && [ "${config_error#profile-}" = "$config_error" ]; then
  config_error='profile-invalid: OBSIDIAN_AGENT_PROFILE is not a profile name'
fi
guard_flag=${fields[3]}
retrieval_refresh=${fields[4]}
recall_enabled=${fields[5]}
recall_max_results=${fields[6]}
recall_token_budget=${fields[7]}
semantic_refresh=${fields[8]}
# Where this vault's run snapshots live (.vault-meta/lifecycle, or the external state directory's lifecycle).
# A sync.owner that disagrees with the vault's state layout arrives in config_error, so every write path below
# that already refuses on an invalid config refuses on it too.
lifecycle_dir=${fields[9]}
# sync.owner for the session locator's tail (empty when the config is invalid or has no owner: the default).
sync_owner=${fields[10]}
# The --sync-owner of the reviewed setup that clears a state-layout-missing/-unexpected disagreement (else empty).
state_fix_owner=${fields[11]}
[ -z "$config_error" ] || echo "wiki lifecycle: $config_error; retaining explicit vault boundary" >&2
# Removed 3.x keys are deleted only by the reviewed setup the error names, which first checks for unfinished work;
# every other invalid config is repaired by an approved edit of the selected file.
config_remedy='only the selected config file may be repaired before wiki writes'
removed_key_hint=
case "$config_error" in
*'preview its removal with:'*)
  removed_key_hint="Do not edit $properties by hand. Run the preview command in the error, show the user its changes, and apply it with \`--apply --confirm <planHash>\` only after they approve."
  config_remedy=$removed_key_hint
  ;;
profile-*) config_remedy='fix the profile selection or the selected profile file before wiki writes' ;;
esac

feature_enabled() {
  [ -z "$config_error" ] || return 1
  case "$1" in
    guard) [ "$guard_flag" = true ] ;;
    retrievalRefresh) [ "$retrieval_refresh" = true ] ;;
  esac
}

# The config value arrives expanded from config_contract.py; the invocation override does not.
case ${OBSIDIAN_VAULT_PATH:-} in '~' | '~/'*) OBSIDIAN_VAULT_PATH=$HOME${OBSIDIAN_VAULT_PATH#'~'} ;; esac
# An invalid config without a usable vaultPath leaves the vault unknown, so a file-tool write is judged against the
# wiki/ of anything that looks like a vault (config_contract.py). Refused too when that check fails. A state-layout-*
# error comes from a valid config that names its vault, so a missing one (an unmounted drive) stays inactive.
if [ "$cmd" = prewrite ] && [ -n "$config_error" ] && [ "${config_error#state-layout-}" = "$config_error" ] && ! canonical_dir "${OBSIDIAN_VAULT_PATH:-}" >/dev/null; then
  read_hook_fields 5 < <(hook_json write) || exit 2
  case ${fields[0]} in Edit | MultiEdit | NotebookEdit | Write) ;; '') exit 2 ;; *) exit 0 ;; esac
  [ -n "${fields[1]}" ] || exit 2
  hook_json unknown-vault-write "$properties" "${fields[1]}" "$(pwd -P)" \
    || hook_json deny "Obsidian configuration is invalid ($config_error); $config_remedy"
  exit 0
fi
# A refused profile selection is said at session start, which then shows no vault.
if [ "$cmd" = start ] && [ "${config_error#profile-}" != "$config_error" ]; then
  printf 'Obsidian integration configuration needs repair: %s\n' "$config_error"
  printf 'Stop wiki writes. %s; do not use another profile or config instead.\n' "${removed_key_hint:-Fix the profile selection or the selected profile file}"
  exit 0
fi
vault=$(canonical_dir "${OBSIDIAN_VAULT_PATH:-}") || {
  # A refused profile selection may name no vault. What ends or finalizes a write still reports it below.
  [ "${config_error#profile-}" != "$config_error" ] || exit 0
  case $cmd in postwrite | finalize | stop) vault= ;; *) exit 0 ;; esac
}
invocation_cwd=$(pwd -P)

# A sync.owner that disagrees with the vault's state layout (state-layout-*) is not repaired by editing the
# integration config (deleting sync.owner would just switch the vault to the obsidian-git layout). The repair is the
# reviewed setup that doctor names; the hint below is its text for the agent and the prewrite denial.
state_layout_error=0
state_repair_hint=
case "$config_error" in
state-layout-*)
  state_layout_error=1
  doctor_cmd=$(printf '%sOBSIDIAN_AGENT_CONFIG=%q %q %q doctor --vault %q' "$selection_prefix" "$properties" "$python" "$script_root/scripts/obsidian-second-brain.py" "$vault")
  state_repair_hint="do not edit the integration config or remove sync.owner to clear it; run \`$doctor_cmd\` and follow its reviewed next action"
  if [ -n "$state_fix_owner" ]; then
    setup_cmd=$(printf '%sOBSIDIAN_AGENT_CONFIG=%q %q %q setup --vault %q --configure --sync-owner %q' "$selection_prefix" "$properties" "$python" "$script_root/scripts/obsidian-second-brain.py" "$vault" "$state_fix_owner")
    state_repair_hint="$state_repair_hint (setup preview: \`$setup_cmd\`; apply only its reviewed plan hash)"
    if [ "$state_fix_owner" = obsidian-git ]; then
      state_repair_hint="$state_repair_hint. That preview completes the switch back to obsidian-git; to stay on the owner the marker records instead, preview with --sync-owner external or none"
    fi
  else
    state_repair_hint="$state_repair_hint (inspect the state directory and marker the error names; nothing there is changed or deleted automatically)"
  fi
  ;;
esac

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
    echo "wiki lifecycle: wiki write guard is unavailable" >&2
    return 1
  }
  "$python" "$mw/guard.py" --if-wiki "$vault" "$target"
}

is_selected_wiki_target() {
  local target=${1:?path required}
  [[ "$target" = /* ]] || target="$invocation_cwd/$target"
  "$python" - "$vault" "$target" <<'PY'
import os, sys
vault, target = map(os.path.realpath, sys.argv[1:])
try:
    inside = os.path.commonpath([os.path.join(vault, "wiki"), target]) == os.path.join(vault, "wiki")
except ValueError:
    inside = False
raise SystemExit(0 if inside else 3)
PY
}

# Under a broken saved Python only: whether a write is certainly outside the selected wiki/. A python3 that cannot
# tell, and a spelling the guard refuses (another case, a symlink), count as wiki writes.
outside_wiki() {
  local status=0
  is_selected_wiki_target "$1" || status=$?
  [ "$status" = 3 ] && guard_path "$1" >/dev/null 2>&1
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
    echo "wiki lifecycle: wiki secret check is unavailable" >&2
    return 1
  }
  "$python" "$mw/secret_scan.py" tool-input --vault "$vault" --path "$target"
}

deny_prewrite() {
  hook_json deny "$1"
}

postwrite_hook_failure() {
  local next='repair the page'
  case "$1" in 'Saved Python '* | *'Python environment problem'*) next='repair the Python environment' ;; esac
  hook_json context PostToolUse "Obsidian wiki write was not finalized: $1. The change is retained for repair; $next and retry finalization."
}

stop_hook_failure() {
  hook_json block-stop "Obsidian wiki finalization failed: $1. Any pending wiki changes are retained; repair the reported issue and retry."
}

stop_hook_response() {
  if [ "${stop_hook_active:-false}" = true ]; then
    hook_json system "Obsidian wiki finalization remains unresolved: $1. Any pending wiki changes are retained and were not finalized."
  else
    stop_hook_failure "$1"
  fi
}

# Session-start self-heal of the derived BM25 cache (features.retrievalRefresh,
# default on). Bounded, local, and silent: a failure only leaves the index stale.
heal_retrieval() {
  [ -z "$config_error$python_problem" ] || return 0
  feature_enabled retrievalRefresh || return 0
  "$python" "$script_root/scripts/wiki_lifecycle.py" heal --vault "$vault" --config "$properties" \
    --retrieval-script "$script_root/scripts/bm25-index.py" --timeout 4 >/dev/null 2>&1 || true
}

# Opt-in background incremental semantic refresh (features.semantic.enabled and .refresh, both off by default),
# for Claude only: SessionStart and a successful Stop. The Pi extension starts it itself. It is detached
# (scripts/semantic_refresh.py start spawns a low-priority worker in its own session and returns), has no
# stdio tied to the hook and is never waited for, so it cannot block the hook; a failure is silent.
start_semantic_refresh() {
  [ -z "$config_error$python_problem" ] || return 0
  [ "$semantic_refresh" = true ] || return 0
  ("$python" "$script_root/scripts/semantic_refresh.py" start --vault "$vault" --config "$properties" </dev/null >/dev/null 2>&1 &) || true
}

# With features.autoRecall on and recall not ready, say why and print the reviewed
# next action that `doctor` reports. Reads only; prints nothing when ready or off.
# --quick keeps the checks that read every page (seconds on large vaults) out of the start budget and
# judges freshness by file fingerprint, exactly as recall itself does.
recall_not_ready_notice() {
  [ -z "$config_error" ] || return 0
  [ "$recall_enabled" = true ] || return 0
  "$python" "$script_root/scripts/obsidian-second-brain.py" doctor --vault "$vault" --config "$properties" --json --quick 2>/dev/null \
    | hook_json recall-notice 2>/dev/null || true
}

# Drop the snapshot of a run that never ended (a crash or user interrupt before Stop/agent_end), so a
# session that starts again, or its next prompt, cannot report that run's changes. Only a file test unless one exists.
discard_stale_snapshot() {
  [ -n "$lifecycle_dir" ] && [ -e "$lifecycle_dir/$(snapshot_file "$1")" ] || return 0
  # An invalid config does not keep a left snapshot alive (the discard only deletes); a valid one is checked first.
  local config_args=(--config "$properties")
  [ -z "$config_error" ] || config_args=()
  "$python" "$script_root/scripts/wiki_lifecycle.py" snapshot-discard --vault "$vault" --owner "$1" ${config_args[@]+"${config_args[@]}"} >/dev/null 2>&1 || true
}

# Read-only and stdlib-only, so python3 from PATH answers it when the saved Python cannot finalize.
nothing_pending() { "$python" "$script_root/scripts/wiki_lifecycle.py" pending --vault "$vault" 2>/dev/null; }

retrieval_pending_notice='Wiki content/navigation/log were published, but BM25 refresh is pending. A durable retrieval-only retry is retained; do not claim search freshness.'

case "$cmd" in
guard)
  if [ -z "$python_problem" ]; then
    guard_path "${1:-}"
  elif ! outside_wiki "${1:-}"; then
    python_refusal >&2
    exit 1
  fi
  ;;

secret-check)
  secret_check "${1:-}"
  ;;

prewrite)
  guard_enabled=1
  if [ -z "$config_error" ] && ! feature_enabled guard; then guard_enabled=0; fi
  read_hook_fields 5 < <(hook_json write) || exit 2
  tool=${fields[0]}
  [ -n "$tool" ] || exit 2
  case "$tool" in Edit|MultiEdit|NotebookEdit|Write) ;; *) exit 0 ;; esac
  raw=${fields[1]}
  [ -n "$raw" ] || exit 2
  owner=${fields[2]}
  tool_id=${fields[3]}
  tool_input=${fields[4]}
  if [ -n "$config_error" ]; then
    if [ "$state_layout_error" = 0 ] && hook_json repair "$properties" "$raw" "$invocation_cwd"; then exit 0; fi
    target=$raw
    [[ "$target" = /* ]] || target="$invocation_cwd/$target"
    if "$python" - "$vault" "$target" <<'PY'
import os, sys
root, target = map(os.path.realpath, sys.argv[1:])
raise SystemExit(0 if os.path.commonpath([root + "/wiki", target]) == root + "/wiki" else 1)
PY
    then
      if [ "$state_layout_error" = 1 ]; then
        deny_prewrite "Obsidian state layout disagrees with sync.owner ($config_error); wiki writes are refused: $state_repair_hint"
      else
        deny_prewrite "Obsidian configuration is invalid ($config_error); $config_remedy"
      fi
      exit 0
    fi
    # A refused profile also keeps refusing every other vault's wiki: the selection itself is in doubt.
    if [ "${config_error#profile-}" != "$config_error" ] && ! hook_json unknown-vault-write "$properties" "$raw" "$invocation_cwd"; then
      deny_prewrite "Obsidian configuration is invalid ($config_error); $config_remedy"
      exit 0
    fi
  fi
  if [ -n "$python_problem" ]; then
    outside_wiki "$raw" || deny_prewrite "$(python_refusal)"
    exit 0
  fi
  if [ "$guard_enabled" = 1 ] && ! reason=$(guard_path "$raw" 2>&1); then
    deny_prewrite "$reason"
  elif ! reason=$(printf '%s' "$tool_input" | secret_check "$raw" 2>&1); then
    deny_prewrite "$reason"
  else
    if [ -z "$owner" ] || [ -z "$tool_id" ]; then
      if is_selected_wiki_target "$raw"; then
        deny_prewrite "Wiki writer identity is missing; refusing this wiki write because its prewrite snapshot cannot be owned safely"
      fi
      exit 0
    fi
    if ! capture_error=$("$python" "$script_root/scripts/wiki_lifecycle.py" capture --vault "$vault" --config "$properties" --cwd "$invocation_cwd" --path "$raw" --owner "$owner" --tool "$tool_id" 2>&1); then
      if is_selected_wiki_target "$raw"; then
        deny_prewrite "Wiki prewrite state could not be captured; refusing this wiki write: $capture_error"
      fi
    fi

  fi
  ;;

start)
  no_recall_notice=0
  hook_input=0
  for arg in "$@"; do
    case "$arg" in --no-recall-notice) no_recall_notice=1 ;; --hook-input) hook_input=1 ;; esac
  done
  if [ "$hook_input" = 1 ] && read_hook_fields 2 < <(hook_json start 2>/dev/null); then
    # startup/resume/clear begin a session's runs afresh; compact happens mid-run.
    if [ -n "${fields[0]}" ] && [ "${fields[1]}" != compact ]; then discard_stale_snapshot "claude:${fields[0]}"; fi
  fi
  if [ -n "$config_error" ]; then
    printf 'Obsidian integration configuration needs repair: %s\n' "$config_error"
    if [ "$state_layout_error" = 1 ]; then
      printf 'Stop wiki writes. The vault state layout and sync.owner disagree: %s.\n' "$state_repair_hint"
    elif [ -n "$removed_key_hint" ]; then
      printf 'Stop wiki writes. %s\n' "$removed_key_hint"
    else
      printf 'Stop wiki writes. Propose the exact minimal change to the selected integration config, preserve unrelated fields, and obtain explicit approval for those changes. Edit only that config; revalidate it in this session before resuming. Do not reset settings.\n'
    fi
  fi
  case "$sync_owner" in
  external) sync_tail='externally owned' ;;
  none) sync_tail='local-only' ;;
  *) sync_tail='Obsidian Git-owned' ;;
  esac
  printf 'Configured Obsidian wiki: %s/wiki (OKF v0.3; writes are guarded and validated; sync is %s).\n' "$vault" "$sync_tail"
  if [ -n "$selection_prefix" ]; then
    printf 'Selected Obsidian integration config: %s (profile %s, selected by OBSIDIAN_AGENT_PROFILE).\n' "$properties" "$OBSIDIAN_AGENT_PROFILE"
  else
    printf 'Selected Obsidian integration config: %s (OBSIDIAN_AGENT_CONFIG selects this file; OBSIDIAN_VAULT_PATH overrides vaultPath).\n' "$properties"
  fi
  if [ -n "$python_problem" ]; then
    printf 'Stop wiki writes. %s\n' "$(python_refusal)"
    exit 0
  fi
  "$python" "$script_root/scripts/wiki_lifecycle.py" diagnose --vault "$vault"
  heal_retrieval
  if [ "$no_recall_notice" = 0 ]; then recall_not_ready_notice; fi
  [ "$hook_input" = 0 ] || start_semantic_refresh
  ;;

recall-notice)
  if [ -n "$python_problem" ]; then
    python_refusal
    exit 0
  fi
  heal_retrieval
  recall_not_ready_notice
  ;;

bash-pre)
  if [ "$want_snapshot" = 1 ] && [ -z "$config_error$python_problem" ]; then
    "$python" "$script_root/scripts/wiki_lifecycle.py" snapshot --vault "$vault" --config "$properties" --owner "$bash_snapshot_owner" >/dev/null 2>&1 || true
  fi
  [ "$want_warning" = 1 ] || exit 0
  if [ -n "$python_problem" ]; then
    hook_json context PreToolUse "$(python_refusal)"
    exit 0
  fi
  cwd=${bash_cwd:-$invocation_cwd}
  context=$(printf '%s' "$bash_command" | "$python" "$script_root/scripts/bash_wiki_warning.py" --vault "$vault" --cwd "$cwd") || exit 0
  [ -n "$context" ] || exit 0
  # additionalContext only: no permissionDecision, so the user's permission flow is untouched.
  hook_json context PreToolUse "$context"
  ;;

snapshot | snapshot-discard | detect)
  # Pi run lifecycle: snapshot before the run's first bash call, discard a stale one at session
  # start, detect at agent_end. The owner is the Pi session identity.
  owner=
  [ "${1:-}" != --owner ] || owner=${2:-}
  [ -n "$owner" ] || { echo "usage: wiki-session.sh $cmd --owner OWNER" >&2; exit 2; }
  [ -z "$config_error" ] || exit 0
  case "$cmd" in
  snapshot) [ -n "$python_problem" ] || "$python" "$script_root/scripts/wiki_lifecycle.py" snapshot --vault "$vault" --config "$properties" --owner "$owner" ;;
  snapshot-discard) discard_stale_snapshot "$owner" ;;
  detect)
    [ -z "$python_problem" ] || { python_refusal >&2; exit 1; }
    mw=$(middleware_dir)
    detect_args=(detect --vault "$vault" --config "$properties" --middleware "$mw" --owner "$owner")
    feature_enabled retrievalRefresh && detect_args+=(--retrieval-script "$script_root/scripts/bm25-index.py")
    "$python" "$script_root/scripts/wiki_lifecycle.py" "${detect_args[@]}"
    ;;
  esac
  ;;

recall)
  # Opt-in (features.autoRecall) read-only BM25 recall for Claude UserPromptSubmit
  # and Pi before_agent_start. Emits nothing unless enabled with fresh results.
  [ -z "$config_error$python_problem" ] || exit 0
  # A new prompt starts a new run: an interrupted run (no Stop) left its snapshot, and the edits made
  # between runs must not be attributed to this one.
  [ -z "$recall_discard_owner" ] || discard_stale_snapshot "$recall_discard_owner"
  [ "$recall_enabled" = true ] || exit 0
  [ -n "$prompt" ] || exit 0
  context=$(printf '%s' "$prompt" | PYTHONDONTWRITEBYTECODE=1 "$python" "$script_root/scripts/auto_recall.py" --vault "$vault" \
    --max-results "$recall_max_results" --token-budget "$recall_token_budget" \
    --config "$properties" 2>/dev/null) || exit 0
  [ -n "$context" ] || exit 0
  hook_json context UserPromptSubmit "$context"
  ;;

prewrite-capture)
  raw=${1:-}
  [ -n "$raw" ] || exit 0
  shift
  if [ -n "$config_error" ]; then exit 0; fi
  if [ -n "$python_problem" ]; then
    outside_wiki "$raw" && exit 0
    python_refusal >&2
    exit 1
  fi
  if ! guard_path "$raw" >/dev/null; then exit 0; fi
  "$python" "$script_root/scripts/wiki_lifecycle.py" capture --vault "$vault" --config "$properties" --cwd "$invocation_cwd" --path "$raw" "$@"
  ;;

postwrite)
  if [ -n "$config_error" ]; then
    if [ $# -eq 0 ]; then
      cat >/dev/null
      postwrite_hook_failure "$config_error"
      exit 0
    fi
    echo "wiki lifecycle: $config_error; refusing wiki synchronization until config repair and revalidation" >&2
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
  if [ ${#requested[@]} -eq 0 ]; then
    read_hook_fields 5 < <(hook_json write 2>/dev/null) || exit 1
    case "${fields[0]}" in Edit|MultiEdit|NotebookEdit|Write) ;; *) exit 1 ;; esac
    raw=${fields[1]}
    [ -n "$raw" ] || exit 1
    owner=${fields[2]}
    tool_id=${fields[3]}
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
  if [ -n "$python_problem" ]; then
    for raw in "${requested[@]}"; do outside_wiki "$raw" || hook_failure "$(python_refusal)"; done
    [ "$from_hook" = 1 ] || printf 'clean\n'
    exit 0
  fi
  mw=$(middleware_dir)
  for raw in "${requested[@]}"; do
    if ! guard_error=$(guard_path "$raw" 2>&1); then hook_failure "$guard_error"; fi
    record_args=(--vault "$vault" --config "$properties" --cwd "$invocation_cwd" --path "$raw" --validator "$mw/validate.py")
    if [ -n "$owner" ] && [ -n "$tool_id" ]; then record_args+=(--owner "$owner" --tool "$tool_id"); fi
    if ! record_error=$("$python" "$script_root/scripts/wiki_lifecycle.py" record "${record_args[@]}" 2>&1); then hook_failure "$record_error"; fi
  done
  # The Pi adapter calls this subcommand directly and relies on the stable
  # status token. Claude's PostToolUse invocation emits event-specific JSON.
  if [ "$from_hook" = 0 ]; then printf 'pending\n'; fi
  ;;

finalize|finalize-read)
  owner=
  recover_owner=
  if [ "$cmd" = finalize-read ]; then
    read_hook_fields 2 < <(hook_json finalize-read) || exit 2
    owner=${fields[0]}
    raw=${fields[1]}
    [ -n "$raw" ] || exit 0
    target=$raw
    [[ "$target" = /* ]] || target="$invocation_cwd/$target"
    if ! "$python" - "$vault" "$target" <<'PY'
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
      deny_prewrite "Reader session identity is unavailable; navigation freshness cannot be verified safely"
      exit 0
    fi
  else
    while [ $# -gt 0 ]; do
      case "$1" in
        --owner) owner=${2:-}; shift 2 ;;
        --recover-owner) recover_owner=${2:-}; shift 2 ;;
        *) echo "wiki lifecycle: unknown finalize argument: $1" >&2; exit 2 ;;
      esac
    done
  fi
  if [ -n "$config_error" ]; then
    if [ "$cmd" = finalize-read ]; then
      deny_prewrite "Obsidian config is invalid; navigation freshness cannot be verified"
      exit 0
    fi
    echo "wiki lifecycle: $config_error; pending wiki work is retained until config repair" >&2
    exit 1
  fi
  if [ -n "$python_problem" ]; then
    if [ "$(nothing_pending)" = clean ]; then
      [ "$cmd" = finalize-read ] || printf 'clean\n'
      exit 0
    fi
    if [ "$cmd" = finalize-read ]; then
      deny_prewrite "$(python_refusal)"
      exit 0
    fi
    python_refusal >&2
    exit 1
  fi

  mw=$(middleware_dir)
  retrieval=
  feature_enabled retrievalRefresh && retrieval="$script_root/scripts/bm25-index.py"
  finalize_args=(--vault "$vault" --config "$properties" --middleware "$mw")
  [ -n "$retrieval" ] && finalize_args+=(--retrieval-script "$retrieval")
  [ -n "$owner" ] && finalize_args+=(--owner "$owner")
  [ -n "$recover_owner" ] && finalize_args+=(--recover-owner "$recover_owner")
  if finalize_output=$("$python" "$script_root/scripts/wiki_lifecycle.py" finalize "${finalize_args[@]}" 2>&1); then
    if [ "$cmd" = finalize-read ] && [ "$finalize_output" = synced-retrieval-pending ]; then
      hook_json context PreToolUse "$retrieval_pending_notice"
    else
      printf '%s\n' "$finalize_output"
    fi
    status=0
  else
    status=$?
    if [ "$cmd" = finalize-read ]; then
      deny_prewrite "Pending wiki changes could not be safely finalized; navigation read blocked: $finalize_output"
      exit 0
    fi
    printf '%s\n' "$finalize_output" >&2
  fi
  exit "$status"
  ;;

stop)
  hook_invocation=0
  stop_hook_active=false
  input_owner=
  background_active=false
  stop_event=
  if [ $# -eq 0 ] && read_hook_fields 4 < <(hook_json stop 2>/dev/null); then
    input_owner=${fields[0]}
    stop_hook_active=${fields[1]}
    background_active=${fields[2]}
    stop_event=${fields[3]}
    if [ -n "$input_owner" ]; then hook_invocation=1; fi
  fi
  if [ -n "$config_error" ]; then
    if [ "$hook_invocation" = 1 ]; then
      if [ -z "$vault" ]; then
        # Without a vault nobody can tell whether this session wrote to the wiki: report, never block.
        hook_json system "Obsidian wiki finalization is unavailable: $config_error. Any pending wiki changes are retained and were not finalized."
        exit 0
      fi
      stop_hook_response "$config_error"
      exit 0
    fi
    echo "wiki lifecycle: $config_error; pending wiki work retained until config repair" >&2
    exit 1
  fi
  owner=
  recover_children=0
  while [ $# -gt 0 ]; do
    case "$1" in
      --owner|--recover-owner) owner=${2:-}; shift 2 ;;
      *) echo "wiki lifecycle: unknown stop argument: $1" >&2; exit 2 ;;
    esac
  done
  if [ -n "$python_problem" ]; then
    [ "$(nothing_pending)" != clean ] || exit 0
    if [ "$hook_invocation" = 1 ]; then stop_hook_response "$(python_refusal)"; exit 0; fi
    python_refusal >&2
    exit 1
  fi
  if [ -z "$owner" ]; then
    if [ "$background_active" = true ]; then
      # Observe only: do not recover a writer or retry retrieval while tasks run.
      reason="Claude Stop has background tasks or session crons; owner recovery is deferred until they settle"
      if pending_status=$("$python" "$script_root/scripts/wiki_lifecycle.py" pending --vault "$vault" 2>&1); then
        [ "$pending_status" != clean ] || exit 0
      else
        reason=$pending_status
      fi
      if [ "$hook_invocation" = 1 ]; then stop_hook_response "$reason"; exit 0; fi
      echo "wiki lifecycle: $reason" >&2
      exit 1
    fi
    owner=$input_owner
    # Background tasks have settled, so this session also recovers its
    # subagents' captures (claude:<session>:<agent>).
    recover_children=1
  fi
  mw=$(middleware_dir)
  retrieval=
  feature_enabled retrievalRefresh && retrieval="$script_root/scripts/bm25-index.py"
  finalize_args=(--vault "$vault" --config "$properties" --middleware "$mw")
  [ -n "$retrieval" ] && finalize_args+=(--retrieval-script "$retrieval")
  if [ -n "$owner" ]; then
    finalize_args+=(--recover-owner "$owner")
    [ "$recover_children" = 1 ] && finalize_args+=(--recover-children)
  fi
  # A run ends at Stop, not SubagentStop: a subagent's end must not consume the parent run's
  # snapshot, so its out-of-band writes are attributed when the parent's Stop arrives.
  detect_run=0
  if [ "$hook_invocation" = 1 ] && [ "$recover_children" = 1 ] && [ -n "$owner" ] \
    && [ "$stop_event" != SubagentStop ] \
    && [ -n "$lifecycle_dir" ] && [ -e "$lifecycle_dir/$(snapshot_file "$owner")" ]; then
    detect_run=1
  fi
  if [ "$detect_run" = 1 ]; then
    detect_args=(--vault "$vault" --config "$properties" --middleware "$mw" --owner "$owner" --recover-children)
    [ -n "$retrieval" ] && detect_args+=(--retrieval-script "$retrieval")
    hook_output=$("$python" "$script_root/scripts/wiki_lifecycle.py" detect "${detect_args[@]}" 2>&1)
    hook_status=$?
  else
    hook_output=$("$python" "$script_root/scripts/wiki_lifecycle.py" finalize "${finalize_args[@]}" 2>&1)
    hook_status=$?
  fi
  if [ "$hook_status" = 0 ]; then
    # Like the finalize above, a subagent's end is not the run's end: only Stop (and Pi's agent_end) starts it.
    if [ "$hook_invocation" = 1 ] && [ "$stop_event" != SubagentStop ]; then
      start_semantic_refresh
    fi
    if [ "$detect_run" = 1 ]; then
      # One JSON line: the finalize status plus, when pages changed outside write/edit, a summary for the
      # user and, for secrets only, a notice for the model. Invalid pages are only reported to the user:
      # additionalContext would make Claude continue, and nothing here needs it to. A re-entrant Stop
      # (stop_hook_active) never continues again.
      result=${hook_output##*$'\n'}
      if ! read_hook_fields 2 < <(hook_json detect-result "$stop_hook_active" <<<"$result"); then
        stop_hook_response "Could not read the wiki finalization result"
        exit 0
      fi
      hook_output=${fields[0]}
      if [ -n "${fields[1]}" ]; then
        printf '%s\n' "${fields[1]}"
      elif [ "$hook_output" = synced-retrieval-pending ]; then
        hook_json system "$retrieval_pending_notice"
      else
        printf '%s\n' "$hook_output"
      fi
    elif [ "$hook_invocation" = 1 ] && [ "$hook_output" = synced-retrieval-pending ]; then
      hook_json system "$retrieval_pending_notice"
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
  echo "usage: wiki-session.sh {start|recall|recall-notice|snapshot|snapshot-discard|detect|bash-pre|postwrite|finalize|stop} [touched-page ...]" >&2
  exit 2
  ;;
esac
